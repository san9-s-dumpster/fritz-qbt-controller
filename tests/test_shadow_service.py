from dataclasses import replace
import threading
import unittest
from unittest.mock import Mock

from fritz_qbt.adaptive import AdaptiveDecision, AdaptiveSettings
from fritz_qbt.config import Endpoint, Settings
from fritz_qbt.docsis import DocsisSettings, parse_upstream_channels
from fritz_qbt.errors import TransportError
from fritz_qbt.fritzbox import Sample
from fritz_qbt.qbittorrent import TransferStats
from fritz_qbt.service import Controller
from fritz_qbt.tiers import cap_bytes
from tests.test_service import Clock
from tests.test_docsis import channels
from tests.test_tier_service import FakeTierQbt


class ShadowServiceTests(unittest.TestCase):
    def setUp(self):
        endpoint = Endpoint("http://example.invalid", "test-user", "test-secret")
        self.settings = Settings(endpoint, endpoint, strategy="tiers",
                                 adaptive=AdaptiveSettings(shadow_enabled=True, startup_budget_fraction=0))
        self.clock = Clock()
        self.fritz = Mock()
        self.qbt = FakeTierQbt(self.clock)
        self.qbt.limit = cap_bytes(2500)
        self.qbt.get_transfer_stats = Mock(return_value=TransferStats(200_000_000, 123))
        self.controller = Controller(self.settings, self.fritz, self.qbt,
                                     wall_clock=lambda: self.clock.wall, monotonic=lambda: self.clock.mono)

    def poll(self, percent=40, own=20, age=0):
        self.fritz.read_sample.return_value = Sample(self.clock.wall - age, percent, own)
        return self.controller.poll_once()

    def prime(self):
        for second in range(-65, 1, 5):
            self.controller.upload_history.add(self.clock.wall + second, self.clock.wall + second,
                                               self.clock.mono + second, (second + 65) * 2_000_000)

    def test_shadow_logs_paired_own_and_real_average_not_instantaneous_speed(self):
        self.prime()
        with self.assertLogs("fritz_qbt", level="INFO") as logs:
            self.assertTrue(self.poll())
        output = "\n".join(logs.output)
        self.assertIn("window unverified", output)
        self.assertIn("own=20.00% neighbors=20.00% credited=20.00pp", output)
        self.assertIn("qbt_window=1.91 MiB/s", output)
        self.assertEqual(self.qbt.cap_commands + self.qbt.commands, [])

    def test_apply_only_sends_legacy_decision_even_if_shadow_proposes_another_cap(self):
        self.controller.dry_run = False
        self.controller.adaptive_policy.decide = Mock(return_value=AdaptiveDecision(
            9_000_000, 20, 20, 9_000_000, "shadow test"))
        self.assertTrue(self.poll())
        self.assertEqual(self.qbt.cap_commands, [cap_bytes(1500)])
        self.assertEqual(self.qbt.commands, [])

    def test_dry_run_shadow_compares_actual_cap_not_simulated_legacy_cap(self):
        self.assertTrue(self.poll())
        self.clock.advance(60)
        self.controller.adaptive_policy.decide = Mock(return_value=AdaptiveDecision(
            cap_bytes(2500), 0, 40, cap_bytes(2500), "test"))
        self.assertTrue(self.poll())
        self.assertEqual(self.controller.adaptive_policy.decide.call_args.args[1], cap_bytes(2500))
        self.assertEqual(self.controller._simulated_limit, cap_bytes(1500))

    def test_failed_shadow_statistics_does_not_block_legacy_emergency(self):
        self.controller.dry_run = False
        self.qbt.get_transfer_stats.side_effect = TransportError("unavailable")
        with self.assertLogs("fritz_qbt", level="WARNING"):
            self.assertTrue(self.poll(80, own=None))
        self.assertEqual(self.qbt.cap_commands, [cap_bytes(10)])
        self.assertEqual(self.controller.failures, 0)
        self.assertEqual(len(self.controller.upload_history.readings), 0)

    def test_statistics_failure_has_its_own_backoff(self):
        self.qbt.get_transfer_stats.side_effect = TransportError("unavailable")
        with self.assertLogs("fritz_qbt", level="WARNING"):
            self.assertTrue(self.poll())
        self.clock.advance(5)
        self.assertTrue(self.poll())
        self.assertEqual(self.qbt.get_transfer_stats.call_count, 1)
        self.clock.advance(55)
        with self.assertLogs("fritz_qbt", level="WARNING"):
            self.assertTrue(self.poll())
        self.assertEqual(self.qbt.get_transfer_stats.call_count, 2)
        self.assertEqual(self.controller._next_stats_at - self.clock.mono, 120)

    def test_router_failure_or_stale_data_invalidates_shadow_without_stats_reads(self):
        self.prime()
        with self.assertLogs("fritz_qbt", level="WARNING"):
            self.assertFalse(self.poll(age=151))
        self.assertEqual(len(self.controller.upload_history.readings), 0)
        self.qbt.get_transfer_stats.assert_not_called()

    def test_duplicates_never_advance_shadow_recovery(self):
        self.assertTrue(self.poll())
        original = self.controller.adaptive_policy.decide
        self.controller.adaptive_policy.decide = Mock(wraps=original)
        self.clock.advance(60)
        self.assertTrue(self.poll(age=60))
        self.controller.adaptive_policy.decide.assert_not_called()

    def test_frequent_counter_reads_keep_router_minute_cadence(self):
        starts = []
        counters = []
        origin = self.clock.wall
        stop = threading.Event()

        def router():
            starts.append(self.clock.wall - origin)
            return Sample(self.clock.wall, 40, 20)

        def stats():
            counters.append(self.clock.wall - origin)
            return TransferStats(int((self.clock.wall - origin) * 1_000_000), 1_000_000)

        def wait(delay):
            self.clock.advance(delay)
            if self.clock.wall - origin >= 130:
                stop.set()

        self.fritz.read_sample.side_effect = router
        self.qbt.get_transfer_stats.side_effect = stats
        stop.wait = wait
        self.controller.run(stop)
        self.assertEqual(starts, [0, 60, 120])
        self.assertEqual(counters, list(range(0, 130, 5)))
        self.assertEqual(self.qbt.cap_commands + self.qbt.commands, [])

    def test_router_backoff_does_not_make_extra_statistics_requests(self):
        self.fritz.read_sample.side_effect = TransportError("unavailable")
        stop = Mock()
        stop.is_set.side_effect = [False, True]
        with self.assertLogs("fritz_qbt", level="WARNING"):
            self.controller.run(stop)
        stop.wait.assert_called_once_with(60)
        self.qbt.get_transfer_stats.assert_not_called()

    def test_disabling_shadow_restores_original_request_pattern(self):
        self.controller.settings = replace(self.settings, adaptive=AdaptiveSettings())
        self.assertTrue(self.poll())
        self.qbt.get_transfer_stats.assert_not_called()

    def test_8qam_changes_shadow_profile_while_tiers_keep_own_rules(self):
        self.controller.settings = replace(self.settings, docsis=DocsisSettings(modulation_guard=True))
        self.fritz.read_channels.return_value = parse_upstream_channels(channels(("8QAM",) + ("64QAM",) * 3))
        self.controller.adaptive_policy.decide = Mock(wraps=self.controller.adaptive_policy.decide)
        self.controller.dry_run = False
        self.prime()
        with self.assertLogs("fritz_qbt", level="INFO") as logs:
            self.assertTrue(self.poll())
        profile = self.controller.adaptive_policy.decide.call_args.args[-1]
        self.assertEqual((profile.target_percent, profile.ramp_upload_kbps, profile.ramp_headroom_fraction),
                         (70, 250, 0.125))
        self.assertIn("SHADOW ONLY (window unverified): profile=cautious", "\n".join(logs.output))
        self.assertEqual(self.qbt.cap_commands, [cap_bytes(1500)])

    def test_shadow_startup_proposal_does_not_own_control(self):
        self.settings = replace(self.settings, adaptive=AdaptiveSettings(shadow_enabled=True))
        self.controller = Controller(self.settings, self.fritz, self.qbt, dry_run=False,
                                     wall_clock=lambda: self.clock.wall, monotonic=lambda: self.clock.mono)
        with self.assertLogs("fritz_qbt", level="INFO") as logs:
            self.assertTrue(self.poll())
        self.assertIn("startup: 50%", "\n".join(logs.output))
        self.assertEqual(self.qbt.cap_commands, [cap_bytes(1500)])
        self.assertFalse(self.controller._startup_pending)
