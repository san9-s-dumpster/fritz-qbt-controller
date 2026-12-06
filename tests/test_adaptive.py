import unittest

from fritz_qbt.adaptive import calculate_limit
from fritz_qbt.fritzbox import Sample


class AdaptiveCalculationTests(unittest.TestCase):
    def test_headroom_is_80_percent_of_total_capacity_minus_background(self):
        # 80 Mbit/s = 10 MB/s. 60% total is 6 MB/s, including 1 MB/s of qBittorrent.
        decision = calculate_limit(Sample(1000, 60, 20), 1_000_000, 80, 80)
        self.assertEqual(decision.credited_bytes_per_second, 1_000_000)
        self.assertEqual(decision.upload_bytes, 2929 * 1024)

    def test_credit_cannot_exceed_the_router_reported_own_traffic(self):
        decision = calculate_limit(Sample(1000, 90, 20), 4_000_000, 80, 80)
        self.assertEqual(decision.credited_bytes_per_second, 2_000_000)
        self.assertEqual(decision.upload_bytes, 976 * 1024)

    def test_missing_own_or_window_uses_total_traffic_as_background(self):
        for own, average in ((None, 1_000_000), (20, None)):
            with self.subTest(own=own, average=average):
                decision = calculate_limit(Sample(1000, 60, own), average, 80, 80)
                self.assertIsNone(decision.credited_bytes_per_second)
                self.assertEqual(decision.upload_bytes, 1953 * 1024)

    def test_no_headroom_uses_the_smallest_finite_qbittorrent_cap(self):
        for total in (80, 90, 100):
            with self.subTest(total=total):
                decision = calculate_limit(Sample(1000, total), None, 80, 80)
                self.assertEqual(decision.upload_bytes, 1024)

    def test_personal_uplink_and_qbittorrent_api_ceiling(self):
        sample = Sample(1000, 0)
        personal = calculate_limit(sample, None, 80, 16)
        self.assertEqual(personal.upload_bytes, 1953 * 1024)
        maximum = calculate_limit(sample, None, 100_000, 100_000)
        self.assertEqual(maximum.upload_bytes, 2_147_482_624)
