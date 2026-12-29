"""Instance collision, archive authorization, snapshots and collector outbox."""
import csv
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch
from uuid import uuid4
import zlib

from flask import Flask, g
from werkzeug.exceptions import Conflict

from adm_accounting import auth, bindings, cluster
from adm_accounting.adopt_spool import adopt
from adm_accounting.instances import canonical, check_guard, site_guard
from adm_accounting.store import Spool, apply
from adm_accounting.web import create_app

with patch.object(sys, "path", [str(Path(__file__).resolve().parents[1] / "scripts"), *sys.path]):
    import cluster_schema
    import topology


class InstanceTests(unittest.TestCase):
    def setUp(self):
        self.a, self.b = str(uuid4()), str(uuid4())
        self.d = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def test_identity_and_proof(self):
        for value in (None, "", "00000000-0000-0000-0000-000000000000", self.a.upper(), self.b[:8]):
            with self.assertRaises(ValueError):
                canonical(value)
        guard = site_guard(self.a, "a" * 64)
        check_guard(guard, guard)
        for row in (None, site_guard(self.b, "a"*64), site_guard(self.a, "b"*64)):
            with self.assertRaises(ValueError):
                check_guard(row, guard)

    def test_tombstones(self):
        a = dict(id="c1", instance=self.a, host="same", title="same", usageGid=1, retired=True)
        b = dict(a, id="c2", retired=False, instance=self.b)
        self.assertEqual(topology.inventory([a]), {})
        self.assertEqual(topology.inventory([a, b])["c2"]["instance"], self.b)
        for error in (dict(b, id="c1"), dict(b, instance=self.a)):
            with self.assertRaises(ValueError):
                topology.inventory([a, error])
        with patch.object(cluster_schema, "mysql", return_value="c1\nc2\n"):
            for bad in ({"c1": self.a}, {"c1": self.a, "c2": self.a}):
                with self.assertRaises(ValueError):
                    cluster_schema.checked_mapping(bad)

    def test_migrate_and_reject_stale_queue(self):
        legacy = Spool(self.d / "outbox.sqlite", 1 << 20)
        legacy.put({"facts": [1]}, {"identities": {"10": "alice"}})
        before = legacy.db.execute("SELECT id,created FROM outbox").fetchone()
        legacy.db.close()
        adopt(self.d, self.a)
        path = self.d / "instances" / self.a / "outbox.sqlite"
        migrated = Spool(path, 1 << 20, self.a)
        try:
            self.assertEqual(migrated.read("identities", {}), {"10": "alice"})
            migrated.put({"facts": [2]}, {})
            items = migrated.db.execute("SELECT id,created,payload FROM outbox ORDER BY seq").fetchall()
            self.assertEqual(items[0][:2], before)
            for _, _, payload in items:
                self.assertEqual(json.loads(zlib.decompress(payload))["node_uuid"], self.a)
        finally:
            migrated.db.close()
        with self.assertRaises(ValueError):
            adopt(self.d, self.b)
        with self.assertRaises(ValueError):
            Spool(path, 1 << 20, self.b)

    def test_batch_owner_is_authenticated_by_mysql(self):
        db = MagicMock()
        cur = db.cursor.return_value.__enter__.return_value
        cur.fetchone.return_value = (self.b,)
        with self.assertRaises(ValueError):
            apply(db, bytes(16), 42, dict(node_uuid=self.a))
        db.rollback.assert_called_once()
        self.assertEqual(cur.execute.call_count, 1)
        self.assertIn("writer_identity", cur.execute.call_args.args[0])

    def test_scope_binds_both_alias_and_uuid(self):
        cur = MagicMock()
        cur.fetchone.return_value = (1, 2, '[]')
        cur.fetchall.return_value = [("c1", self.a, 0)]
        payload = dict(op="scope", sources=["c1"], run=2, revision=3)
        for mapping in ({}, {"c1":self.b}, {"c1":"invalid"}):
            with self.assertRaises(Conflict):
                bindings.dispatch(dict(payload, node_uuids=mapping), cur)
        ok = dict(payload, node_uuids={"c1":self.a})
        self.assertEqual(bindings.dispatch(ok, cur), ok)
        cur.fetchone.return_value = (3, 2, json.dumps(ok["node_uuids"]))
        self.assertIn("error", bindings.dispatch(dict(op="list",node="c1",node_uuid=self.b),cur))

    def test_history_navigation_targets_only_current_scoped_nodes(self):
        with patch.object(cluster, "connect") as conn, patch.object(auth, "lookup") as lookup:
            cursor = conn.return_value.__enter__.return_value.cursor.return_value.__enter__.return_value
            def admin(_):
                g.cube_scope = {"c2"}
                return ("alice", "admin")
            lookup.side_effect = admin
            client = create_app().test_client()
            for retired in ([], [("c1", "old", self.a, 1)]):
                cursor.fetchall.side_effect = [[("c0",), ("c2",)], retired]
                with patch.object(cluster, "node_totals", return_value=[]):
                    doc = client.get("/cluster?history=1" + ("&node=c1" if retired else ""))
                self.assertEqual(doc.status_code, 200)
                nav = doc.text.split('class="top-nav"', 1)[1].split("</nav>", 1)[0]
                self.assertEqual(nav.count("<a "), 6)
                self.assertEqual(nav.count('aria-current="page"'), 1)
                self.assertIn('/cluster?history=1" aria-current="page"', nav)
                self.assertIn('/report/?node=c2', nav)
                self.assertIn('/monitor/?node=c2', nav)
                self.assertNotIn("node=c1", nav)
                self.assertNotIn("node=c0", nav)

    def test_history_is_read_only_for_global_admins(self):
        with patch.object(cluster, "connect") as conn, patch.object(auth, "lookup") as lookup:
            cursor = conn.return_value.__enter__.return_value.cursor.return_value.__enter__.return_value
            cursor.fetchall.return_value = [("c1", "old", self.a, 1)]
            app = create_app()
            client = app.test_client()
            def scoped(role):
                g.managed = {"c1"}
                g.cube_scope = set()
                return ("alice", role)
            lookup.side_effect = lambda _: scoped("user")
            self.assertEqual(client.get("/cluster?history=1").status_code, 403)
            self.assertEqual(client.get("/report/api/preview?history=1&node=c1").status_code, 403)
            lookup.side_effect = lambda _: scoped("admin")
            self.assertEqual(client.get("/monitor/api/live?history=1&node=c1").status_code, 403)
            row = dict(names={"alice"}, uids={"501"}, owner="abcd", cpu=1, gpu=None, login=None, ram=42)
            with patch.object(cluster, "node_totals", return_value=[row]):
                doc = client.get("/cluster?history=1")
                self.assertIn(self.a, doc.text)
                self.assertNotIn("/monitor/?node=c1", doc.text)
                result = client.get("/cluster/export/csv?history=1")
                lines = list(csv.DictReader(io.StringIO(result.text.lstrip("\ufeff"))))
                self.assertEqual(len(lines), 2)
                for line in lines:
                    self.assertEqual(line["节点 UUID"], self.a)
                    self.assertEqual(line["UID"], "501")
                    self.assertEqual(line["身份标识"], "abcd")

    def test_snapshot_must_belong_to_registered_node(self):
        (self.d / "c1").mkdir()
        path = self.d / "c1/snapshot.json"
        path.write_text(json.dumps({"node_uuid": self.b, "at_us": 0, "writer": {"db":"ok"}}))
        with patch.object(cluster, "Path", return_value=self.d), patch.object(cluster.time, "time", return_value=1):
            self.assertEqual(cluster.live_status("c1", self.a), "离线")
            self.assertEqual(cluster.live_status("c1", self.b), "在线")
