from dataclasses import replace
import unittest

from fritz_qbt.tiers import TierPolicy, TierSettings, cap_bytes


class TierTests(unittest.TestCase):
    def setUp(self):
        self.settings = TierSettings()
        self.policy = TierPolicy(self.settings)

    def test_decimal_kilobytes_round_down_to_whole_kibibytes(self):
        self.assertEqual(cap_bytes(10), 9216)
        self.assertEqual(cap_bytes(2500), 2499584)
        self.assertLessEqual(cap_bytes(10), 10000)

    def test_bands_and_emergency_boundaries(self):
        for percent, kbps in ((0, 2500), (29.99, 2500), (30, 1500), (45, 1000),
                              (60, 600), (70, 100), (80, 10), (100, 10)):
            with self.subTest(percent=percent):
                self.assertEqual(self.policy.target(percent).upload_bytes, cap_bytes(kbps))

    def test_headroom_can_restrict_before_emergency(self):
        self.assertEqual(self.policy.target(74).upload_bytes, cap_bytes(100))
        self.assertEqual(self.policy.target(74.1).upload_bytes, cap_bytes(10))
        for percent in (74.1, 79, 79.99):
            self.assertEqual(self.policy.target(percent).reason, "conservative headroom cap")

    def test_headroom_adapts_to_lower_capacity_estimate(self):
        policy = TierPolicy(replace(self.settings, node_capacity_mbps=8))
        self.assertEqual(policy.target(0).upload_bytes, cap_bytes(600))

    def test_positive_caps_never_exceed_budget_except_emergency_floor(self):
        floor = cap_bytes(10)
        for percent in range(101):
            limit = self.policy.target(percent).upload_bytes
            self.assertGreaterEqual(limit, floor)
            if limit != floor:
                estimated_share = limit * 8 / 80_000_000 * 100
                self.assertLessEqual(percent + estimated_share, 75)

    def test_tightening_and_emergency_ignore_release_delay(self):
        self.assertEqual(self.policy.decide(30, cap_bytes(2500), 0).upload_bytes, cap_bytes(1500))
        self.assertEqual(self.policy.decide(80, cap_bytes(1500), 1).upload_bytes, cap_bytes(10))

    def test_unlimited_is_immediately_replaced_with_finite_cap(self):
        self.assertEqual(self.policy.decide(0, 0, 0).upload_bytes, cap_bytes(2500))

    def test_relaxing_requires_margin_and_three_minutes(self):
        current = cap_bytes(10)
        self.assertEqual(self.policy.decide(70, current, 0).upload_bytes, current)
        self.assertEqual(self.policy.decide(69, current, 1).upload_bytes, current)
        self.assertEqual(self.policy.decide(69, current, 180).upload_bytes, current)
        self.assertEqual(self.policy.decide(69, current, 181).upload_bytes, cap_bytes(100))

    def test_higher_reading_restarts_release_delay(self):
        current = cap_bytes(10)
        self.policy.decide(69, current, 0)
        self.policy.decide(80, current, 179)
        self.assertEqual(self.policy.decide(69, current, 180).upload_bytes, current)
        self.assertEqual(self.policy.decide(69, current, 359).upload_bytes, current)
        self.assertEqual(self.policy.decide(69, current, 360).upload_bytes, cap_bytes(100))

    def test_error_or_external_cap_change_restarts_release_delay(self):
        current = cap_bytes(10)
        self.policy.decide(0, current, 0)
        self.policy.reset_release()
        self.assertEqual(self.policy.decide(0, current, 200).upload_bytes, current)
        changed = cap_bytes(100)
        self.assertEqual(self.policy.decide(0, changed, 400).upload_bytes, changed)
        self.assertEqual(self.policy.decide(0, changed, 579).upload_bytes, changed)
        self.assertEqual(self.policy.decide(0, changed, 580).upload_bytes, cap_bytes(2500))

    def test_zero_release_delay_is_supported(self):
        policy = TierPolicy(replace(self.settings, release_seconds=0))
        self.assertEqual(policy.decide(0, cap_bytes(10), 0).upload_bytes, cap_bytes(2500))

    def test_ceiling_combines_with_headroom_and_delayed_release(self):
        ceiling = cap_bytes(300)
        self.assertEqual(self.policy.decide(0, 0, 0, upload_ceiling=ceiling).upload_bytes, ceiling)
        current = cap_bytes(10)
        self.assertEqual(self.policy.decide(0, current, 60, upload_ceiling=ceiling).upload_bytes, current)
        self.assertEqual(self.policy.decide(0, current, 240, upload_ceiling=ceiling).upload_bytes, ceiling)
        self.assertEqual(self.policy.target(70, upload_ceiling=ceiling).upload_bytes, cap_bytes(100))
        self.assertEqual(self.policy.target(80, upload_ceiling=ceiling).upload_bytes, cap_bytes(10))
