import hashlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from adm_accounting import eligibility as e


class Selection(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        paths = {name: Path(tmp.name) / name for name in ("POLICY", "PASSWD", "NODE", "INSTANCE")}
        for p in (patch.multiple(e, **paths), patch.dict(os.environ, ADM_COMPUTE_POLICY="1", ADM_NODE_UUID="instance")):
            p.start()
            self.addCleanup(p.stop)
        e.PASSWD.write_text("local:x:1001:1001::/home/local:/bin/bash\n"
                            "cubehold1002:x:1002:1002::/nonexistent:/usr/sbin/nologin\n")
        e.NODE.write_text("c1\n")
        e.INSTANCE.write_text("instance\n")
        self.entries = {i: SimpleNamespace(pw_name=n) for i,n in enumerate(
            ["local", "cubehold1002", "mapped", "disabled", "other"], 1001)}
        self.bundle = dict(node="c1", instance="instance", users={
            "mapped": dict(uid=10022, active=True, groups=["cube-ssh-c1"]),
            "disabled": dict(active=False, groups=["cube-ssh-c1"]),
            "other": dict(active=True, groups=["cube-ssh-c2"])})
        self.publish()

    def publish(self):
        proof = hashlib.sha256(json.dumps(self.bundle, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        e.POLICY.write_text(json.dumps(dict(bundle=self.bundle, proof=proof)))

    def selected(self, *busy):
        return e.eligible_uids({}, self.entries, busy)

    def test_node_scope_and_overrides(self):
        self.assertEqual(self.selected(), {1001,1003})
        self.assertEqual(self.selected(1004,1005), {1001,1003,1004,1005})
        self.bundle["users"]["mapped"]["active"] = False
        self.publish()
        self.assertEqual(self.selected(), {1001})

    def test_invalid_generation(self):
        self.bundle["instance"] = "other"
        self.publish()
        self.assertEqual(self.selected(1004), {1001,1004})
        e.POLICY.write_bytes(b"{")
        self.assertEqual(self.selected(), {1001})
        e.POLICY.unlink()
        self.assertEqual(self.selected(), {1001})

    def test_independent(self):
        del os.environ["ADM_COMPUTE_POLICY"]
        self.assertEqual(self.selected(), set(self.entries))

    def test_shared_host_stream_is_not_a_person(self):
        name = "cu0123456789abcdefc1"
        self.entries[59997] = SimpleNamespace(pw_name=name)
        with e.PASSWD.open("a") as f:
            f.write(f"{name}:x:59997:59997:01234567-89ab-cdef-abcd-0123456789ab:/home/{name}:/bin/sh\n")
        self.assertEqual(self.selected(59997,1002), {1001,1003})
        e.PASSWD.write_text(f"{name}:x:59997:59997::/home/{name}:/bin/sh\n")
        self.assertIn(59997, self.selected())
