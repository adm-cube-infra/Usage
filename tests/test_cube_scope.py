import unittest
import json
from unittest.mock import patch, MagicMock

from flask import Flask, g
from werkzeug.exceptions import Forbidden, Conflict

from adm_accounting import cluster, bindings


class ScopeTest(unittest.TestCase):
    def setUp(self):
        context = Flask(__name__).test_request_context("/?node=c2", method="POST",
                                                       data={"node": "c2", "label": "two"})
        context.push()
        self.addCleanup(context.pop)
        self.db = MagicMock()
        self.cur = self.db.return_value.__enter__.return_value.cursor.return_value.__enter__.return_value
        self.cur.fetchall.return_value = [("c1", "one", "92c2ac0c-dfac-4f3e-87ad-0ad62bb300ed", 0), ("c2", "two", "cf7670f0-05b3-4071-8702-201d8828cd75", 0)]

    def test_admin_scope_and_standalone(self):
        with patch.object(cluster, "connect", self.db):
            g.principal = ("u", "admin")
            self.assertEqual(len(cluster.visible_nodes()), 2)
            g.cube_scope = set()
            self.assertEqual(cluster.visible_nodes(), {})
            g.cube_scope = {"c1"}
            self.assertEqual(cluster.visible_nodes(), {"c1": "one"})
            with self.assertRaises(Forbidden):
                cluster.select_node("monitor")
            with self.assertRaises(Forbidden):
                cluster.change_node(self.cur)

    def test_individual_scope(self):
        with patch.object(cluster, "connect", self.db):
            g.principal = ("u", "user")
            g.cube_scope = {"c1"}
            g.managed = {"c2"}
            self.cur.fetchall.side_effect = [
                self.cur.fetchall.return_value, [("92c2ac0c-dfac-4f3e-87ad-0ad62bb300ed",)]
            ]
            self.assertEqual(cluster.visible_nodes(), {"c1": "one"})
            self.assertFalse(g.managed)

    def test_version_and_scope(self):
        mapping = {"c1": "92c2ac0c-dfac-4f3e-87ad-0ad62bb300ed"}
        self.cur.fetchone.return_value = (5, 12, json.dumps(mapping))
        current = dict(op="scope", revision=5, run=12, sources=["c1"], node_uuids=mapping)
        self.assertEqual(bindings.dispatch(current, self.cur), current)
        self.assertEqual(self.cur.execute.call_count, 1)
        for change in (dict(sources=[]), dict(revision=4), dict(run=11),
                       dict(run=13, sources=["m"])):
            with self.assertRaises(Conflict):
                bindings.dispatch(dict(current, **change), self.cur)
        result = bindings.dispatch(dict(op="list", node="c2"), self.cur)
        self.assertIn("error", result)
