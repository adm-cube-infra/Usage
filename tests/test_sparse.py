"""Exercise the sparse writer and real report rollups without requiring a GPU."""
import json
import sqlite3
import unittest
from contextlib import closing, nullcontext
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

from test_cluster_gpu import Cursor
from adm_accounting import report
from adm_accounting.collector import Collector, Identities
from adm_accounting.core import Flag, Metric, SECOND
from adm_accounting.sparse import partition_facts
from adm_accounting.store import apply


class BitOr:
    def __init__(self):
        self.bits = 0

    def step(self, flag):
        self.bits |= flag

    def finalize(self):
        return self.bits


class SparseTest(unittest.TestCase):
    def test_combined_sm_mixes_sparse_idle_and_measured_windows(self):
        db = self.enterContext(closing(sqlite3.connect(":memory:")))
        db.create_aggregate("BIT_OR", 1, BitOr)
        db.executescript("""
            CREATE TABLE metric(bucket_us,span_us,identity_id,device_id,metric_type,part,
                                integral,valid_us,low_value,high_value,observations,flags);
            CREATE TABLE zero_coverage(bucket_us,span_us,device_id,metric_type,part,
                                       valid_us,observations,flags,identity_ids);
            INSERT INTO metric VALUES (0,10000000,'a','card',15,1,300000000000,5000000,60000,60000,1,0),
                                      (0,10000000,'a','card',5,1,60000000000,1000000,60000,60000,1,0);
        """)
        facts, zeros = partition_facts([
            [0, 10 * SECOND, "a", "card", Metric.GPU_SM_COMBINED,
             0, 5 * SECOND, 0, 0, 1, Flag.IDLE_ESTIMATE]
        ])
        self.assertFalse(facts)
        row = zeros[0]
        db.execute("INSERT INTO zero_coverage VALUES (?,?,?,?,2,?,?,?,?)",
                   [*row[:7], json.dumps(row[7])])
        f = report.Filters(0, 10 * SECOND, "base", "gpu", (), (), ("gpu",), ZoneInfo("UTC"), 1)
        data = {r[4]: r[5:] for r in report.fact_query(Cursor(db), f, 10)}
        combined = report.cell(data[Metric.GPU_SM_COMBINED], 10 * SECOND, 1000)
        measured = report.cell(data[Metric.GPU_SM], 10 * SECOND, 1000)
        self.assertEqual(combined[:3], (30, 60, 0))
        self.assertEqual(combined[4:], (100, Flag.IDLE_ESTIMATE))
        self.assertEqual(measured[:3], (60, 60, 60))
        self.assertEqual(measured[4:], (10, 0))

    def test_only_verified_user_zero_is_sparse(self):
        def row(user, kind, value, flags=0, duration=10):
            return [0, 10, user, "", kind, value, duration, value, value, 2, flags]

        keep = [row("", Metric.HOST_CPU, 0), row("a", Metric.CPU, 1),
                row("a", Metric.GPU_SM, None, Flag.UNSUPPORTED, 0),
                row("b", Metric.CPU, None, Flag.RESET, 0),
                row("b", Metric.RAM, None, Flag.FAILED, 0)]
        rounded = row("c", Metric.CPU, 0)
        rounded[8] = 1
        keep.append(rounded)
        zeros = [row(i, Metric.RAM, 0) for i in ("d", "c")]
        zeros += [row("e", Metric.RAM, 0, Flag.PARTIAL | Flag.RESET, 5)]
        facts, coverage = partition_facts(keep + zeros)
        self.assertEqual(facts, keep)
        self.assertEqual(coverage, [[0, 10, "", Metric.RAM, 10, 2, 0, ["c", "d"]],
                                    [0, 10, "", Metric.RAM, 5, 2, Flag.PARTIAL | Flag.RESET, ["e"]]])
        connection = MagicMock()
        cur = connection.cursor.return_value.__enter__.return_value
        key = bytes(16)
        apply(connection, key, 0, {"zero_coverage": coverage})
        query, rows = cur.executemany.call_args.args
        self.assertIn("INSERT INTO zero_coverage", query)
        self.assertEqual(rows[0], (0, 10, "", Metric.RAM, key, 10, 2, 0, '["c","d"]'))
        cur.rowcount = 0
        apply(connection, key, 0, {"zero_coverage": coverage})
        cur.executemany.assert_called_once()

    def test_mixed_parts_and_missing_users(self):
        db = self.enterContext(closing(sqlite3.connect(":memory:")))
        db.create_aggregate("BIT_OR", 1, BitOr)
        db.executescript("""
            CREATE TABLE metric(bucket_us,span_us,identity_id,device_id,metric_type,part,
                                integral,valid_us,low_value,high_value,observations,flags);
            CREATE TABLE zero_coverage(bucket_us,span_us,device_id,metric_type,part,
                                       valid_us,observations,flags,identity_ids);
            CREATE TABLE provider_health(provider,covered_us,bucket_us,span_us,part);
            CREATE TABLE identity(id,first_us,last_us);
            INSERT INTO metric VALUES (0,10,'a','',1,1,5,5,1000000,1000000,1,0),
                                      (0,10,'c','',1,1,NULL,0,NULL,NULL,1,8);
            INSERT INTO zero_coverage VALUES (0,10,'',1,2,5,1,0,'["a","b"]'),
                                             (0,10,'',1,1,5,1,128,'["b"]');
        """)
        cur = Cursor(db)
        f = report.Filters(0, 10, "base", "users", (), (), ("cpu", "coverage"), ZoneInfo("UTC"), 1)
        users = {name: (1000 + i, name, "active", 0, 10) for i, name in enumerate("abcd")}
        with (patch.object(report, "choices", return_value=(users, {})),
              patch.object(report, "session_index", return_value={}),
              patch.object(report, "connect", return_value=nullcontext(
                  SimpleNamespace(cursor=lambda: nullcontext(cur))))):
            rows = {r.values[0]: r.values for r in report.history_rows(f, "report")}
        self.assertEqual(set(rows), set("abc"))
        self.assertEqual(rows["a"][3:5], [50, 100])
        self.assertEqual(rows["b"][3:7], [0, 0, 0, 100])
        self.assertIn("覆盖不完整", rows["b"][-1])
        self.assertIsNone(rows["c"][3])
        self.assertIn("采集失败", rows["c"][-1])
        db.executescript("""
            INSERT INTO identity VALUES ('a',0,10);
            INSERT INTO provider_health VALUES ('nvidia',10,0,10,1);
            INSERT INTO metric VALUES (0,10,'','card',8,1,10,10,1,1,1,0),
                                      (0,10,'a','card',7,1,10,10,1,1,1,0);
            INSERT INTO zero_coverage VALUES (0,10,'card',4,1,10,1,0,'["a"]');
        """)
        devices = {"card": ("NVIDIA", "x", "", 0, 10)}
        self.assertEqual(report.gpu_rollups(cur, f, devices, 5)[0, 10, "a"], (10, 10, 0, 10))
        db.execute("DELETE FROM zero_coverage WHERE device_id='card'")
        self.assertEqual(report.gpu_rollups(cur, f, devices, 5)[0, 10, "a"], (10, 10, None, 0))

    def test_policy_pause_and_residual_work(self):
        collector = Collector.__new__(Collector)
        collector.users = Identities(SimpleNamespace(read=lambda _, default: default), {})
        collector.providers = dict.fromkeys(("audit", "metax"), SimpleNamespace(interval=1))
        collector.outside = {1: 1}
        collector.outside_checked = SECOND
        collector.live = {"metax": {"at_us": SECOND, "devices": [{"processes": [{"uid": 2}]}]}}
        entries = {i: SimpleNamespace(pw_name=f"user{i}", pw_dir=f"/home/{i}") for i in (1, 2, 3)}
        with (patch("adm_accounting.collector.account_list", return_value=entries),
              patch("adm_accounting.collector.populated_uids", return_value=[3]),
              patch("adm_accounting.collector.mono_us", side_effect=[SECOND, 9*SECOND, 10*SECOND]),
              patch("adm_accounting.collector.eligible_uids", side_effect=lambda _, candidates, busy: busy)):
            collector.refresh_users(SECOND)
            original = collector.identities
            self.assertEqual(set(original), {1, 2, 3})
            collector.refresh_users(9*SECOND)
            self.assertEqual(set(collector.identities), {3})
            self.assertEqual(collector.users.current["2"]["last"], SECOND)
            collector.live["metax"]["at_us"] = 10*SECOND
            collector.refresh_users(10*SECOND)
            self.assertEqual(collector.identities[2], original[2])
