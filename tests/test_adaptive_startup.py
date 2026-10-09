from dataclasses import replace
import unittest
from unittest.mock import Mock

from fritz_qbt.adaptive import AdaptivePolicy, AdaptiveProfile, AdaptiveSettings
from fritz_qbt.config import Endpoint, Settings
from fritz_qbt.docsis import DocsisSettings, parse_upstream_channels
from fritz_qbt.errors import TransportError
from fritz_qbt.fritzbox import Sample
from fritz_qbt.qbittorrent import TransferStats
from fritz_qbt.service import Controller
from fritz_qbt.telemetry import UploadWindow
from fritz_qbt.tiers import TierSettings, cap_bytes
from tests.test_docsis import channels
from tests.test_service import Clock
from tests.test_tier_service import FakeTierQbt


class StartupPolicyTests(unittest.TestCase):
    def test_logged_startup_can_leave_emergency_without_upload_window(self):
        policy = AdaptivePolicy(AdaptiveSettings(), TierSettings())
        decision = policy.decide(Sample(1000, 12.05, 0.37), cap_bytes(10), None, 0,
                                 node_capacity_mbps=86.016, startup=True)
        self.assertEqual(decision.budget_bytes, cap_bytes(6750))
        self.assertEqual(decision.upload_bytes, cap_bytes(3350))
        self.assertEqual(decision.credited_percent, 0)
        self.assertIn("startup: 50%", decision.reason)

    def test_startup_ignores_own_credit_even_when_telemetry_is_available(self):
        policy = AdaptivePolicy(AdaptiveSettings(), TierSettings())
        decision = policy.decide(Sample(1000, 60, 50), cap_bytes(10), UploadWindow(5_000_000, 60, 60),
                                 0, startup=True)
        self.assertEqual(decision.background_percent, 60)
        self.assertEqual(decision.credited_percent, 0)
        self.assertEqual(decision.budget_bytes, cap_bytes(1500))
        self.assertLessEqual(decision.upload_bytes, decision.budget_bytes * 0.5)

    def test_initial_unlimited_low_and_high_limits_use_the_same_half_budget(self):
        for current in (0, cap_bytes(10), cap_bytes(6000)):
            policy = AdaptivePolicy(AdaptiveSettings(), TierSettings())
            decision = policy.decide(Sample(1000, 20, None), current, None, 0, startup=True)
            with self.subTest(current=current):
                self.assertEqual(decision.upload_bytes, cap_bytes(2700))
                self.assertLessEqual(decision.upload_bytes, decision.budget_bytes)

    def test_startup_respects_soft_target_emergency_and_cautious_profile(self):
        for total, profile in ((75, None), (80, None), (70, AdaptiveProfile(70, 250, 0.125))):
            policy = AdaptivePolicy(AdaptiveSettings(), TierSettings())
            decision = policy.decide(Sample(1000, total, None), cap_bytes(6000), None, 0,
                                     profile=profile, startup=True)
            with self.subTest(total=total):
                self.assertEqual(decision.upload_bytes, cap_bytes(10))
                self.assertNotIn("startup:", decision.reason)

    def test_zero_fraction_disables_startup_and_positive_fractions_stay_within_budget(self):
        for fraction in (0, 0.25, 0.5, 1):
            policy = AdaptivePolicy(AdaptiveSettings(startup_budget_fraction=fraction), TierSettings())
            decision = policy.decide(Sample(1000, 20, None), cap_bytes(10), None, 0, startup=True)
            with self.subTest(fraction=fraction):
                self.assertLessEqual(decision.upload_bytes, decision.budget_bytes)
                if fraction == 0:
                    self.assertEqual(decision.upload_bytes, cap_bytes(10))
                else:
                    self.assertGreater(decision.upload_bytes, cap_bytes(10))


