"""Reconcile two Usage deployments without touching Docker or system accounts."""

import json
import sys
import tempfile
import unittest
from contextlib import chdir
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

with patch.object(sys, "path", [str(Path(__file__).resolve().parents[1] / "scripts"), *sys.path]):
    import cluster_schema
    import instance_guard
    import topology


class ToolkitScope(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.enterContext(chdir(tmp.name))
        self.site = str(uuid4())
        self.node = dict(id="c1", title="Node", usageGid=123, host="192.0.2.1", instance=str(uuid4()))
        self.manifest = Path("applications.json")
        self.marker = Path(".toolkit-instance")
        self.marker.write_text(self.site)
        self.enterContext(patch.object(instance_guard, "expected_site", return_value=(self.site, "proof")))
        self.binding = self.enterContext(patch.object(cluster_schema, "assert_binding"))
        self.seed = self.enterContext(patch.object(topology, "seed"))
        self.mysql = self.enterContext(patch.object(topology, "mysql", return_value=""))

    def test_home_per_deployment_and_legacy_fallback(self):
        Path("compose.cube.yaml").write_text("services:\n  web:\n    volumes:\n")
        nodes = topology.inventory([self.node])
        topology.render(nodes)
        first = Path("compose.override.yaml").read_text()
        self.assertIn("/home/cu" + self.site.replace("-", "")[:16] + "c1/live", first)
        self.marker.write_text(str(uuid4()))
        topology.render(nodes)
        self.assertNotEqual(first, Path("compose.override.yaml").read_text())
        self.marker.unlink()
        topology.render(nodes)
        self.assertIn("../c1/live", Path("compose.override.yaml").read_text())

    def test_remove_scope_locks_collector_and_keeps_history(self):
        self.manifest.write_text(json.dumps([dict(self.node, toolkit_paused=True)]))
        nodes = topology.load()
        self.assertEqual(nodes, {})
        topology.sync(nodes)
        self.binding.assert_called_once_with("c1", self.node["instance"])
        statements = " ".join(call.args[0] for call in self.mysql.call_args_list)
        self.assertIn("ACCOUNT LOCK", statements)
        self.assertNotIn("DELETE", statements)
        self.assertTrue(json.loads(self.manifest.read_text())[0]["toolkit_paused"])

    def test_reselect_active_only(self):
        self.manifest.write_text(json.dumps([dict(self.node, toolkit_resume=True)]))
        topology.sync(topology.load())
        self.assertIn("ACCOUNT UNLOCK", self.mysql.call_args.args[0])
        self.assertNotIn("toolkit_resume", self.manifest.read_text())
        self.manifest.write_text(json.dumps([dict(self.node, toolkit_detached=True)]))
        self.mysql.reset_mock()
        topology.sync(topology.load())
        self.assertNotIn("ACCOUNT UNLOCK", str(self.mysql.call_args_list))

    def test_wrong_usage_uuid_refused(self):
        self.marker.write_text(str(uuid4()))
        with self.assertRaises(ValueError):
            topology.sync({})
        self.seed.assert_not_called()
        self.mysql.assert_not_called()
