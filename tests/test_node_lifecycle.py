"""Exercise the fixed site operation against an isolated synthetic installation."""
from contextlib import chdir
import json
from pathlib import Path
from types import SimpleNamespace
import sys
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

with patch.object(sys, "path", [str(Path(__file__).resolve().parents[1] / "scripts"), *sys.path]):
    import node_lifecycle as lifecycle


class Retirement(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name).resolve()
        project = base / "cluster"
        project.mkdir()
        self.enterContext(chdir(project))
        self.uid, self.site = str(uuid4()), str(uuid4())
        self.node = "c1"
        self.ip = "192.0.2.10"
        self.home = base / "home/usage1"
        self.stream = self.home / ".ssh/authorized_keys"
        self.stream.parent.mkdir(parents=True)
        pub = "ssh-ed25519 " + "a"*68
        self.line = f'from="{self.ip}",restrict,port-forwarding,command="live" {pub}\n'
        self.stream.write_text(self.line)
        self.secret = base / "c1/secrets/collector"
        self.secret.parent.mkdir(parents=True)
        self.secret.write_text("b"*64)
        (base / "c1/stream.pub").write_text(pub+" comment\n")
        self.record = dict(id=self.node, instance=self.uid, title="a", host=self.ip, usageGid=123)
        self.manifest = project / "applications.json"
        self.manifest.write_text(json.dumps([self.record]))
        self.enterContext(patch.object(lifecycle, "HOMES", self.home.parent))
        self.enterContext(patch.object(lifecycle.pwd,"getpwnam",return_value=SimpleNamespace(pw_dir=str(self.home))))
        self.enterContext(patch.object(lifecycle,"expected_site", return_value=(self.site,"digest")))
        self.enterContext(patch.object(lifecycle, "require_site"))
        self.render = self.enterContext(patch.object(lifecycle,"render"))
        self.retire = self.enterContext(patch.object(lifecycle,"retire"))
        self.mysql = self.enterContext(patch.object(lifecycle,"mysql", return_value=self.uid))
        self.run = self.enterContext(patch.object(lifecycle.subprocess,"run",return_value=SimpleNamespace(returncode=0)))

    def act(self, action):
        lifecycle.reconcile(action, self.node, self.uid, self.site)

    def test_detach_restore_and_replay(self):
        for _ in range(2):
            self.act("detach")
            self.assertFalse(self.stream.exists())
            self.assertTrue(self.secret.exists())
        for _ in range(2):
            self.act("restore")
            self.assertEqual(self.stream.read_text(), self.line)
        self.assertFalse(self.retire.called)
        queries = [c.args[0] for c in self.mysql.call_args_list]
        self.assertTrue(any("ACCOUNT LOCK" in sql for sql in queries))
        self.assertTrue(any("ACCOUNT UNLOCK" in sql for sql in queries))

    def test_remove_last_and_repeat(self):
        self.act("detach")
        for _ in range(2):
            self.act("retire")
            self.retire.assert_called_with(self.node, self.uid)
            self.render.assert_called_with({})
            self.assertFalse(self.secret.exists())
            self.assertFalse(self.stream.exists())
            self.assertTrue(json.loads(self.manifest.read_text())[0]["retired"])
        with self.assertRaises(ValueError):
            self.act("restore")

    def test_wrong_identity_fails_before_side_effects(self):
        with self.assertRaises(ValueError):
            lifecycle.reconcile("retire", self.node, self.uid, str(uuid4()))
        self.mysql.return_value = str(uuid4())
        with self.assertRaises(ValueError):
            self.act("retire")
        self.mysql.return_value = self.uid
        self.manifest.write_text(json.dumps([dict(self.record, instance=str(uuid4()))]))
        with self.assertRaises(ValueError):
            self.act("retire")
        self.assertFalse(self.run.called)
        self.assertFalse(self.retire.called)
        self.assertEqual(self.stream.read_text(), self.line)

    def test_refuse_unmanaged_key(self):
        self.stream.write_text("unrelated\n")
        with self.assertRaises(ValueError):
            self.act("detach")
        self.assertFalse(self.retire.called)
        self.assertEqual(self.stream.read_text(),"unrelated\n")

    def test_retry_after_failed_reload(self):
        self.act("detach")
        def fail(args, **kw):
            if args[0]=="docker":
                raise TimeoutError
            return SimpleNamespace(returncode=1)
        self.run.side_effect = fail
        with self.assertRaises(TimeoutError):
            self.act("retire")
        self.assertTrue(self.secret.exists())
        self.run.side_effect = None
        self.act("retire")
        self.assertFalse(self.secret.exists())

    def writer(self, action, **params):
        return lifecycle.reconcile("writer-" + action, self.node, self.uid, self.site,
                                   {"host": self.ip, **params})

    def test_remote_discovery_and_checked_rotation(self):
        public = self.secret.parent.parent / "stream.pub"
        journal = self.secret.parent / "writer-change.json"
        original = public.read_text()
        tx = "a"*32
        stream = "ssh-ed25519 " + "b"*68
        for completion in ("revert", "finish"):
            self.assertTrue(self.writer("probe"))
            self.assertTrue(self.writer("set", tx=tx, stream=stream, collector="c"*64))
            self.assertEqual(journal.stat().st_mode & 0o777, 0o600)
            self.assertEqual(self.secret.read_text(), "c"*64)
            self.assertEqual(public.read_text(), stream+"\n")
            self.assertEqual(self.stream.read_text(), self.line.replace("a"*68, "b"*68))
            for action in ("finish", "revert"):
                with self.assertRaises(ValueError):
                    self.writer(action, tx="b"*32)
            with self.assertRaises(ValueError):
                self.writer("probe")
            for _ in range(2):
                self.assertTrue(self.writer(completion, tx=tx))
            self.assertFalse(journal.exists())
            if completion == "revert":
                self.assertEqual(public.read_text(), original)
                self.assertEqual(self.stream.read_text(), self.line)
                self.assertEqual(self.secret.read_text(), "b"*64)
            else:
                self.assertIn(stream, self.stream.read_text())
                self.assertEqual(self.secret.read_text(), "c"*64)
        self.assertEqual(sum("ALTER USER" in c.args[0] for c in self.mysql.call_args_list), 3)

    def test_remote_partial_restore_after_failure(self):
        original = lifecycle.replace
        def fail(path, data, mode):
            if path.name == "stream.pub":
                raise OSError("write")
            original(path, data, mode)
        tx = "1"*32
        with patch.object(lifecycle, "replace", side_effect=fail), self.assertRaises(OSError):
            self.writer("set", tx=tx, stream="ssh-ed25519 " + "b"*68, collector="c"*64)
        with self.assertRaises(ValueError):
            self.writer("finish", tx=tx)
        self.assertTrue(self.writer("revert", tx=tx))
        self.assertEqual(self.stream.read_text(), self.line)
        self.assertEqual(self.secret.read_text(), "b"*64)

    def test_address_retry_and_reverse(self):
        dst = "192.0.2.21"
        for _ in range(2):
            self.assertTrue(self.writer("probe", new=dst))
            self.assertTrue(self.writer("address", new=dst))
            self.assertEqual(self.stream.read_text(), self.line.replace(self.ip, dst))
            self.assertEqual(json.loads(self.manifest.read_text())[0]["host"], dst)
        with self.assertRaises(ValueError):
            self.writer("probe")
        self.assertTrue(self.writer("address", host=dst, new=self.ip))
        self.assertEqual(self.stream.read_text(), self.line)
        self.assertEqual(json.loads(self.manifest.read_text()), [self.record])
        self.assertFalse(any("ALTER USER" in c.args[0] for c in self.mysql.call_args_list))

    def test_address_failure_preserves_source(self):
        original = lifecycle.replace
        def fail(path, data, mode):
            if path.name == "applications.json":
                raise OSError("write")
            original(path, data, mode)
        with patch.object(lifecycle, "replace", side_effect=fail), self.assertRaises(OSError):
            self.writer("address", new="192.0.2.21")
        self.assertEqual(self.stream.read_text(), self.line)
        self.assertEqual(json.loads(self.manifest.read_text()), [self.record])

    def test_missing_untrusted_or_conflicting_writer(self):
        for ip in ("0.0.0.0/0", "unverified.example.org", "192.0.2.11"):
            with self.assertRaises(ValueError):
                self.writer("probe", host=ip)
        with self.assertRaises(ValueError):
            self.writer("set", tx="a"*32, stream="invalid", collector="b"*64)
        with self.assertRaises(ValueError):
            self.writer("set", tx="a"*32, stream="ssh-ed25519 "+"a"*68, collector="bad")
        self.assertEqual(self.stream.read_text(), self.line)
        self.manifest.write_text("[]")
        with self.assertRaises(ValueError):
            self.writer("probe")
        self.mysql.return_value = ""
        self.secret.unlink()
        self.assertFalse(self.writer("probe"))
        with self.assertRaises(ValueError):
            self.writer("address", new="192.0.2.21")