class StartupServiceTests(unittest.TestCase):
    def setUp(self):
        endpoint = Endpoint("http://example.invalid", "test-user", "test-secret")
        self.settings = Settings(endpoint, endpoint, strategy="adaptive")
        self.clock = Clock()
        self.fritz = Mock()
        self.qbt = FakeTierQbt(self.clock)
        self.qbt.limit = cap_bytes(10)
        self.qbt.get_transfer_stats = Mock(return_value=TransferStats(123456, 0))
        self.controller = self.make_controller()

    def make_controller(self, dry_run=False):
        return Controller(self.settings, self.fritz, self.qbt, dry_run=dry_run,
                          wall_clock=lambda: self.clock.wall, monotonic=lambda: self.clock.mono)

    def poll(self, total=12.05, age=0):
        self.fritz.read_sample.return_value = Sample(self.clock.wall - age, total, None)
        return self.controller.poll_once()

    def test_startup_applies_once_then_brakes_on_next_high_sample(self):
        self.assertTrue(self.poll())
        self.assertEqual(self.qbt.cap_commands, [cap_bytes(3100)])
        self.clock.advance(60)
        self.assertTrue(self.poll(total=76))
        self.assertEqual(self.qbt.cap_commands, [cap_bytes(3100), cap_bytes(10)])
        self.clock.advance(60)
        self.assertTrue(self.poll())
        self.assertEqual(self.qbt.limit, cap_bytes(10))

    def test_startup_does_not_wait_for_counter_reads_or_working_stats_endpoint(self):
        def unavailable():
            self.assertEqual(self.qbt.limit, cap_bytes(3100))
            raise TransportError("stats unavailable")
        self.qbt.get_transfer_stats.side_effect = unavailable
        with self.assertLogs("fritz_qbt", level="WARNING"):
            self.assertTrue(self.poll())
        self.assertEqual(self.qbt.cap_commands, [cap_bytes(3100)])
        self.assertFalse(self.controller._startup_pending)

    def test_capacity_changes_do_not_rearm_startup(self):
        self.settings = replace(self.settings, docsis=DocsisSettings(dynamic_capacity=True))
        self.controller = self.make_controller()
        self.fritz.read_channels.return_value = parse_upstream_channels(channels(("32QAM", "32QAM", "64QAM", "32QAM")))
        self.assertTrue(self.poll())
        self.assertEqual(self.qbt.limit, cap_bytes(3350))
        self.clock.advance(60)
        self.fritz.read_channels.return_value = parse_upstream_channels(channels(("32QAM",) * 4))
        self.assertTrue(self.poll())
        self.assertEqual(self.qbt.cap_commands, [cap_bytes(3350)])

    def test_dry_run_proposes_startup_once_without_mutations(self):
        self.controller = self.make_controller(dry_run=True)
        with self.assertLogs("fritz_qbt", level="INFO") as logs:
            self.assertTrue(self.poll())
            self.clock.advance(60)
            self.assertTrue(self.poll())
        self.assertEqual(self.qbt.cap_commands + self.qbt.commands, [])
        self.assertEqual(self.qbt.limit, cap_bytes(10))
        self.assertEqual(sum("startup: 50%" in line for line in logs.output), 1)

    def test_stale_data_cannot_bootstrap_but_first_valid_sample_can(self):
        with self.assertLogs("fritz_qbt", level="WARNING"):
            self.assertFalse(self.poll(age=151))
        self.assertEqual(self.qbt.cap_commands, [])
        self.assertTrue(self.controller._startup_pending)
        self.clock.advance(60)
        self.assertTrue(self.poll())
        self.assertEqual(self.qbt.cap_commands, [cap_bytes(3100)])

    def test_cautious_profile_reduces_startup_budget_without_a_ramp_wait(self):
        self.settings = replace(self.settings, docsis=DocsisSettings(modulation_guard=True))
        self.controller = self.make_controller()
        self.fritz.read_channels.return_value = parse_upstream_channels(channels(("8QAM",) + ("64QAM",) * 3))
        self.assertTrue(self.poll())
        self.assertEqual(self.qbt.limit, cap_bytes(2850))

    def test_initial_critical_modulation_or_total_emergency_consumes_startup(self):
        self.settings = replace(self.settings, docsis=DocsisSettings(modulation_guard=True))
        self.controller = self.make_controller()
        self.fritz.read_channels.return_value = parse_upstream_channels(channels(("4QAM",) + ("64QAM",) * 3))
        with self.assertLogs("fritz_qbt", level="WARNING"):
            self.assertTrue(self.poll())
        self.fritz.read_channels.return_value = parse_upstream_channels(channels(("64QAM",) * 4))
        self.clock.advance(60)
        self.assertTrue(self.poll())
        self.assertEqual(self.qbt.limit, cap_bytes(10))
        self.assertFalse(self.controller._startup_pending)
        self.controller = self.make_controller()
        self.assertTrue(self.poll(total=80))
        self.clock.advance(60)
        self.assertTrue(self.poll())
        self.assertEqual(self.qbt.limit, cap_bytes(10))

    def test_missing_capacity_defers_startup_until_model_available(self):
        self.settings = replace(self.settings, docsis=DocsisSettings(dynamic_capacity=True))
        self.controller = self.make_controller()
        self.fritz.read_channels.side_effect = TransportError("channels unavailable")
        with self.assertLogs("fritz_qbt", level="WARNING"):
            self.assertTrue(self.poll())
        self.assertEqual(self.qbt.cap_commands, [])
        self.assertTrue(self.controller._startup_pending)
        self.fritz.read_channels.side_effect = None
        self.fritz.read_channels.return_value = parse_upstream_channels(channels())
        self.clock.advance(60)
        self.assertTrue(self.poll())
        self.assertGreater(self.qbt.limit, cap_bytes(10))

    def test_external_change_during_startup_cancels_the_write(self):
        original = self.qbt.ensure_upload_limit
        def changed(*args, **kwargs):
            self.qbt.limit = cap_bytes(100)
            return original(*args, **kwargs)
        self.qbt.ensure_upload_limit = changed
        self.assertTrue(self.poll())
        self.assertEqual(self.qbt.cap_commands, [])
        self.clock.advance(60)
        self.assertTrue(self.poll())
        self.assertEqual(self.qbt.limit, cap_bytes(100))
        self.assertFalse(self.controller._startup_pending)

    def test_ambiguous_startup_write_failure_does_not_retry_a_probe(self):
        original = self.qbt.ensure_upload_limit
        self.qbt.ensure_upload_limit = Mock(side_effect=TransportError("write unavailable"))
        with self.assertLogs("fritz_qbt", level="WARNING"):
            self.assertFalse(self.poll())
        self.qbt.ensure_upload_limit = original
        self.clock.advance(60)
        self.assertTrue(self.poll())
        self.assertEqual(self.qbt.cap_commands, [])

    def test_freshness_is_rechecked_before_startup_write(self):
        self.settings = replace(self.settings, docsis=DocsisSettings(modulation_guard=True))
        self.controller = self.make_controller()
        self.fritz.read_channels.return_value = parse_upstream_channels(channels())
        original = self.qbt.ensure_upload_limit
        def delayed(*args, **kwargs):
            self.clock.advance(91)
            return original(*args, **kwargs)
        self.qbt.ensure_upload_limit = delayed
        with self.assertLogs("fritz_qbt", level="WARNING"):
            self.assertFalse(self.poll())
        self.assertEqual(self.qbt.cap_commands, [])
