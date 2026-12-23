import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from adm_accounting.core import Flag, Metric, SECOND
from adm_accounting.collector import Collector
from adm_accounting.host import (CRON_CGROUP, TICKS, account_list, audit_processes, cron_usage,
                                 host_memory, process, slices_for)
from adm_accounting.login import Login


class RootAccountingTest(unittest.TestCase):
    def test_default_root_and_explicit_filters(self):
        accounts = [
            SimpleNamespace(pw_uid=0, pw_name="root", pw_shell="/bin/bash"),
            SimpleNamespace(pw_uid=1000, pw_name="researcher", pw_shell="/bin/bash"),
            SimpleNamespace(pw_uid=1001, pw_name="service", pw_shell="/usr/sbin/nologin"),
        ]
        with patch("adm_accounting.host.pwd.getpwall", return_value=accounts):
            self.assertEqual(set(account_list(set(), set())), {0, 1000})
            self.assertEqual(set(account_list({"researcher"}, set())), {1000})
            self.assertEqual(set(account_list(set(), {"0"})), {1000})

    def test_root_process_requires_root_user_slice(self):
        with tempfile.TemporaryDirectory() as directory:
            proc = Path(directory)
            pid = proc / "52"
            pid.mkdir()
            (pid / "stat").write_text("52 (process) " + " ".join(["0"] * 20))
            (pid / "status").write_text("Uid: 0 0 0 0\n")
            (pid / "uid_map").write_text("0 0 4294967295\n")
            with patch("adm_accounting.host.PROC", proc):
                for cgroup, expected in [
                    ("/user.slice/user-0.slice/session-3.scope", 0),
                    ("/user.slice/user-1000.slice/session-8.scope", None),
                    ("/system.slice/docker.service", None),
                ]:
                    with self.subTest(cgroup=cgroup):
                        (pid / "cgroup").write_text(f"0::{cgroup}\n")
                        info = process(52)
                        self.assertEqual(info["uid"], expected)
                        self.assertEqual(info["in_slice"], expected == 0)
                (pid / "status").write_text("Uid: 1000 0 0 1000\n")
                (pid / "cgroup").write_text("0::/user.slice/user-1000.slice/session-8.scope\n")
                info = process(52)
                self.assertIsNone(info["uid"])
                self.assertTrue(info["in_slice"])

    def test_login_enumeration_reaches_root_session(self):
        login = Login()
        login.bus = object()
        entry = ("1", 0, "root", "", "/org/freedesktop/login1/session/_31")
        login.call = AsyncMock(return_value=[[entry]])
        login.properties = AsyncMock(return_value={"id": "1", "uid": 0, "tty": ""})
        result = asyncio.run(login.collect(0, True))
        login.properties.assert_awaited_once_with(entry)
        self.assertEqual(result["1"]["uid"], 0)


class MemoryAccountingTest(unittest.TestCase):
    def test_host_memory_snapshot_distinguishes_swap_usage_zero_capacity_and_missing_data(self):
        with tempfile.TemporaryDirectory() as directory, patch("adm_accounting.host.PROC", Path(directory)):
            meminfo = Path(directory) / "meminfo"
            for swap_stats, expected in (
                ("SwapTotal: 5000 kB\nSwapFree: 4000 kB\n", {"value": 1024000, "capacity": 5120000}),
                ("SwapTotal: 0 kB\nSwapFree: 0 kB\n", {"value": 0, "capacity": 0}),
                ("SwapTotal: 5000 kB\n", None),
                ("SwapTotal: 5000 kB\nSwapFree: 6000 kB\n", None),
            ):
                with self.subTest(swap_stats=swap_stats):
                    meminfo.write_text("MemTotal: 10000 kB\nMemAvailable: 7500 kB\n" + swap_stats)
                    collector = Collector.__new__(Collector)
                    collector.live = {}
                    facts = collector.host_facts("ram", ({}, host_memory(), {}, {}), 123, None)
                    self.assertEqual(collector.live["ram"].get("swap"), expected)
                    self.assertEqual(collector.live["ram"]["capacity"], 10240000)
                    self.assertEqual(facts, [("", "", Metric.HOST_RAM, 2560000, Flag.ESTIMATED, None)])

    def test_deducts_page_cache_and_reclaimable_slab_while_keeping_shmem(self):
        with tempfile.TemporaryDirectory() as directory, patch("adm_accounting.host.CGROUP", Path(directory)):
            group = Path(directory) / "user-1000.slice"
            group.mkdir()
            (group / "memory.current").write_text("150000\n")
            stats = group / "memory.stat"
            stats.write_text("anon 5000\nfile 145000\nshmem 2000\n"
                             "slab_reclaimable 4000\nslab_unreclaimable 1000\n")
            _, value, flags = slices_for([1000], "ram", {}, True)[1000]
            self.assertEqual((value, flags), (3000, 0))

            for counters in (
                "file 145000\nshmem 2000\nslab_reclaimable 8000\n",
                "file 2000\nshmem 3000\nslab_reclaimable 4000\n",
                "file 145000\nshmem 2000\nslab_reclaimable -1\n",
                "file 145000\nshmem 2000\n",
            ):
                with self.subTest(counters=counters):
                    stats.write_text(counters)
                    _, value, flags = slices_for([1000], "ram", {}, True)[1000]
                    self.assertIsNone(value)
                    self.assertEqual(flags, Flag.FAILED)


