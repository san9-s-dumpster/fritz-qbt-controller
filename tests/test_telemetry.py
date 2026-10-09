import unittest

from fritz_qbt.telemetry import UploadHistory


class UploadHistoryTests(unittest.TestCase):
    def history(self, start=0, end=120, step=5, latency=0):
        history = UploadHistory()
        for second in range(start, end + 1, step):
            history.add(second, second + latency, 1000 + second + latency, second * 1000)
        return history

    def test_exact_boundaries_average_session_bytes(self):
        result = self.history().window(60, 120)
        self.assertEqual(result.bytes_per_second, 1000)
        self.assertEqual(result.covered_seconds, 60)

    def test_unaligned_boundaries_exclude_unknown_bytes(self):
        result = self.history().window(58, 118)
        self.assertAlmostEqual(result.bytes_per_second, 55000 / 60)
        self.assertEqual(result.covered_seconds, 55)

    def test_request_uncertainty_does_not_overcredit_boundary_bytes(self):
        result = self.history(latency=1).window(60, 120)
        self.assertAlmostEqual(result.bytes_per_second, 55000 / 60)
        self.assertEqual(result.covered_seconds, 54)

    def test_startup_and_unfinished_windows_are_unavailable(self):
        history = self.history(start=65)
        self.assertIsNone(history.window(60, 120))
        self.assertIsNone(history.window(100, 160))

    def test_counter_restart_erases_old_credit(self):
        history = self.history()
        history.add(125, 125, 1125, 0)
        self.assertIsNone(history.window(60, 120))
        self.assertEqual(len(history.readings), 1)

    def test_long_gap_and_host_clock_jump_erase_old_credit(self):
        for wall, mono in ((150, 1150), (130, 1125), (115, 1125)):
            history = self.history()
            history.add(wall, wall, mono, 130000)
            with self.subTest(wall=wall, mono=mono):
                self.assertIsNone(history.window(60, 120))
                self.assertEqual(len(history.readings), 1)

    def test_clock_or_latency_invalid_read_is_discarded(self):
        for start, finish in ((130, 129), (125, 145), (float("nan"), 125)):
            history = self.history()
            history.add(start, finish, 1125, 125000)
            with self.subTest(start=start):
                self.assertEqual(len(history.readings), 0)

    def test_sparse_boundary_coverage_does_not_earn_credit(self):
        self.assertIsNone(self.history(step=15, latency=1).window(60, 120))

    def test_bounded_history_and_invalid_windows(self):
        history = self.history(end=1800)
        self.assertLessEqual(len(history.readings), 181)
        for start, end in ((60, 60), (120, 60), (float("nan"), 120)):
            with self.subTest(start=start, end=end):
                self.assertIsNone(history.window(start, end))
