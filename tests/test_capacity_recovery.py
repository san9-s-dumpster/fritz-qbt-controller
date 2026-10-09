from dataclasses import replace
import unittest
from unittest.mock import Mock

from fritz_qbt.adaptive import AdaptiveSettings
from fritz_qbt.config import Endpoint, Settings
from fritz_qbt.docsis import DocsisSettings, parse_upstream_channels
from fritz_qbt.errors import TransportError
from fritz_qbt.fritzbox import Sample
from fritz_qbt.qbittorrent import TransferStats
from fritz_qbt.service import Controller
from fritz_qbt.tiers import TierSettings, cap_bytes
from tests.test_docsis import channels
from tests.test_service import Clock
from tests.test_tier_service import FakeTierQbt


class CapacityRecoveryTests(unittest.TestCase):
    def setUp(self):
        endpoint = Endpoint("http://example.invalid", "user", "test-secret")
        self.settings = Settings(endpoint, endpoint, strategy="adaptive",
                                 adaptive=AdaptiveSettings(startup_budget_fraction=0),
                                 docsis=DocsisSettings(dynamic_capacity=True))
        self.clock = Clock()
        self.clock.advance(5)
        self.fritz = Mock()
        self.set_channels(("64QAM",) * 4)
        self.qbt = FakeTierQbt(self.clock)
        self.qbt.limit = cap_bytes(2500)
        self.speed = 2_450_000
        self.qbt.get_transfer_stats = Mock(side_effect=self.stats)
        self.controller = Controller(self.settings, self.fritz, self.qbt, dry_run=False,
                                     wall_clock=lambda: self.clock.wall, monotonic=lambda: self.clock.mono)
        # Establish the initial capacity before the whole measured minute.
        self.controller._read_docsis()
        self.clock.advance(120)
        self.origin = self.clock.wall
        for second in range(-65, 0, 5):
            self.controller.upload_history.add(self.origin + second, self.origin + second,
                                               self.clock.mono + second, (300 + second) * self.speed)

    def set_channels(self, modulations):
        self.fritz.read_channels.return_value = parse_upstream_channels(channels(modulations))

    def stats(self):
        self.clock.advance(0.01)
        return TransferStats(int((self.clock.wall - self.origin + 300) * self.speed), self.speed)

    def advance(self, seconds=60):
        target = self.clock.wall + seconds
        while self.clock.wall + 5 < target:
            self.clock.advance(5)
            self.controller._sample_upload()
        self.clock.advance(target - self.clock.wall)

    def poll(self, total=40, own=20, stamp=None):
        if stamp is None:
            stamp = self.clock.wall - self.clock.wall % 60
        self.fritz.read_sample.return_value = Sample(stamp, total, own)
        with self.assertLogs("fritz_qbt", level="INFO") as logs:
            self.assertTrue(self.controller.poll_once())
        return "\n".join(logs.output)

    def test_repeated_capacity_changes_allow_recovery_using_real_traffic_and_zero_credit(self):
        self.poll()
        safe_since = self.controller.adaptive_policy._safe_since
        original_reading = self.controller.upload_history.readings[0]
        models = (("32QAM",) * 4, ("32QAM",) * 3 + ("64QAM",), ("16QAM",) + ("64QAM",) * 3)
        for minute, modulations in enumerate(models, 1):
            self.advance()
            self.set_channels(modulations)
            output = self.poll()
            with self.subTest(minute=minute):
                self.assertNotIn("warming up/unavailable", output)
                self.assertIn("credited=0.00pp", output)
                self.assertIn("own credit withheld (capacity changed)", output)
                self.assertEqual(self.controller.upload_history.readings[0], original_reading)
                self.assertEqual(self.controller.adaptive_policy._safe_since, safe_since)
                if minute < 3:
                    self.assertEqual(self.qbt.cap_commands, [])
        self.assertEqual(len(self.qbt.cap_commands), 1)
        self.assertGreater(self.qbt.limit, cap_bytes(2500))
        self.assertLessEqual(self.qbt.limit - cap_bytes(2500), 500_000)
        self.assertEqual(self.qbt.commands, [])

    def test_recent_background_peak_survives_capacity_change(self):
        self.qbt.limit = cap_bytes(100)
        self.poll(total=70, own=5)
        safe_since = self.controller.adaptive_policy._safe_since
        self.advance()
        self.set_channels(("32QAM",) * 4)
        output = self.poll(total=20, own=5)
        self.assertIn("background_max=65.00%", output)
        self.assertIn("budget=", output)
        self.assertEqual(self.controller.adaptive_policy._safe_since, safe_since)
        self.assertEqual(self.qbt.cap_commands, [])

    def test_credit_returns_only_for_a_complete_window_after_capacity_observation(self):
        self.assertNotIn("credited=0.00pp", self.poll())
        self.advance()
        self.set_channels(("32QAM",) * 4)
        self.assertIn("credited=0.00pp", self.poll())
        after = self.controller._capacity_credit_after
        self.advance()
        self.assertIn("credited=0.00pp", self.poll())
        self.assertEqual(self.controller._capacity_credit_after, after)
        self.advance()
        output = self.poll()
        self.assertNotIn("credited=0.00pp", output)
        self.assertNotIn("own credit withheld", output)
        self.assertNotIn("warming up/unavailable", output)

    def test_credit_boundary_uses_configured_window_offset_and_interval(self):
        self.controller.settings = replace(self.settings, adaptive=replace(self.settings.adaptive,
                                                                           window_end_offset_seconds=-30))
        after = self.controller._capacity_credit_after
        self.assertFalse(self.controller._own_credit_allowed(Sample(after + 89.99, 40, 20)))
        self.assertTrue(self.controller._own_credit_allowed(Sample(after + 90, 40, 20)))
        self.assertFalse(self.controller._own_credit_allowed(Sample(after + 149.99, 40, 20, 120)))
        self.assertTrue(self.controller._own_credit_allowed(Sample(after + 150, 40, 20, 120)))

    def test_capacity_drop_reduces_immediately_without_a_new_utilization_sample(self):
        self.poll()
        self.qbt.limit = cap_bytes(6000)
        stamp = self.controller.last_processed
        self.set_channels(("16QAM",) * 4)
        output = self.poll(stamp=stamp)
        self.assertLessEqual(self.qbt.limit, cap_bytes(2850))
        self.assertEqual(len(self.qbt.cap_commands), 1)
        self.assertIn("reduction for updated profile/capacity", output)
        self.assertNotIn("warming up/unavailable", output)

    def test_duplicate_capacity_update_preserves_hold_but_cannot_raise_cap(self):
        self.poll()
        self.advance()
        self.poll()
        safe_since = self.controller.adaptive_policy._safe_since
        self.set_channels(("32QAM",) * 4)
        output = self.poll(stamp=self.controller.last_processed)
        self.assertEqual(self.controller.adaptive_policy._safe_since, safe_since)
        self.assertIn("no new sample", output)
        self.assertEqual(self.qbt.cap_commands, [])
        self.advance()
        self.poll()
        self.advance()
        self.poll()
        self.assertGreater(self.qbt.limit, cap_bytes(2500))

    def test_dry_run_preserves_history_and_never_sets_a_cap(self):
        self.controller.dry_run = True
        self.poll()
        for modulations in (("32QAM",) * 4, ("64QAM",) * 4, ("32QAM",) * 4):
            self.advance()
            self.set_channels(modulations)
            output = self.poll()
            self.assertNotIn("warming up/unavailable", output)
        self.assertIn("DRY-RUN: would set adaptive", output)
        self.assertEqual(self.qbt.cap_commands + self.qbt.commands, [])

    def test_actual_counter_reset_still_cancels_increase_at_final_recheck(self):
        self.poll()
        for _ in range(2):
            self.advance()
            self.set_channels(("32QAM",) * 4)
            self.poll()
        self.advance()
        self.set_channels(("64QAM",) * 4)
        original = self.qbt.ensure_upload_limit

        def restarted(*args, **kwargs):
            self.qbt.get_transfer_stats.side_effect = lambda: TransferStats(0, 0)
            return original(*args, **kwargs)

        self.qbt.ensure_upload_limit = restarted
        self.poll()
        self.assertEqual(self.qbt.cap_commands, [])
        self.assertIsNone(self.controller._upload_window(self.fritz.read_sample.return_value))
        self.assertIsNone(self.controller.adaptive_policy._safe_since)

    def test_unavailable_capacity_still_blocks_increases_and_emergency_still_brakes(self):
        self.poll()
        self.advance()
        self.fritz.read_channels.side_effect = TransportError("unavailable")
        self.poll()
        self.assertEqual(self.qbt.cap_commands, [])
        self.assertIsNone(self.controller.adaptive_policy._safe_since)
        self.advance()
        self.poll(total=80)
        self.assertEqual(self.qbt.cap_commands, [cap_bytes(10)])

    def test_shadow_uses_zero_credit_but_leaves_tiers_in_control(self):
        self.controller.settings = replace(self.settings, strategy="tiers",
                                           adaptive=replace(self.settings.adaptive, shadow_enabled=True))
        self.poll()
        self.advance()
        self.set_channels(("32QAM",) * 4)
        output = self.poll()
        self.assertIn("SHADOW ONLY", output)
        self.assertIn("credited=0.00pp", output)
        self.assertIn("own credit withheld (capacity changed)", output)
        self.assertNotIn("warming up/unavailable", output)
        self.assertEqual(self.qbt.cap_commands, [cap_bytes(1500)])

    def test_tiers_do_not_restart_release_for_capacity_only_changes(self):
        self.controller.settings = replace(self.settings, strategy="tiers")
        self.controller.tier_policy.settings = replace(TierSettings(), hysteresis_percent=0)
        self.qbt.limit = cap_bytes(100)
        self.poll()
        for modulations in (("32QAM",) * 4, ("64QAM",) * 4, ("32QAM",) * 4):
            self.advance()
            self.set_channels(modulations)
            self.poll()
        self.assertEqual(self.qbt.cap_commands, [cap_bytes(1500)])
