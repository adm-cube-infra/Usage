import unittest

from adm_accounting.core import Aggregate, Flag, SECOND, WindowSchedule, distribute, slices, union_duration


class AggregationTest(unittest.TestCase):
    def test_weight_and_coverage(self):
        entry = Aggregate()
        entry.add(100_000, 60 * SECOND)
        entry.add(20_000, 10 * SECOND)
        entry.add(None, 50 * SECOND, Flag.FAILED)
        self.assertEqual(entry.integral / (100_000 * SECOND), 62)
        self.assertAlmostEqual(entry.integral / entry.valid_us / 1000, 88.57142857)
        self.assertAlmostEqual(entry.valid_us / (120 * SECOND), 0.58333333)

    def test_exact_counter_cut(self):
        intervals = list(slices(58, 63, 60))
        self.assertEqual(intervals, [(0, 58, 60), (60, 60, 63)])
        self.assertEqual(sum(distribute(41, 58, 63, a, b) for _, a, b in intervals), 41)

    def test_zero_and_unknown(self):
        entry = Aggregate()
        entry.add(None, SECOND, Flag.UNSUPPORTED)
        self.assertIsNone(entry.integral)
        entry.add(0, SECOND)
        self.assertEqual((entry.integral, entry.valid_us, entry.high), (0, SECOND, 0))

    def test_login_union(self):
        self.assertEqual(union_duration([(9, 12), (10, 13), (14, 15)], 0, 24), 5)
        self.assertEqual(union_duration([(9, 12), (10, 13), (13, 15)], 11, 14), 3)


    def test_window_change_switches_at_shared_utc_boundary(self):
        schedule = WindowSchedule.setup(300, 71, (60, 60, 0))
        self.assertEqual(schedule.switch, 300)
        self.assertEqual(list(schedule.portions(298, 303)),
                         [(240, 60, 298, 300), (300, 300, 300, 303)])
        self.assertEqual(WindowSchedule.setup(300, 220, schedule.fields()), schedule)
