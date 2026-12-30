import unittest
from unittest.mock import patch

from adm_accounting.collector import Collector
from adm_accounting.core import Flag, Metric, SECOND, WindowSchedule
from adm_accounting.gpu import SmWindows


def device(tick, value=None, status="no_new_sample", start=1):
    row = dict(pid=42, identity="A", boot="boot", start=start, sm=value,
               sample_us=tick * SECOND if value is not None else None, vram=100)
    return dict(id="card", vendor="NVIDIA", model="L20", index=0, driver="test",
                pci="", capacity=200, vram=100, busy=50, complete=True,
                quality={"process_utilization": status}, processes=[row], users=[{"identity": "A"}])


class SmWindowTest(unittest.TestCase):
    def test_two_windows_and_measured_zero(self):
        windows = SmWindows()
        for tick, value in enumerate([None, 0, None, 60, None, None] + [None] * 5):
            card = device(tick, value)
            result = windows.observe([card], tick * SECOND)
            if tick == 5:
                self.assertEqual(result, (0, [("A", "card", 12000, Flag.IDLE_ESTIMATE)]))
            if 5 <= tick < 10:
                self.assertEqual(card["users"][0]["sm_window"]["value"], 12)
                self.assertEqual(card["users"][0]["sm_window"]["idle_count"], 3)
                self.assertFalse(card["processes"][0]["sm_window"]["estimated_idle"])
        self.assertEqual(result, (5 * SECOND, [("A", "card", 0, Flag.IDLE_ESTIMATE)]))
        self.assertTrue(card["users"][0]["sm_window"]["estimated_idle"])

    def test_fixed_denominator_and_zero_provenance(self):
        for count in range(6):
            with self.subTest(measured=count):
                windows = SmWindows()
                windows.observe([device(0)], 0)
                for tick in range(1, 6):
                    value = 60 if tick <= count else None
                    card = device(tick, value)
                    result = windows.observe([card], tick * SECOND)
                flag = Flag.IDLE_ESTIMATE if count < 5 else 0
                self.assertEqual(result, (0, [("A", "card", count * 12000, flag)]))
                self.assertEqual(card["processes"][0]["sm_window"]["idle_count"], 5 - count)

    def test_incomplete_windows_do_not_infer_zero(self):
        for reason in ("unsupported", "nvml_error_9", "reuse", "missing", "invalid", "multi"):
            with self.subTest(reason=reason):
                windows = SmWindows()
                for tick in range(6):
                    card = device(tick)
                    if tick == 3:
                        row = card["processes"][0]
                        if reason == "reuse":
                            row["start"] += 1
                        elif reason == "missing":
                            card["complete"] = False
                        elif reason == "invalid":
                            row["invalid_sm"] = True
                        elif reason == "multi":
                            card["processes"].append(dict(row, pid=43))
                        else:
                            card["quality"]["process_utilization"] = reason
                    result = windows.observe([card], tick * SECOND)
                self.assertEqual(result, (0, []))

    def test_cross_minute_and_direct_measurement_isolation(self):
        collector = Collector.__new__(Collector)
        collector.schedule = WindowSchedule(60 * SECOND, 60 * SECOND)
        collector.facts, collector.known_gpu, collector.live = {}, {}, {}
        collector.closed = 0
        collector.identities = {1: "A"}
        collector.sm_windows = SmWindows()
        with patch("adm_accounting.gpu.process", return_value=dict(uid=1, boot="boot", start=1)):
            for tick in range(58, 64):
                direct = collector.facts_for("nvidia", [device(tick)], tick * SECOND, None)
                self.assertIsNone(next(item[3] for item in direct if item[2] == Metric.GPU_SM))
        self.assertEqual([(key[0], key[4], val.valid_us, val.integral) for key, val in collector.facts.items()],
                         [(0, 15, 2 * SECOND, 0), (60 * SECOND, 15, 3 * SECOND, 0)])
