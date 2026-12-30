import csv
import io
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

from flask import Flask, g
from openpyxl import load_workbook
from werkzeug.datastructures import MultiDict

from adm_accounting import auth
from adm_accounting.core import Flag, GIB, Metric, SECOND
from adm_accounting.gpu import Metax, Nvidia, gpu_metrics
from adm_accounting.report import Filters, cell, epoch, fact_query, gpu_rollup_columns, history_rows, login_result
from adm_accounting.web import create_app, protect_sheet, report_metadata


class ReportTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(Flask(__name__).app_context())
        g.node = "c1"
        g.nodes = {"c1": "Lab-Compute-1"}
        g.node_uuids = {"c1": "92c2ac0c-dfac-4f3e-87ad-0ad62bb300ed"}

    zone = ZoneInfo("Asia/Shanghai")

    def test_inclusive_end_and_iso_cross_year(self):
        f = Filters.from_args(MultiDict({"start": "2026-12-29", "end": "2027-01-02", "grain": "week"}), self.zone)
        self.assertEqual(f.start, epoch(datetime(2026, 12, 29, tzinfo=self.zone)))
        self.assertEqual(f.interval("2026-12-28 00:00:00"), (f.start, f.stop))
        self.assertEqual(f.stop, epoch(datetime(2027, 1, 3, tzinfo=self.zone)))

    def test_distinct_direct_and_inferred(self):
        actual = (Decimal(100000 * 60 * SECOND), 60 * SECOND, 100000, 100000, 0)
        inferred = (Decimal(20000 * 10 * SECOND), 10 * SECOND, 20000, 20000, Flag.INFERRED)
        self.assertEqual(cell(actual, 120 * SECOND, 1000)[0], 100)
        self.assertEqual(cell(inferred, 120 * SECOND, 1000)[0], 20)
        self.assertAlmostEqual(cell(inferred, 120 * SECOND, 1000)[4], 8.333333333)

    def test_csv_formula_controls(self):
        self.assertEqual(protect_sheet(" +1", True), "' +1")
        self.assertEqual(protect_sheet("\tfoo", True), "'\tfoo")
        self.assertEqual(protect_sheet(-1, True), -1)
        self.assertEqual(protect_sheet("普通用户", True), "普通用户")

    def test_user_report_reads_cgroup_ram_and_cron_estimates(self):
        filters = Filters.from_args(MultiDict({"grain": "total"}), self.zone)
        cursor = Mock()
        fact_query(cursor, filters, 100)
        query, parameters = cursor.execute.call_args.args
        self.assertIn("metric_type IN (%s,%s,%s,%s)", query)
        self.assertEqual(parameters[3:], [int(Metric.CPU), int(Metric.RAM), int(Metric.CRON_RAM),
                                          int(Metric.RAM_WITH_RECLAIMABLE_SLAB), 100])
        self.assertIn("cron RAM 估算平均 GiB", filters.headers())

    def test_intraday_range_and_metadata_outside_columns(self):
        f = Filters.from_args(MultiDict({"start": "2026-12-13", "end": "2026-12-13",
                                       "start_time": "13:20", "end_time": "16:15", "grain": "hour"}), self.zone)
        self.assertEqual(f.start, epoch(datetime(2026, 12, 13, 13, 20, tzinfo=self.zone)))
        self.assertEqual(f.stop, epoch(datetime(2026, 12, 13, 16, 15, tzinfo=self.zone)))
        self.assertEqual(f.row("2026-12-13 13:00:00", ["example"]).period, "2026-12-13 13:00")
        self.assertTrue({"开始", "结束", "时段", "报表"}.isdisjoint(f.headers()))
        self.assertEqual(dict(report_metadata(f))["结束时间（不含）"], "16:15:00")

    def test_gpu_summary_uses_card_count_and_vram_bytes(self):
        duration = 60 * SECOND
        occupied, vram = gpu_rollup_columns((2 * duration, duration, 12 * GIB * duration, duration), duration)
        self.assertEqual(occupied[0], 200)
        self.assertEqual(vram, (12, 100))
        occupied, vram = gpu_rollup_columns((duration, duration, None, 0), 2 * duration)
        self.assertEqual((occupied[0], occupied[2]), (100, 50))
        self.assertEqual(vram, (None, 0))

    def test_weekday_and_workhour_filters_are_independent_and_clipped(self):
        query = {"start": "2026-10-02", "start_time": "16:00", "end": "2026-10-05", "end_time": "10:00"}

        def parse(**extra):
            return Filters.from_args(MultiDict(query | extra), self.zone)

        def at(day, hour):
            return epoch(datetime(2026, 10, day, hour, tzinfo=self.zone))

        hour = 3600 * SECOND
        for options, hours in (({}, 66), ({"preset_workdays": "1", "preset_workhours": "1"}, 66),
                               ({"workdays": "1"}, 18), ({"workhours": "1"}, 24),
                               ({"workdays": "1", "workhours": "1"}, 4)):
            with self.subTest(options=options):
                f = parse(**options)
                self.assertEqual(f.duration(f.start, f.stop), hours * hour)
        f = parse(workdays="1", workhours="1")
        self.assertEqual(f.windows, ((at(2, 16), at(2, 18)), (at(5, 8), at(5, 10))))
        self.assertEqual((dict(report_metadata(f))["日期筛选"], dict(report_metadata(f))["时段筛选"]),
                         ("周一至周五", "08:00–18:00"))
        cursor = Mock()
        fact_query(cursor, f, 100)
        sql, params = cursor.execute.call_args.args
        self.assertIn(" OR ", sql)
        self.assertEqual(params[:6], [at(2, 16), at(2, 18), at(2, 18), at(5, 8), at(5, 10), at(5, 10)])
        sessions = [(at(2, 17), at(5, 9), "active"), (at(5, 8), at(5, 11), "active"),
                    (at(3, 9), at(3, 10), "boot_gap")]
        self.assertEqual(login_result(f, sessions, f.start, f.stop, 4 * hour, 4 * hour), (3, "在线"))

    def test_weekend_only_range_with_workdays_returns_no_rows(self):
        f = Filters.from_args(MultiDict({"start": "2026-10-03", "end": "2026-10-04", "workdays": "1"}), self.zone)
        with patch("adm_accounting.report.connect") as connect:
            self.assertEqual(list(history_rows(f, "report")), [])
            connect.assert_not_called()