class CpuCoverageTest(unittest.TestCase):
    def test_outside_process_does_not_hide_a_confirmed_empty_user_slice(self):
        with tempfile.TemporaryDirectory() as directory, patch("adm_accounting.host.CGROUP", Path(directory)):
            for resource in ("cpu", "ram"):
                with self.subTest(resource=resource):
                    self.assertEqual(slices_for([1011], resource, {}, True)[1011], (0, 0, 0))
                    self.assertEqual(slices_for([1011], resource, {1011: 2}, True)[1011],
                                     (0, 0, Flag.PARTIAL))
                    self.assertEqual(slices_for([1011], resource, {}, False)[1011],
                                     (0, 0, Flag.PARTIAL))
            (Path(directory) / "user-1011.slice").mkdir()
            for resource in ("cpu", "ram"):
                with self.subTest(resource=resource, slice_exists=True):
                    self.assertEqual(slices_for([1011], resource, {1011: 2}, True)[1011],
                                     (None, None, Flag.PARTIAL | Flag.GAP))

    def test_system_container_uid_collision_does_not_flag_user(self):
        with tempfile.TemporaryDirectory() as directory:
            for pid, cgroup in ((52, "/system.slice/docker-123.scope"), (53, "/system.slice/cron.service")):
                process_dir = Path(directory) / str(pid)
                process_dir.mkdir()
                (process_dir / "stat").write_text(f"{pid} (process) " + " ".join(["0"] * 20))
                (process_dir / "status").write_text("Uid: 1000 1000 1000 1000\n")
                (process_dir / "cgroup").write_text(f"0::{cgroup}\n")
            with patch("adm_accounting.host.PROC", Path(directory)):
                self.assertIsNone(process(52)["uid"])
                self.assertEqual(audit_processes(), {1000: 1})

    def test_missing_counter_differs_from_new_baseline(self):
        collector = Collector.__new__(Collector)
        collector.identities = {1000: "example"}
        collector.users = SimpleNamespace(current={"1000": {"state": "active"}})
        collector.providers = {"cpu": SimpleNamespace(interval=1)}
        collector.live = {}
        samples = collector.host_facts(
            "cpu", ({1000: (None, None, Flag.GAP)}, (0, 1), collector.identities, {}), 0, None)
        self.assertEqual(samples[0][3:5], (None, Flag.GAP))
        samples = collector.host_facts(
            "cpu", ({1000: (42, 1, 0)}, (0, 1), collector.identities, {}), 0, None)
        self.assertEqual(samples[0][3:5], (None, Flag.RESET))


