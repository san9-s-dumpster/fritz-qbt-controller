import json
import unittest
from dataclasses import replace
from unittest.mock import Mock

from fritz_qbt.adaptive import AdaptiveSettings
from fritz_qbt.config import Endpoint, Settings
from fritz_qbt.docsis import DocsisSettings, parse_upstream_channels
from fritz_qbt.errors import TransportError
from fritz_qbt.fritzbox import FritzBox, Sample
from fritz_qbt.qbittorrent import TransferStats
from fritz_qbt.service import Controller
from fritz_qbt.tiers import cap_bytes
from tests.test_service import Clock
from tests.test_tier_service import FakeTierQbt
from tests.test_docsis import channels
from tests.test_fritzbox import segment


class AdaptiveServiceTests(unittest.TestCase):
    def setUp(self):
        endpoint = Endpoint("http://example.invalid", "test-user", "test-secret")
        self.settings = Settings(endpoint, endpoint, strategy="adaptive",
                                 adaptive=AdaptiveSettings(startup_budget_fraction=0))
        self.clock = Clock()
        self.clock.advance(5)  # Match the configured five-second router phase.
        self.origin = self.clock.wall
        self.upload_speed = 2_450_000  # Near saturation, including discarded boundary bytes.
        self.fritz = Mock()
        self.qbt = FakeTierQbt(self.clock)
        self.qbt.limit = cap_bytes(2500)
        self.qbt.get_transfer_stats = Mock(side_effect=self.stats)
        self.controller = Controller(self.settings, self.fritz, self.qbt, dry_run=False,
                                     wall_clock=lambda: self.clock.wall, monotonic=lambda: self.clock.mono)
        for second in range(-65, 0, 5):
            self.controller.upload_history.add(self.origin + second, self.origin + second,
                                               self.clock.mono + second, (300 + second) * self.upload_speed)

    def stats(self):
        self.clock.advance(0.01)
        uploaded = int((self.clock.wall - self.origin + 300) * self.upload_speed)
        return TransferStats(uploaded, self.upload_speed)

    def poll(self, total=40, own=20, age=0):
        stamp = self.clock.wall - self.clock.wall % 60 - age
        self.fritz.read_sample.return_value = Sample(stamp, total, own)
        return self.controller.poll_once()

    def advance(self, seconds=60):
        target = self.clock.wall + seconds
        while self.clock.wall + 5 < target:
            self.clock.advance(5)
            self.controller._sample_upload()
        self.clock.advance(target - self.clock.wall)

    def recover(self):
        self.assertTrue(self.poll())
        for _ in range(3):
            self.advance()
            self.assertTrue(self.poll())

    def test_live_adaptive_raises_after_recovery_without_using_tiers(self):
        self.controller.tier_policy.decide = Mock(side_effect=AssertionError("tiers must not own control"))
        self.recover()
        self.assertEqual(len(self.qbt.cap_commands), 1)
        self.assertGreater(self.qbt.limit, cap_bytes(2500))
        self.assertLessEqual(self.qbt.limit - cap_bytes(2500), 500_000)
        self.assertEqual(self.qbt.limit % 1024, 0)
        self.assertEqual(self.qbt.commands, [])

    def test_poll_just_before_recovery_deadline_can_apply_after_final_recheck(self):
        self.assertTrue(self.poll())
        for _ in range(2):
            self.advance()
            self.assertTrue(self.poll())
        # The decision's counter read takes 0.01s: evaluate 0.009s early.
        target = self.controller.adaptive_policy._safe_since + 179.981
        self.advance(target - self.clock.mono)
        with self.assertLogs("fritz_qbt", level="INFO") as logs:
            self.assertTrue(self.poll())
        self.assertEqual(len(self.qbt.cap_commands), 1)
        self.assertGreater(self.qbt.limit, cap_bytes(2500))
        self.assertLessEqual(self.qbt.limit - cap_bytes(2500), 500_000)
        self.assertIn("bounded ramp", "\n".join(logs.output))
        self.assertNotIn("s remaining", "\n".join(logs.output))

    def test_successful_segment_retry_preserves_upload_history_and_recovery(self):
        self.assertTrue(self.poll())
        safe_since = self.controller.adaptive_policy._safe_since
        original_reading = self.controller.upload_history.readings[0]
        self.advance()
        stamp = self.clock.wall - self.clock.wall % 60
        body = segment([40], last=stamp)
        body["data"][1]["downstream"] = []
        http = Mock()
        http.request.side_effect = [json.dumps(body).encode(), json.dumps(segment([40], last=stamp)).encode()]
        sleep = Mock(side_effect=self.clock.advance)
        self.controller.fritzbox = FritzBox(http, "user", "test-secret", sleep=sleep)
        self.controller.fritzbox._sid = "0123456789abcdef"
        with self.assertLogs("fritz_qbt", level="WARNING"):
            self.assertTrue(self.controller.poll_once())
        self.assertEqual(self.controller.failures, 0)
        self.assertEqual(self.controller.adaptive_policy._safe_since, safe_since)
        self.assertEqual(self.controller.upload_history.readings[0], original_reading)
        self.assertEqual(self.qbt.cap_commands, [])
        sleep.assert_called_once_with(1)

    def test_dry_run_compares_real_measurements_without_writes_or_fake_caps(self):
        self.controller.dry_run = True
        with self.assertLogs("fritz_qbt", level="INFO") as logs:
            self.recover()
        self.assertEqual(self.qbt.limit, cap_bytes(2500))
        self.assertEqual(self.qbt.cap_commands + self.qbt.commands, [])
        self.assertIsNone(self.controller._simulated_limit)
        self.assertIn("DRY-RUN: would set adaptive upload cap=", "\n".join(logs.output))

    def test_emergency_is_applied_before_optional_failed_stats_read(self):
        def unavailable():
            self.assertEqual(self.qbt.limit, cap_bytes(10))
            raise TransportError("unavailable")

        self.qbt.get_transfer_stats.side_effect = unavailable
        with self.assertLogs("fritz_qbt", level="WARNING"):
            self.assertTrue(self.poll(80, own=None))
        self.assertEqual(self.qbt.cap_commands, [cap_bytes(10)])
        self.clock.advance(60)
        with self.assertLogs("fritz_qbt", level="WARNING"):
            self.assertTrue(self.poll(90, own=None))
        self.assertEqual(self.qbt.cap_commands, [cap_bytes(10)])

    def test_missing_own_or_counter_window_blocks_increase(self):
        for missing in ("own", "window"):
            self.controller.adaptive_policy.reset()
            self.qbt.cap_commands.clear()
            self.qbt.limit = cap_bytes(100)
            if missing == "window":
                self.controller.upload_history.reset()
            for _ in range(5):
                self.assertTrue(self.poll(40, own=None if missing == "own" else 20))
                # Polling without intervening counter observations cannot grant credit.
                self.clock.advance(60)
            with self.subTest(missing=missing):
                self.assertEqual(self.qbt.cap_commands, [])

    def test_above_soft_target_reduces_without_waiting(self):
        self.assertTrue(self.poll(76))
        self.assertLess(self.qbt.limit, cap_bytes(2500))
        self.assertEqual(len(self.qbt.cap_commands), 1)

    def test_statistics_error_allows_conservative_reduction_without_credit(self):
        self.qbt.limit = cap_bytes(6000)
        self.qbt.get_transfer_stats.side_effect = TransportError("unavailable")
        with self.assertLogs("fritz_qbt", level="WARNING"):
            self.assertTrue(self.poll(40))
        self.assertLessEqual(self.qbt.limit, cap_bytes(3500))
        self.assertEqual(self.controller.failures, 0)

    def test_alternative_profile_stale_future_and_backwards_samples_do_not_write(self):
        self.qbt.mode = True
        with self.assertLogs("fritz_qbt", level="WARNING"):
            self.assertFalse(self.poll(80))
        self.qbt.mode = False
        for age in (151, -16):
            with self.subTest(age=age), self.assertLogs("fritz_qbt", level="WARNING"):
                self.assertFalse(self.poll(80, age=age))
        self.assertTrue(self.poll())
        with self.assertLogs("fritz_qbt", level="WARNING"):
            self.assertFalse(self.poll(80, age=1))
        self.assertEqual(self.qbt.cap_commands + self.qbt.commands, [])

    def test_freshness_is_rechecked_immediately_before_setter(self):
        original = self.qbt.ensure_upload_limit

        def delayed(*args, **kwargs):
            self.clock.advance(151)
            return original(*args, **kwargs)

        self.qbt.ensure_upload_limit = delayed
        with self.assertLogs("fritz_qbt", level="WARNING"):
            self.assertFalse(self.poll(80))
        self.assertEqual(self.qbt.cap_commands, [])

    def test_external_lower_cap_during_prewrite_restarts_recovery_and_defers_increase(self):
        self.assertTrue(self.poll())
        for _ in range(2):
            self.advance()
            self.assertTrue(self.poll())
        original = self.qbt.ensure_upload_limit

        def changed(*args, **kwargs):
            self.qbt.limit = cap_bytes(10)
            return original(*args, **kwargs)

        self.qbt.ensure_upload_limit = changed
        self.advance()
        self.assertTrue(self.poll())
        self.assertEqual(self.qbt.cap_commands, [])
        self.assertEqual(self.qbt.limit, cap_bytes(10))

    def test_counter_reset_at_final_increase_recheck_cancels_write(self):
        self.assertTrue(self.poll())
        for _ in range(2):
            self.advance()
            self.assertTrue(self.poll())
        self.advance()
        self.controller._next_stats_at = self.clock.mono + 5  # Force the read into the final guard.

        def restarted():
            self.clock.advance(0.01)
            return TransferStats(0, 0)

        self.qbt.get_transfer_stats.side_effect = restarted
        self.assertTrue(self.poll())
        self.assertEqual(self.qbt.cap_commands, [])
        self.assertEqual(self.qbt.limit, cap_bytes(2500))

    def test_counter_error_at_final_increase_recheck_cancels_write(self):
        self.assertTrue(self.poll())
        for _ in range(2):
            self.advance()
            self.assertTrue(self.poll())
        self.advance()
        self.controller._next_stats_at = self.clock.mono + 5
        self.qbt.get_transfer_stats.side_effect = TransportError("unavailable")
        with self.assertLogs("fritz_qbt", level="WARNING"):
            self.assertTrue(self.poll())
        self.assertEqual(self.qbt.cap_commands, [])

    def test_duplicate_sample_does_not_redecide_or_write(self):
        self.recover()
        self.qbt.cap_commands.clear()
        self.controller.adaptive_policy.decide = Mock(side_effect=AssertionError("duplicate cannot decide"))
        self.assertTrue(self.controller.poll_once())
        self.assertEqual(self.qbt.cap_commands, [])

    def test_selected_adaptive_observes_counters_even_with_shadow_disabled(self):
        self.assertFalse(self.settings.adaptive.shadow_enabled)
        self.assertTrue(self.poll())
        self.qbt.get_transfer_stats.assert_called_once()

    def test_modulation_recovery_requires_new_upload_window_then_existing_adaptive_delay(self):
        self.settings = replace(self.settings, docsis=DocsisSettings(modulation_guard=True))
        self.controller = Controller(self.settings, self.fritz, self.qbt, dry_run=False,
                                     wall_clock=lambda: self.clock.wall, monotonic=lambda: self.clock.mono)
        self.fritz.read_channels.return_value = parse_upstream_channels(channels(("4QAM",) + ("64QAM",) * 3))
        with self.assertLogs("fritz_qbt", level="WARNING"):
            self.assertTrue(self.poll())
        self.assertEqual(self.qbt.limit, cap_bytes(10))
        self.fritz.read_channels.return_value = parse_upstream_channels(channels(("16QAM",) * 4))
        for minute in range(1, 6):
            self.advance()
            self.assertTrue(self.poll())
            if minute < 5:
                self.assertEqual(self.qbt.limit, cap_bytes(10))
        self.assertGreater(self.qbt.limit, cap_bytes(10))
        self.assertLessEqual(self.qbt.limit - cap_bytes(10), 500_000)

    def enable_guard(self, modulations):
        self.controller.settings = replace(self.settings, docsis=DocsisSettings(modulation_guard=True))
        self.fritz.read_channels.return_value = parse_upstream_channels(channels(modulations))

    def test_persistent_8qam_allows_smaller_ramps_above_300kbps(self):
        self.enable_guard(("8QAM",) + ("64QAM",) * 3)
        self.assertTrue(self.poll())
        for minute in range(1, 6):
            previous = self.qbt.limit
            self.advance()
            self.assertTrue(self.poll())
            if minute < 3:
                self.assertEqual(self.qbt.limit, previous)
            else:
                self.assertGreaterEqual(self.qbt.limit, previous)
                self.assertLessEqual(self.qbt.limit - previous, 250_000)
            self.assertTrue(self.controller.modulation_recovery.degraded)
        self.assertGreater(self.qbt.limit, cap_bytes(300))
        self.assertGreaterEqual(len(self.qbt.cap_commands), 2)
        self.assertEqual(self.controller._adaptive_profile().target_percent, 70)

    def test_healthy_hold_runs_alongside_upload_recovery_without_second_wait(self):
        self.enable_guard(("8QAM",) + ("64QAM",) * 3)
        self.assertTrue(self.poll())
        self.advance()
        self.fritz.read_channels.return_value = parse_upstream_channels(channels(("16QAM",) * 4))
        for minute in range(4):
            if minute:
                self.advance()
            previous = self.qbt.limit
            self.assertTrue(self.poll())
            if minute < 3:
                self.assertTrue(self.controller.modulation_recovery.degraded)
                self.assertEqual(self.qbt.limit, previous)
            else:
                self.assertFalse(self.controller.modulation_recovery.degraded)
                self.assertGreater(self.qbt.limit, previous)
        self.assertEqual(self.controller._adaptive_profile().target_percent, 75)

    def test_8qam_dry_run_logs_profile_and_never_sets_limits(self):
        self.enable_guard(("8QAM",) + ("64QAM",) * 3)
        self.controller.dry_run = True
        with self.assertLogs("fritz_qbt", level="INFO") as logs:
            self.recover()
        self.assertEqual(self.qbt.cap_commands, [])
        output = "\n".join(logs.output)
        self.assertIn("profile=cautious target=70.0%", output)
        self.assertIn("DRY-RUN: would set adaptive", output)

    def test_live_low_usage_emergency_recovery_uses_cautious_ramp(self):
        self.upload_speed = 4096
        settings = replace(self.settings, docsis=DocsisSettings(modulation_guard=True))
        self.controller = Controller(settings, self.fritz, self.qbt, dry_run=False,
                                     wall_clock=lambda: self.clock.wall, monotonic=lambda: self.clock.mono)
        self.fritz.read_channels.return_value = parse_upstream_channels(channels(("4QAM",) + ("64QAM",) * 3))
        with self.assertLogs("fritz_qbt", level="WARNING"):
            self.assertTrue(self.poll(total=30, own=0.5))
        self.fritz.read_channels.return_value = parse_upstream_channels(channels(("8QAM",) + ("64QAM",) * 3))
        for minute in range(1, 6):
            self.advance()
            self.assertTrue(self.poll(total=30, own=0.5))
            if minute < 5:
                self.assertEqual(self.qbt.limit, cap_bytes(10))
        self.assertGreater(self.qbt.limit, cap_bytes(10))
        self.assertLessEqual(self.qbt.limit - cap_bytes(10), 250_000)
        self.assertEqual(len(self.qbt.cap_commands), 2)

    def test_utilization_failure_restarts_pending_healthy_hold(self):
        self.enable_guard(("8QAM",) + ("64QAM",) * 3)
        self.assertTrue(self.poll())
        self.advance()
        self.fritz.read_channels.return_value = parse_upstream_channels(channels(("16QAM",) * 4))
        self.assertTrue(self.poll())
        self.advance()
        self.fritz.read_sample.side_effect = TransportError("unavailable")
        with self.assertLogs("fritz_qbt", level="WARNING"):
            self.assertFalse(self.poll())
        self.fritz.read_sample.side_effect = None
        for minute in range(4):
            self.advance()
            self.assertTrue(self.poll())
            self.assertEqual(self.controller.modulation_recovery.degraded, minute < 3)

    def test_new_8qam_profile_can_tighten_on_duplicate_utilization(self):
        self.enable_guard(("16QAM",) * 4)
        self.assertTrue(self.poll(total=50, own=0))
        self.qbt.cap_commands.clear()
        self.fritz.read_channels.return_value = parse_upstream_channels(channels(("8QAM",) + ("64QAM",) * 3))
        self.assertTrue(self.poll(total=50, own=0))
        self.assertEqual(self.qbt.cap_commands, [cap_bytes(2000)])
        self.qbt.cap_commands.clear()
        self.fritz.read_channels.return_value = parse_upstream_channels(channels(("16QAM",) * 4))
        self.assertTrue(self.poll(total=50, own=0))
        self.assertEqual(self.qbt.cap_commands, [])