class AccessTest(unittest.TestCase):
    def setUp(self):
        connect = self.enterContext(patch("adm_accounting.cluster.connect"))
        db = connect.return_value.__enter__.return_value
        cur = db.cursor.return_value.__enter__.return_value
        cur.fetchall.return_value = [("c1", "Lab-Compute-1", "92c2ac0c-dfac-4f3e-87ad-0ad62bb300ed", 0)]


    def test_workbench_header_is_ready_before_scripts_and_shows_login_name(self):
        with (patch("adm_accounting.auth.csrf_token", return_value=("cookie", "csrf")),
              patch("adm_accounting.cluster.visible_nodes", return_value={"c1": "C1"})):
            client = create_app("portal").test_client()
            for cube, role, managed, expected in [
                (True, "admin", {"c1"}, "Cube ID · 全局管理员 · researcher"),
                (True, "user", {"c1"}, "Cube ID · 节点管理员 · researcher"),
                (True, "user", set(), "Cube ID · 普通用户 · researcher"),
                (False, "user", set(), "独立账户 · 普通用户 · local"),
            ]:
                def lookup(_):
                    g.managed = managed
                    if cube:
                        g.external = True
                        g.cube_username = "researcher"
                        return "oidc:internal-id", role
                    return "local", role

                with self.subTest(expected), patch("adm_accounting.auth.lookup", lookup):
                    html = client.get("/").get_data(as_text=True)
                    self.assertIn(expected, html)
                    self.assertNotIn("oidc:internal-id", html)
                    header = html.split("<header", 1)[1].split("</header>", 1)[0]
                    self.assertNotIn("ADM Cube", header)
                    self.assertEqual(header.count("data-theme-mode="), 3)
                    nav = header.split('<nav class="top-nav"', 1)[1].split("</nav>", 1)[0]
                    self.assertEqual(nav.count("<svg"), nav.count("<a "))
                    self.assertEqual(header.count("<svg"), 4 + nav.count("<a "))
                    self.assertIn("集群总览" if managed else "我的集群用量", nav)
                    self.assertEqual("已移除节点" in nav, role == "admin")
                    self.assertIn("退出当前登录", header)

    def test_usage_logout_only_sends_subject_and_session(self):
        app = create_app("portal")
        with (app.test_request_context("/", headers={"Cookie": auth.SESSION + "=" + "A" * 43}),
              patch("adm_accounting.auth.connect") as connect,
              patch("adm_accounting.cube.web_session", return_value=True) as revoke):
            cur = connect.return_value.__enter__.return_value.cursor.return_value.__enter__.return_value
            cur.fetchone.return_value = ("subject", "sid")
            auth.revoke(logout=True)
            self.assertNotIn("display_name", cur.execute.call_args_list[0].args[0])
            revoke.assert_called_once_with("subject", "sid", action="logout")

    def test_display_name_query_stays_within_portal_grant(self):
        app = create_app("portal")
        with (app.test_request_context("/", headers={"Cookie": auth.SESSION + "=" + "A" * 43}),
              patch("adm_accounting.auth.connect") as connect,
              patch("adm_accounting.cube.web_session", return_value=True),
              patch("adm_accounting.cube.external_role", return_value="user")):
            cur = connect.return_value.__enter__.return_value.cursor.return_value.__enter__.return_value
            for role in ("portal", "monitor", "report"):
                label = "researcher" if role == "portal" else None
                cur.fetchone.return_value = ("oidc:internal-id", "user", auth.clock(), "issuer", "sub", "sid", label)
                self.assertEqual(auth.lookup(role), ("oidc:internal-id", "user"))
                self.assertEqual("a.display_name" in cur.execute.call_args.args[0], role == "portal")
                self.assertEqual(g.cube_username, label)

    def test_ledger_default_excludes_root_and_star_but_allows_manual_selection(self):
        first = epoch(datetime(2026, 12, 14, tzinfo=ZoneInfo("Asia/Shanghai")))
        span = 60 * SECOND
        accounts = {"ordinary": (1000, "sample-user", "active", first, first + span),
                    "root-id": (0, "root", "active", first, first + span),
                    "star-id": (1001, "star", "active", first, first + span)}
        devices = {"card": ("NVIDIA", "GPU", "0000:01:00.0", first, first + span, 0)}

        def fact_rows(_cur, filters, _limit):
            return [(first, span, "", uid, Metric.RAM, Decimal(GIB * span), span, GIB, GIB, 0)
                    for uid in filters.users]

        app = create_app("report")
        client = app.test_client()
        query = {"start": "2026-12-14", "end": "2026-12-14", "grain": "base"}
        with (patch("adm_accounting.auth.lookup", return_value=("admin", "admin")),
              patch("adm_accounting.web.choices", return_value=(accounts, devices)),
              patch("adm_accounting.report.choices", return_value=(accounts, devices)),
              patch("adm_accounting.report.connect") as connect,
              patch("adm_accounting.report.fact_query", side_effect=fact_rows),
              patch("adm_accounting.report.gpu_rollups", return_value={})):
            response = client.get("/report/", query_string=query)
            self.assertEqual(response.status_code, 200)
            html = response.get_data(as_text=True)
            self.assertIn('name="user" value="ordinary" checked', html)
            self.assertNotIn('name="user" value="root-id" checked', html)
            self.assertNotIn('name="user" value="star-id" checked', html)
            self.assertIn('name="device" value="card" checked', html)
            self.assertIn('data-check-all="false" aria-label="清空用户"', html)
            self.assertIn('data-check-all="false" aria-label="清空设备"', html)
            for key in ("cpu", "ram", "gpu", "vram", "occupied", "login", "coverage"):
                self.assertIn(f'name="metric" value="{key}" checked', html)
            self.assertIn('name="selection_submitted" value="1"', html)
            self.assertNotIn('class="panel results"', html)
            connect.assert_not_called()
            queried = client.get("/report/", query_string={**query, "query": "1"})
            self.assertIn('class="panel results"', queried.get_data(as_text=True))
            self.assertIn("sample-user</td>", queried.get_data(as_text=True))
            data = client.get("/report/api/preview", query_string=query).get_json()
            self.assertEqual([row[0] for row in data["rows"]], ["sample-user"])
            for user in ("root", "star"):
                manual = dict(query, selection_submitted="1", user=f"{user}-id", device="card", metric="ram")
                data = client.get("/report/api/preview", query_string=manual).get_json()
                self.assertEqual([row[0] for row in data["rows"]], [user])

    def test_coverage_metric_is_independent_and_empty_selection_skips_query(self):
        first = epoch(datetime(2026, 12, 14, tzinfo=ZoneInfo("Asia/Shanghai")))
        span = 60 * SECOND
        accounts = {"ordinary": (1000, "sample-user", "active", first, first + span)}
        devices = {"card": ("NVIDIA", "GPU", "0000:01:00.0", first, first + span, 0)}
        facts = [(first, span, "", "ordinary", Metric.RAM, Decimal(GIB * (span // 2)),
                  span // 2, GIB, GIB, 0)]
        app = create_app("report")
        client = app.test_client()
        query = {"start": "2026-12-14", "end": "2026-12-14", "grain": "base", "selection_submitted": "1",
                 "user": "ordinary"}
        with (patch("adm_accounting.auth.lookup", return_value=("admin", "admin")),
              patch("adm_accounting.web.choices", return_value=(accounts, devices)),
              patch("adm_accounting.report.choices", return_value=(accounts, devices)),
              patch("adm_accounting.report.connect") as connect,
              patch("adm_accounting.report.fact_query", return_value=facts),
              patch("adm_accounting.report.gpu_rollups", return_value={})):
            coverage = dict(query, metric="coverage")
            data = client.get("/report/api/preview", query_string=coverage).get_json()
            row = dict(zip(data["columns"], data["rows"][0], strict=True))
            self.assertEqual(row["RAM 覆盖 %"], 50)
            self.assertIn("登录采集覆盖 %", row)
            self.assertNotIn("RAM 平均 GiB", row)
            self.assertNotIn("登录 小时", row)
            response = client.get("/report/export/csv", query_string=coverage)
            self.assertEqual(response.status_code, 200)
            self.assertIn("覆盖质量", response.get_data(as_text=True))

            cpu = client.get("/report/api/preview", query_string={**query, "metric": "cpu"}).get_json()
            self.assertIn("CPU 平均 %（单核）", cpu["columns"])
            self.assertNotIn("CPU 覆盖 %", cpu["columns"])
            self.assertNotIn("采集质量", cpu["columns"])
            self.assertEqual(len(cpu["rows"]), 1)
            combined = MultiDict(list(query.items()) + [("metric", "cpu"), ("metric", "coverage")])
            data = client.get("/report/api/preview", query_string=combined).get_json()
            self.assertIn("CPU 平均 %（单核）", data["columns"])
            self.assertIn("CPU 覆盖 %", data["columns"])
            self.assertNotIn("RAM 覆盖 %", data["columns"])
            connect.reset_mock()
            empty = client.get("/report/api/preview", query_string=query).get_json()
            self.assertEqual(empty["columns"], [])
            self.assertEqual(empty["rows"], [])
            page = client.get("/report/", query_string={**query, "query": "1"})
            self.assertNotIn('class="panel results"', page.get_data(as_text=True))
            self.assertEqual(client.get("/report/export/csv", query_string=query).status_code, 400)
            without_user = {key: value for key, value in coverage.items() if key != "user"}
            without_gpu = {**query, "metric": "vram"}
            for incomplete, message, selected in (
                (without_user, "请选择用户。", 'name="user" value="ordinary" checked'),
                (without_gpu, "请选择 GPU 设备。", 'name="device" value="card" checked'),
            ):
                page = client.get("/report/", query_string={**incomplete, "query": "1"}).get_data(as_text=True)
                self.assertIn(message, page)
                self.assertNotIn(selected, page)
                self.assertEqual(client.get("/report/api/preview", query_string=incomplete).get_json()["rows"], [])
                self.assertEqual(client.get("/report/export/csv", query_string=incomplete).status_code, 400)
            connect.assert_not_called()

    def test_report_page_numbers_and_size_keep_the_current_page_records(self):
        app = create_app("report")
        client = app.test_client()
        query = {"query": "1", "grain": "total", "metric": "cpu", "page_size": "20"}

        def fake_rows(f, _role, limit):
            for number in range(min(limit, 87)):
                labels = {"用户名": f"user-{number:03}", "UID": number}
                yield f.row("total", [labels.get(label) for label in f.columns])

        with (patch("adm_accounting.auth.lookup", return_value=("admin", "admin")),
              patch("adm_accounting.web.choices", return_value=({}, {})),
              patch("adm_accounting.web.history_rows", side_effect=fake_rows)):
            first = client.get("/report/", query_string=query).get_data(as_text=True)
            self.assertNotIn('name="metric" value="gpu"', first)
            self.assertNotIn('<option value="devices"', first)
            self.assertIn('name="metric" value="cpu"', first)
            self.assertIn('aria-current="page">1', first)
            self.assertIn('aria-label="第 2 页"', first)
            self.assertIn('aria-label="第 3 页"', first)
            self.assertIn('id="copy-report"', first)
            third = client.get("/report/api/preview", query_string={**query, "page": "3"}).get_json()
            self.assertEqual(third["page_size"], 20)
            self.assertEqual(len(third["rows"]), 20)
            self.assertEqual(third["rows"][0][0], "user-040")
            last = client.get("/report/api/preview", query_string={**query, "page": "5"}).get_json()
            self.assertEqual(len(last["rows"]), 7)
            self.assertFalse(last["more"])
            resized = client.get("/report/api/preview", query_string={**query, "page_size": "50"}).get_json()
            self.assertEqual(len(resized["rows"]), 50)

    def test_ram_user_summary_keeps_legacy_only_availability_without_mixing_averages(self):
        zone = ZoneInfo("Asia/Shanghai")
        query = MultiDict({"scope": "users", "metric": ["ram", "coverage"], "grain": "hour",
                           "start": "2026-12-14", "end": "2026-12-14", "end_time": "02:00"})
        f = Filters.from_args(query, zone)
        duration = 1800 * SECOND
        uid = "account-id"
        accounts = {uid: (1000, "sample-user", "active", f.start, f.stop)}
        legacy = Metric.RAM_WITH_RECLAIMABLE_SLAB
        rows = [
            ("2026-12-14 00:00:00", 0, "", uid, legacy, Decimal(6 * GIB * duration), duration,
             6 * GIB, 6 * GIB, 0),
            ("2026-12-14 01:00:00", 0, "", uid, legacy, Decimal(6 * GIB * duration), duration,
             6 * GIB, 6 * GIB, 0),
            ("2026-12-14 01:00:00", 0, "", uid, Metric.RAM, Decimal(GIB * duration), duration,
             GIB, GIB, 0),
        ]
        with (patch("adm_accounting.report.choices", return_value=(accounts, {})),
              patch("adm_accounting.report.connect"),
              patch("adm_accounting.report.fact_query", return_value=rows)):
            older, transition = (dict(zip(f.headers(), row.values, strict=True)) for row in history_rows(f, "report"))
        self.assertEqual(older["RAM 平均 GiB"], 6)
        self.assertIn("RAM 旧口径", older["采集质量"])
        self.assertEqual(transition["RAM 平均 GiB"], 1)
        self.assertEqual(transition["RAM 峰值 GiB"], 1)
        self.assertEqual(transition["RAM 覆盖 %"], 50)
        self.assertNotIn("RAM 旧口径", transition["采集质量"])

    def test_monitor_ram_trends_query_distinct_metric_ids(self):
        app = create_app("monitor")
        client = app.test_client()
        with (patch("adm_accounting.auth.lookup", return_value=("admin", "admin")),
              patch("adm_accounting.web.connect") as connect):
            cursor = connect.return_value.__enter__.return_value.cursor.return_value.__enter__.return_value
            cursor.fetchall.return_value = []
            for requested, expected in (("ram", Metric.RAM), ("ram_legacy", Metric.RAM_WITH_RECLAIMABLE_SLAB)):
                response = client.get("/monitor/api/history", query_string={"user": "account-id", "metric": requested})
                self.assertEqual(response.status_code, 200)
                self.assertEqual(cursor.execute.call_args.args[1][-1], int(expected))

    def test_cron_ram_estimate_uses_its_own_average_and_coverage_in_preview_and_exports(self):
        bucket = epoch(datetime(2026, 12, 13, 10, tzinfo=ZoneInfo("Asia/Shanghai")))
        span = 60 * SECOND
        users = {"user": (1000, "test-user", "active", bucket - span, bucket + span)}
        raw = [
            (bucket, span, "", "user", Metric.RAM, Decimal(2 * GIB * span), span, 2 * GIB, 2 * GIB, 0),
            (bucket, span, "", "user", Metric.CRON_RAM, Decimal(GIB * (span // 2)), span // 2,
             GIB, GIB, Flag.ESTIMATED),
        ]
        app = create_app("report")
        client = app.test_client()
        query = {"scope": "users", "metric": ["ram", "coverage"], "grain": "base",
                 "start": "2026-12-13", "end": "2026-12-13"}
        with (patch("adm_accounting.auth.lookup", return_value=("admin", "admin")),
              patch("adm_accounting.report.choices", return_value=(users, {})),
              patch("adm_accounting.report.connect"),
              patch("adm_accounting.report.fact_query", return_value=raw)):
            data = client.get("/report/api/preview", query_string=query).get_json()
            row = dict(zip(data["columns"], data["rows"][0], strict=True))
            self.assertEqual(row["RAM 平均 GiB"], 2)
            self.assertEqual(row["cron RAM 估算平均 GiB"], 1)
            self.assertEqual(row["cron RAM 采样覆盖 %"], 50)

            for suffix in ("csv", "xlsx"):
                response = client.get(f"/report/export/{suffix}", query_string=query)
                self.addCleanup(response.close)
                self.assertEqual(response.status_code, 200)
                if suffix == "csv":
                    lines = list(csv.reader(io.StringIO(response.data.decode("utf-8-sig"))))
                else:
                    book = load_workbook(io.BytesIO(response.data))
                    self.addCleanup(book.close)
                    lines = list(book["台账"].values)
                self.assertTrue(any(line[:2] in (["节点 UUID", "92c2ac0c-dfac-4f3e-87ad-0ad62bb300ed"], ("节点 UUID", "92c2ac0c-dfac-4f3e-87ad-0ad62bb300ed")) for line in lines))
                columns = next(line for line in lines if "cron RAM 估算平均 GiB" in line)
                record = next(line for line in lines if line and line[0] == "test-user")
                self.assertEqual(float(record[columns.index("cron RAM 估算平均 GiB")]), 1)

    def test_gpu_base_bucket_with_missing_sm_in_preview_and_exports(self):
        zone = ZoneInfo("Asia/Shanghai")
        bucket = epoch(datetime(2026, 12, 13, 10, tzinfo=zone))
        span = 60 * SECOND
        users = {"user": (1000, "test-user", "active", bucket - span, bucket + span)}
        devices = {"card": ("MetaX", "C500", "0000:01:00.0", bucket - span, bucket + span, 0)}
        raw = [
            (bucket, span, "card", "", Metric.GPU_KNOWN, Decimal(span), Decimal(span), 1, 1, 0),
            (bucket, span, "card", "user", Metric.VRAM, Decimal(2 * GIB * span), Decimal(span), 2 * GIB, 2 * GIB, 0),
            (bucket, span, "card", "user", Metric.GPU_OCCUPIED, Decimal(span), Decimal(span), 1, 1, 0),
            (bucket, span, "card", "user", Metric.GPU_INFERRED, Decimal(80000 * (span // 2)),
             Decimal(span // 2), 80000, 80000, Flag.INFERRED),
            (bucket, span, "card", "user", Metric.GPU_PRESENT_KNOWN, Decimal(span), Decimal(span), 1, 1, 0),
        ]
        app = create_app("report")
        app.config.update(TESTING=True, TRUSTED_HOSTS=None)
        client = app.test_client()
        query = {"scope": "gpu", "grain": "base", "start": "2026-12-13", "end": "2026-12-13"}
        with (patch("adm_accounting.auth.lookup", return_value=("admin", "admin")),
              patch("adm_accounting.web.choices", return_value=(users, devices)),
              patch("adm_accounting.report.choices", return_value=(users, devices)),
              patch("adm_accounting.report.connect"),
              patch("adm_accounting.report.fact_query", return_value=raw)):
            page = client.get("/report/", query_string=query)
            self.assertEqual(page.status_code, 200)
            self.assertIn("test-user", page.get_data(as_text=True))
            self.assertIn(b'class="account-menu"', page.data)
            preview = client.get("/report/api/preview", query_string=query)
            self.assertEqual(preview.status_code, 200)
            data = preview.get_json()
            row = dict(zip(data["columns"], data["rows"][0], strict=True))
            self.assertIsNone(row["SM 实测平均 %"])
            self.assertEqual(row["SM 实测覆盖 %"], 0)
            self.assertEqual(row["独占推断覆盖 %"], 50)
            self.assertEqual(row["显存平均 GiB"], 2)
            self.assertEqual(row["采集质量"], "覆盖不完整；独占推断")
            csv_response = client.get("/report/export/csv", query_string=query)
            self.assertEqual(csv_response.status_code, 200)
            csv_rows = csv.reader(io.StringIO(csv_response.data.decode("utf-8-sig")))
            self.assertTrue(any(line[:2] == ["test-user", "1000"] for line in csv_rows))
            xlsx_response = client.get("/report/export/xlsx", query_string=query)
            self.addCleanup(xlsx_response.close)
            self.assertEqual(xlsx_response.status_code, 200)
            book = load_workbook(io.BytesIO(xlsx_response.data))
            self.addCleanup(book.close)
            sheet = book["台账"]
            self.assertIsNone(sheet.freeze_panes)
            self.assertTrue(any(line[:2] == ("test-user", 1000) for line in sheet.values))

    def test_fail_closed_and_untrusted_headers(self):
        for role in ("monitor", "report"):
            with self.subTest(role=role):
                app = create_app(role)
                client = app.test_client()
                endpoint = "/monitor/api/live" if role == "monitor" else "/report/api/preview"
                self.assertEqual(client.get(endpoint, headers={"X-Forwarded-User": "admin"}).status_code, 401)
                self.assertEqual(client.get(f"/{role}").status_code, 303)
                with patch("adm_accounting.auth.lookup", return_value=("other", "unprivileged")):
                    self.assertEqual(client.get(endpoint).status_code, 403)

    def test_unified_web_preserves_authentication_and_monitoring_during_export(self):
        app = create_app("web")
        client = app.test_client()
        live = "/monitor/api/live"
        preview = "/report/api/preview"
        export = "/report/export/xlsx"
        self.assertEqual(client.get("/report/").status_code, 303)
        self.assertEqual(client.get("/monitor/assets/monitor.js").status_code, 303)
        for path in (live, preview, export, "/auth/api/csrf"):
            self.assertEqual(client.get(path, headers={"X-Forwarded-User": "admin"}).status_code, 401)

        exporting = Event()
        finish_export = Event()

        def prepare_export(*_args):
            exporting.set()
            self.assertTrue(finish_export.wait(5))
            return "spreadsheet"

        with tempfile.TemporaryDirectory() as temp:
            snapshot = Path(temp) / "c1" / "snapshot.json"
            snapshot.parent.mkdir()
            snapshot.write_text('{"node_uuid": "92c2ac0c-dfac-4f3e-87ad-0ad62bb300ed", "at_us": 100, "live": {}, "providers": {}}')
            csrf_key = Path(temp) / "csrf"
            csrf_key.write_text("isolated-test-key")
            with (patch.dict("os.environ", {"ADM_CSRF_FILE": str(csrf_key)}),
                  patch("adm_accounting.web.Path", return_value=Path(temp)),
                  patch("adm_accounting.auth.clock", return_value=100),
                  patch("adm_accounting.auth.lookup", return_value=("admin", "admin")) as lookup,
                  patch("adm_accounting.web.history_rows", return_value=()),
                  patch("adm_accounting.web.export_report", side_effect=prepare_export),
                  ThreadPoolExecutor(max_workers=1) as executor):
                download = executor.submit(app.test_client().get, export)
                try:
                    self.assertTrue(exporting.wait(5))
                    self.assertEqual(client.get(preview).status_code, 429)
                    self.assertEqual(client.get(live).status_code, 200)
                    self.assertEqual(client.get("/").status_code, 200)
                    self.assertEqual({call.args[0] for call in lookup.call_args_list}, {"portal", "report", "monitor"})
                finally:
                    finish_export.set()
                self.assertEqual(download.result(timeout=5).status_code, 200)
                self.assertEqual(client.get(preview).status_code, 200)

    def test_safe_redirect(self):
        for source in ("//host/report", "/report//host", "/report/../outside", "/report/%2Fhost",
                       "/reporting", "https://other.host"):
            self.assertEqual(auth.safe_next(source), "/")
        self.assertEqual(auth.safe_next("/report/export/csv"), "/report/export/csv")

    def test_csrf_token_bound_to_cookie(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "csrf"
            path.write_text("temporary-test-key")
            with patch.dict("os.environ", {"ADM_CSRF_FILE": str(path)}):
                app = create_app("portal")
                client = app.test_client()
                self.assertEqual(client.post("/auth/login", data={"csrf": "not-a-token"}).status_code, 403)

    @patch("adm_accounting.cube.registered", return_value=True)
    def test_account_menu_uses_portal_csrf_and_protected_logout(self, _registration):
        with tempfile.TemporaryDirectory() as temp:
            secret = Path(temp) / "csrf"
            secret.write_text("temporary-menu-test-key")
            with patch.dict("os.environ", {"ADM_CSRF_FILE": str(secret)}):
                base = "https://localhost"
                portal = create_app("portal")
                anonymous = portal.test_client()
                self.assertNotIn(b'class="account-menu"', anonymous.get("/", base_url=base).data)
                self.assertEqual(anonymous.get("/auth/api/session", base_url=base).status_code, 401)
                self.assertEqual(anonymous.get("/auth/api/csrf", base_url=base).status_code, 401)
                with patch("adm_accounting.auth.lookup", return_value=("viewer", "unprivileged")):
                    self.assertEqual(anonymous.get("/auth/api/csrf", base_url=base).status_code, 403)
                with (patch("adm_accounting.auth.lookup", return_value=("admin", "admin")),
                      patch("adm_accounting.auth.revoke") as revoke):
                    client = portal.test_client()
                    self.assertIn(b'class="account-menu"', client.get("/", base_url=base).data)
                    monitor = create_app("monitor").test_client()
                    self.assertIn(b'class="account-menu"', monitor.get("/monitor/", base_url=base).data)
                    asset = client.get("/assets/account-menu.js", base_url=base)
                    self.addCleanup(asset.close)
                    self.assertEqual(asset.status_code, 200)
                    checked = client.get("/auth/api/session", base_url=base)
                    self.assertEqual(checked.get_json(), {"subject": None})
                    self.assertIn("no-store", checked.headers["Cache-Control"])
                    self.assertNotIn("Set-Cookie", checked.headers)
                    revoke.assert_not_called()
                    issued = client.get("/auth/api/csrf", base_url=base)
                    self.assertEqual(issued.status_code, 200)
                    self.assertIn("no-store", issued.headers["Cache-Control"])
                    self.assertIn("HttpOnly", issued.headers["Set-Cookie"])
                    token = issued.get_json()
                    self.assertEqual(anonymous.post("/auth/logout", data=token, base_url=base).status_code, 403)
                    revoke.assert_not_called()
                    self.assertEqual(client.post("/auth/logout", data=token, base_url=base).status_code, 303)
                    revoke.assert_called_once_with(logout=True)


class GpuTest(unittest.TestCase):
    @staticmethod
    def device(name, pids):
        return dict(id=name, vendor="MetaX", model="C500", complete=True, busy=75, vram=90,
                    quality={"process_utilization": "unsupported"},
                    processes=[dict(pid=pid, vram=10, sm=None, sample_us=None) for pid in pids])

    def test_user_occupancy_deduplication_and_no_shared_fabrication(self):
        def fake_process(pid, *_args, **_kwargs):
            return {"uid": 1 if pid <= 2 else 2, "start": pid, "boot": "fixture"}
        with patch("adm_accounting.gpu.process", fake_process):
            groups = gpu_metrics([self.device("card1", (1, 2, 3)), self.device("card2", (1, 2))], {1: "A", 2: "B"})
        cards = {(user, card): value for user, card, kind, value, *_ in groups if kind == Metric.GPU_OCCUPIED}
        self.assertEqual(cards, {("A", "card1"): 1, ("A", "card2"): 1, ("B", "card1"): 1})
        inferred = {(user, card): value for user, card, kind, value, *_ in groups if kind == Metric.GPU_INFERRED}
        self.assertEqual(inferred, {("A", "card1"): None, ("A", "card2"): 75000, ("B", "card1"): None})

    def test_metax_reserved_memory_adjusts_only_live_device_usage(self):
        helper = Mock()
        helper.stdout = io.StringIO(
            "V\t0\tdriver\t6\n"
            "D\t0\tcard0\tC500\t\t100\t20\t0\t0\t0\t0\t20\n"
            "D\t1\tcard1\tC500\t\t200\t90\t75\t0\t0\t0\t30\n"
            "P\t1\t42\t40\n"
            "D\t2\tcard2\tC500\t\t100\t10\t0\t0\t0\t0\t20\n"
            "D\t3\tcard3\tC500\t\t100\t20\t0\t0\t0\t0\t-1\n"
            "D\t4\tcard4\tC500\t\t100\t20\t0\t0\t0\t0\n"
            "D\t5\tcard5\tC500\t\t100\t20\t0\t0\t0\t0\t100\n"
            ".\n"
        )
        with patch("adm_accounting.gpu.subprocess.Popen", return_value=helper):
            devices = Metax("fixture").sample()
        with patch("adm_accounting.gpu.process", return_value={"uid": 1000, "start": 1, "boot": "fixture"}):
            metrics = gpu_metrics(devices, {1000: "user"})

        self.assertEqual(devices[0]["effective_vram"], {"used": 0, "capacity": 80, "reserved": 20})
        self.assertEqual(devices[1]["effective_vram"], {"used": 60, "capacity": 170, "reserved": 30})
        self.assertEqual(devices[1]["unattributed_vram"], 20)
        self.assertEqual(devices[1]["processes"][0]["vram"], 40)
        self.assertEqual(devices[1]["users"][0]["vram"], 40)
        self.assertEqual(devices[2]["effective_vram"]["used"], 0)
        for device in devices[3:]:
            self.assertNotIn("effective_vram", device)
            self.assertEqual(device["unattributed_vram"], 20)
        vram = {(user, device): value for user, device, metric, value, *_ in metrics if metric == Metric.VRAM}
        self.assertEqual(vram["", "metax:card1"], 90)
        self.assertEqual(vram["user", "metax:card1"], 40)

    def test_nvidia_reserved_memory_uses_free_capacity_for_both_used_field_conventions(self):
        class DriverError(Exception):
            value = 13

        provider = Nvidia.__new__(Nvidia)
        query = Mock()
        provider.nv = SimpleNamespace(nvmlMemory_v2=2, nvmlDeviceGetMemoryInfo=query, NVMLError=DriverError)
        for reported in (40, 10):
            with self.subTest(reported_used=reported):
                query.return_value = SimpleNamespace(total=100, free=60, used=reported, reserved=30)
                self.assertEqual(provider.effective_memory("card"), {"used": 10, "capacity": 70, "reserved": 30})
                query.assert_called_with("card", 2)

        query.return_value = SimpleNamespace(total=100, free=100, used=0, reserved=0)
        self.assertEqual(provider.effective_memory("card"), {"used": 0, "capacity": 100, "reserved": 0})
        query.return_value.reserved = 100
        self.assertIsNone(provider.effective_memory("card"))
        query.side_effect = DriverError()
        self.assertIsNone(provider.effective_memory("card"))
        del provider.nv.nvmlMemory_v2
        query.reset_mock()
        self.assertIsNone(provider.effective_memory("card"))
        query.assert_not_called()

    def test_nvidia_replays_per_pid_window_without_recounting_old_samples(self):
        provider = Nvidia.__new__(Nvidia)
        provider.started_us = 10 * SECOND
        provider.process_samples = {}
        provider.process_activity = {}
        provider.nv = SimpleNamespace(nvmlDeviceGetProcessUtilization=object(), NVML_ERROR_NOT_FOUND=6,
                                      NVML_ERROR_NOT_SUPPORTED=3, NVML_ERROR_FUNCTION_NOT_FOUND=13)

        def sample(pid, stamp, sm):
            return SimpleNamespace(pid=pid, timeStamp=stamp, smUtil=sm)

        before_start = sample(1, 9_900_000, 60)
        initial = sample(2, 10_800_000, 12)
        late = sample(3, 10_700_000, 0)
        invalid = sample(2, 11_500_000, 2**32 - 1)
        provider.query = Mock(side_effect=[
            ([initial, before_start], 0), ([invalid, initial, late], 0), (None, 6), (None, 6),
            ([initial, late], 0), (None, 3),
        ])
        with patch("adm_accounting.gpu.wall_us") as now:
            now.return_value = 11 * SECOND
            recent, fresh, active, status = provider.utilization("a", "card-0")
            self.assertEqual((recent, fresh, active, status),
                             ({1: (60, 9_900_000), 2: (12, 10_800_000)}, {2}, {1, 2}, "supported"))
            now.return_value = 12 * SECOND
            recent, fresh, active, status = provider.utilization("a", "card-0")
            self.assertEqual((recent[3], recent[2], fresh, active, status),
                             ((0, 10_700_000), (12, 10_800_000), {3}, {2, 3}, "supported"))
            provider.query.assert_called_with(provider.nv.nvmlDeviceGetProcessUtilization, "card-0", 9 * SECOND)
            self.assertEqual(provider.utilization("b", "card-1"), ({}, set(), set(), "no_new_sample"))
            now.return_value = 13 * SECOND
            recent, fresh, active, status = provider.utilization("a", "card-0")
            self.assertEqual((recent, fresh, active, status),
                             ({2: (12, 10_800_000), 3: (0, 10_700_000)}, set(), set(), "no_new_sample"))
            now.return_value = 14 * SECOND
            self.assertEqual(provider.utilization("a", "card-0"), ({}, set(), set(), "no_new_sample"))
            self.assertEqual(provider.utilization("a", "card-0"), ({}, set(), set(), "unsupported"))

    def test_live_vram_lower_bound_does_not_become_a_historical_fact(self):
        partial = self.device("partial", (1, 2))
        partial["processes"][1]["vram"] = None
        transient = self.device("transient", (1,))
        transient.update(vendor="NVIDIA", complete=False, memory_complete=True)
        with patch("adm_accounting.gpu.process", return_value={"uid": 1, "start": 1, "boot": "fixture"}):
            recorded = gpu_metrics([partial, transient], {1: "user"})
        self.assertEqual([value for user, _, kind, value, *_ in recorded if user and kind == Metric.VRAM],
                         [None, None])
        self.assertEqual([device["users"][0]["vram"] for device in (partial, transient)], [10, 10])
        self.assertTrue(partial["users"][0]["vram_partial"])
        self.assertFalse(transient["users"][0]["vram_partial"])
        self.assertEqual(partial["unattributed_vram"], 80)

    def test_cached_sm_is_live_only_and_cannot_follow_a_reused_pid(self):
        device = self.device("card", (1,))
        device.update(vendor="NVIDIA")
        row = device["processes"][0]
        row.update(recent_sm=0, sample_us=10 * SECOND)
        context = {"uid": 1, "start": 1, "boot": "fixture"}
        with patch("adm_accounting.gpu.process", return_value=context):
            recorded = gpu_metrics([device], {1: "user"})
        self.assertEqual(device["users"][0]["recent_sm"], 0)
        self.assertIsNone(next(value for user, _, kind, value, *_ in recorded if user and kind == Metric.GPU_SM))

        with patch("adm_accounting.gpu.process", side_effect=[None, context]) as identify:
            gpu_metrics([device], {1: "user"})
            identify.assert_called_with(1, reject_mps=True)
        self.assertIsNone(row["recent_sm"])
        self.assertIsNone(row["sample_us"])
        self.assertEqual(device["users"][0]["vram"], 10)