class CronAccountingTest(unittest.TestCase):
    def test_absent_slice_cpu_stays_available_when_a_cron_task_appears_and_exits(self):
        collector = Collector.__new__(Collector)
        users = {1011: "user"}
        collector.identities = users
        collector.users = SimpleNamespace(current={"1011": {"state": "active"}})
        collector.providers = {"cpu": SimpleNamespace(interval=1)}
        collector.live = {}
        samples = [
            ({1011: (0, 0, 0)}, {}),
            ({1011: (0, 0, Flag.PARTIAL)}, {1011: {(21, 123): 20}}),
            ({1011: (0, 0, Flag.PARTIAL)}, {1011: {(21, 123): 20 + TICKS}}),
            ({1011: (0, 0, Flag.PARTIAL)}, {}),
        ]
        previous = None
        for i, ((slice_values, cron), expected) in enumerate(zip(samples, [None, 0, SECOND, 0]), 1):
            now = i * SECOND
            data = (slice_values, (0, i), users, cron)
            current = (now, now, 0, data, None)
            collector.previous = {"cpu": current}
            facts = collector.host_facts("cpu", data, now, previous)
            self.assertEqual(facts[0][3], expected)
            self.assertEqual(collector.live["cpu"]["users"]["user"]["value"], expected)
            previous = current

    def test_cron_uses_only_live_matching_non_root_uids_and_non_file_pss(self):
        with tempfile.TemporaryDirectory() as directory:
            proc = Path(directory)
            entries = [
                (21, "1000 1000", CRON_CGROUP, "S", True),
                (22, "0 0", CRON_CGROUP, "S", True),
                (23, "1000 0", CRON_CGROUP, "S", True),
                (24, "1000 1000", "/user.slice/user-1000.slice/job.scope", "S", True),
                (25, "1001 1001", CRON_CGROUP, "S", False),
                (26, "1000 1000", CRON_CGROUP, "Z", False),
                (27, "1002 1002", CRON_CGROUP, "S", True),
            ]
            for pid, uid, cgroup, state, pss in entries:
                folder = proc / str(pid)
                folder.mkdir()
                stat = [state] + ["0"] * 19
                stat[11], stat[12], stat[19] = "3", "7", "123"
                (folder / "stat").write_text(f"{pid} (cron task) " + " ".join(stat))
                (folder / "status").write_text(f"Uid: {uid}\n")
                (folder / "cgroup").write_text(f"0::{cgroup}\n")
                if pss:
                    (folder / "smaps_rollup").write_text("Pss_Anon: 20 kB\nPss_Shmem: 12 kB\nPss_File: 999 kB\n")
            pids = proc / "cgroup.procs"
            pids.write_text("\n".join(str(row[0]) for row in entries) + "\n21\n28\n")
            with (patch("adm_accounting.host.PROC", proc),
                  patch("adm_accounting.host.CRON_PROCS", pids)):
                accounts = {0, 1000, 1001}
                self.assertEqual(cron_usage(accounts), {1000: {(21, 123): 10}, 1001: {(25, 123): 10}})
                self.assertEqual(cron_usage(accounts, memory=True),
                                 {1000: {(21, 123): 32 * 1024}, 1001: {(25, 123): None}})

    def test_cron_cpu_counts_only_stable_process_deltas_even_without_user_slice(self):
        collector = Collector.__new__(Collector)
        users = {1000: "slice-and-cron", 1001: "cron-only"}
        collector.identities = users
        collector.users = SimpleNamespace(current={str(uid): {"state": "active"} for uid in users})
        collector.providers = {"cpu": SimpleNamespace(interval=1)}
        collector.live = {}
        old = ({1000: (42, 100, 0), 1001: (None, None, Flag.GAP)}, (0, 1), users,
               {1000: {(21, 123): 20, (22, 123): 30}, 1001: {(31, 123): 30}})
        new = ({1000: (42, 300, 0), 1001: (None, None, Flag.GAP)}, (0, 2), users,
               {1000: {(21, 123): 20 + TICKS, (22, 456): 500, (23, 123): 500}, 1001: {(31, 123): 30 + TICKS}})
        before = (SECOND, SECOND, 0, old, None)
        collector.previous = {"cpu": (2 * SECOND, 2 * SECOND, 0, new, None)}
        facts = collector.host_facts("cpu", new, 2 * SECOND, before)
        self.assertEqual(facts[0], ("slice-and-cron", "", Metric.CPU, SECOND + 200,
                                    Flag.ESTIMATED | Flag.PARTIAL, SECOND + 200))
        self.assertEqual(facts[1], ("cron-only", "", Metric.CPU, SECOND,
                                    Flag.GAP | Flag.ESTIMATED | Flag.PARTIAL, SECOND))
        self.assertEqual(collector.live["cpu"]["value"], 0)

    def test_cron_ram_distinguishes_zero_missing_and_untracked_root(self):
        collector = Collector.__new__(Collector)
        users = {0: "root", 1000: "known", 1001: "missing", 1002: "empty"}
        collector.identities = users
        collector.users = SimpleNamespace(current={str(uid): {"state": "active"} for uid in users})
        collector.live = {}
        facts = collector.cron_ram_facts(({1000: {(21, 123): 4096, (22, 123): 2048},
                                          1001: {(31, 123): None}}, users), 123)
        self.assertEqual(facts, [
            ("known", "", Metric.CRON_RAM, 6144, Flag.ESTIMATED, None),
            ("missing", "", Metric.CRON_RAM, None, Flag.ESTIMATED | Flag.PARTIAL, None),
            ("empty", "", Metric.CRON_RAM, 0, 0, None),
        ])
        self.assertEqual(collector.live["cron_ram"]["users"]["empty"]["value"], 0)
