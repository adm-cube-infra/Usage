"""A native identity must be proven at birth. History and sharing are independent."""
import hashlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4

from adm_accounting import collector, eligibility, cluster, cube


class Discovery(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        paths = {k: self.root/k for k in ("NODE", "INSTANCE", "POLICY", "PASSWD", "BINDINGS")}
        self.instance, self.subject = str(uuid4()), str(uuid4())
        self.entry = SimpleNamespace(pw_name="demo", pw_gid=20001, pw_dir="/home/demo")
        self.user = dict(uid=20001, gid=20001, subject=self.subject, active=True, groups=["cube-ssh-c1"])
        for ctx in (patch.multiple(eligibility, **paths),
                    patch.dict(os.environ, ADM_COMPUTE_POLICY="1", ADM_NODE_UUID=self.instance),
                    patch.object(collector, "account_list", return_value={20001: self.entry}),
                    patch.object(collector, "populated_uids", return_value=set())):
            ctx.start()
            self.addCleanup(ctx.stop)
        paths["NODE"].write_text("c1")
        paths["INSTANCE"].write_text(self.instance)
        paths["BINDINGS"].mkdir()
        (paths["BINDINGS"] / "instance").write_text(self.instance)
        paths["PASSWD"].write_text("")
        self.publish()

    def publish(self):
        bundle = dict(node="c1", instance=self.instance, users={"demo": self.user})
        proof = hashlib.sha256(json.dumps(bundle, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        eligibility.POLICY.write_text(json.dumps(dict(bundle=bundle, proof=proof)))

    def discover(self, previous=None):
        spool = Mock()
        spool.read.return_value = previous or {}
        people = collector.Identities(spool, {})
        people.refresh(123)
        return people

    def test_one_claim_survives_refresh_before_flush(self):
        people = self.discover()
        people.refresh(124)
        self.assertEqual(people.native, [(people.rows()[0][0], 20001, "demo", 123, self.subject)])
        self.assertEqual(self.discover(people.current).native, [])

    def test_no_retroactive_claim_after_rename_or_uid_change(self):
        people = self.discover()
        for field, value in (("name", "prior"), ("epoch", "2"), ("state", "removed")):
            with self.subTest(field=field):
                prior = dict(people.current["20001"], **{field:value})
                self.assertEqual(self.discover({"20001":prior}).native, [])

    def test_local_and_migrated_accounts_are_not_claimed(self):
        for entry in ("demo:x:999:999::/home/demo:/bin/bash", "hold:x:20001:20001::/:/bin/false"):
            eligibility.PASSWD.write_text(entry)
            self.assertEqual(self.discover().native, [])
        eligibility.PASSWD.write_text("")
        (eligibility.BINDINGS / "1000.json").write_text(json.dumps(dict(
            subject=self.subject, uid=1000, name="old")))
        self.assertEqual(self.discover().native, [])

    def test_unverified_identity(self):
        for key,value in (("active",False), ("uid",1001), ("gid",1001),
                          ("groups",["cube-ssh-c2"]), ("subject","broken")):
            with self.subTest(key=key), patch.dict(self.user, {key:value}):
                self.publish()
                self.assertIsNone(eligibility.native_subject(20001,self.entry))
        self.publish()
        eligibility.INSTANCE.write_text(str(uuid4()))
        self.assertIsNone(eligibility.native_subject(20001,self.entry))


class Grant(unittest.TestCase):
    def test_only_enabled_account_and_current_source(self):
        for scope, account, source, existing, expected in [
            (set(), ("user",), "id", None, 0),
            ({"c1"}, None, "id", None, 0),
            ({"c1"}, ("user",), "old", None, 0),
            ({"c1"}, ("user",), "id", (1,), 1),
            ({"c1"}, ("user",), "id", None, 2),
        ]:
            with self.subTest(scope=scope, account=account, source=source, existing=existing), \
                    patch.object(cube, "ISSUER", "cube"), patch.object(cluster, "connect") as connect:
                db = connect.return_value.__enter__.return_value
                cur = db.cursor.return_value.__enter__.return_value
                cur.fetchone.side_effect = [(json.dumps({"c1":source}),), account, existing]
                cur.fetchall.return_value = [("c1","id","one"),("c2","other","two")]
                cluster.link_native("subject",scope)
                writes = [c for c in cur.execute.call_args_list if c.args[0].startswith("INSERT")]
                self.assertEqual(len(writes),expected)
                if writes:
                    self.assertEqual(writes[0].args[1],("c1","one","subject"))
                    db.commit.assert_called_once()
