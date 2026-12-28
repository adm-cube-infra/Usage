"""GPU device and owner collisions across nodes, without a hardware dependency."""

import re
import sqlite3
import unittest
from contextlib import closing, nullcontext
from dataclasses import make_dataclass
from types import SimpleNamespace
from unittest.mock import patch

from adm_accounting import cluster
from adm_accounting.core import SECOND, Metric


class Cursor:
    """Run the report SQL against a per-node in-memory view."""

    def __init__(self, db):
        self.db = db

    def execute(self, sql, args):
        # Equivalent SQLite JSON expansion for the MySQL JSON_TABLE join.
        sql = re.sub(r"JSON_TABLE\(CAST\(z.identity_ids AS JSON\),.*?\) j ON TRUE",
                     "json_each(z.identity_ids) j ON TRUE", sql, flags=re.S)
        self.rows = self.db.execute(sql.replace("j.identity_id", "j.value").replace("%s", "?"), args)

    def fetchone(self):
        return self.rows.fetchone()

    def fetchall(self):
        return self.rows.fetchall()


class ClusterGpuTest(unittest.TestCase):
    def test_same_device_and_record_ids_on_two_nodes(self):
        hour = 3600 * SECOND
        period = make_dataclass("Period", ["start", "stop", "users"])(0, hour, ())
        nodes = {}
        instances = {'c1':'92c2ac0c-dfac-4f3e-87ad-0ad62bb300ed', 'c2':'cf7670f0-05b3-4071-8702-201d8828cd75'}
        for node, login, uid, cards in (
            ("c1", "helium", 5001, 1),
            ("c2", "neon", 10002, 2),
        ):
            db = self.enterContext(closing(sqlite3.connect(":memory:")))
            db.create_function(
                "IF", 3, lambda condition, yes, no: yes if condition else no
            )
            nodes[node] = db
            db.executescript("""
                CREATE TABLE identity(id,uid,name,first_us,last_us);
                CREATE TABLE identity_owner(node_uuid,identity_id,subject);
                CREATE TABLE metric(identity_id,metric_type,device_id,integral,high_value,bucket_us,span_us,
                                    part,valid_us,low_value,observations,flags);
                CREATE TABLE zero_coverage(bucket_us,span_us,device_id,metric_type,part,valid_us,
                                           observations,flags,identity_ids);
                CREATE TABLE provider_health(provider,covered_us,bucket_us,span_us);
            """)
            db.execute("INSERT INTO identity VALUES ('x',?,?,0,?)", (uid, login, hour))
            db.execute("INSERT INTO identity_owner VALUES (?,'x','person')", (instances[node],))
            db.execute("""INSERT INTO zero_coverage VALUES (0,?,'',1,1,?,1,0,'["x"]')""",
                       (hour, hour))
            for device in range(cards):
                for metric in (Metric.GPU_OCCUPIED, Metric.GPU_BUSY, Metric.GPU_SM):
                    db.execute(
                        "INSERT INTO metric VALUES ('x',?,?,?,1,0,?,1,1,1,1,0)",
                        (metric, str(device), hour, hour),
                    )
            db.execute(
                "INSERT INTO metric VALUES ('x',?,'0',?,1,?,?,1,1,1,1,0)",
                (Metric.GPU_OCCUPIED, hour, hour, hour),
            )

        def connect(role, *, node, autocommit):
            self.assertEqual(role, "report")
            return nullcontext(
                SimpleNamespace(cursor=lambda: nullcontext(Cursor(nodes[node])))
            )

        with (
            patch.object(cluster, "connect", connect),
            patch.object(cluster, "session_index", return_value={}),
        ):
            rows = [(n, cluster.node_totals(n, period, True, instances[n])[0]) for n in nodes]
            self.assertEqual([r["gpu"] for _, r in rows], [hour, 2 * hour])
            self.assertEqual([r["cpu"] for _, r in rows], [0, 0])
            self.assertEqual([r["ram"] for _, r in rows], [None, None])
            (combined,) = cluster.aggregate(rows)
            self.assertEqual(combined["names"], {"helium", "neon"})
            self.assertEqual(combined["uids"], {"5001", "10002"})
            self.assertEqual(combined["gpu"], 3 * hour)
            nodes["c1"].execute(
                "DELETE FROM metric WHERE metric_type=?", (Metric.GPU_OCCUPIED,)
            )
            self.assertIsNone(cluster.node_totals("c1", period, True, instances["c1"])[0]["gpu"])
