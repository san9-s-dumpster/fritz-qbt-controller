from dataclasses import replace
import unittest
from unittest.mock import Mock

from fritz_qbt.adaptive import AdaptivePolicy, AdaptiveSettings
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


class DynamicCapacityTests(unittest.TestCase):
    def setUp(self):
        endpoint = Endpoint("http://example.invalid", "user", "test-secret")
        self.clock = Clock()
        self.settings = Settings(endpoint, endpoint, strategy="adaptive",
                                 adaptive=AdaptiveSettings(startup_budget_fraction=0),
                                 docsis=DocsisSettings(dynamic_capacity=True))
        self.fritz = Mock()
        self.fritz.read_channels.return_value = parse_upstream_channels(channels(("64QAM",)))
        self.qbt = FakeTierQbt(self.clock)
        self.qbt.limit = cap_bytes(6000)
        self.qbt.get_transfer_stats = Mock(return_value=TransferStats(123456, 0))
        self.controller = self.make_controller()

    def make_controller(self, dry_run=False):
        return Controller(self.settings, self.fritz, self.qbt, dry_run=dry_run,
                          wall_clock=lambda: self.clock.wall, monotonic=lambda: self.clock.mono)

    def poll(self, total=40, stamp=None):
        self.fritz.read_sample.return_value = Sample(self.clock.wall if stamp is None else stamp, total, 0)
        return self.controller.poll_once()

    def test_model_replaces_static_node_estimate_but_keeps_personal_uplink(self):
        self.assertTrue(self.poll())
        self.assertAlmostEqual(self.controller._node_capacity, 24.576)
        self.assertLessEqual(self.qbt.limit, 1_075_200)
        self.assertEqual(self.controller.settings.adaptive.own_connection_mbps, 80)

    def test_stepped_policy_uses_dynamic_headroom_too(self):
        self.settings = replace(self.settings, strategy="tiers")
        self.controller = self.make_controller()
        self.fritz.read_channels.return_value = parse_upstream_channels(channels(("4QAM",)))
        self.assertTrue(self.poll(60))
        self.assertEqual(self.qbt.limit, cap_bytes(100))

    def test_dynamic_capacity_is_not_polled_when_disabled(self):
        self.settings = replace(self.settings, docsis=DocsisSettings())
        self.controller = self.make_controller()
        self.assertTrue(self.poll())
        self.fritz.read_channels.assert_not_called()

    def test_missing_channel_data_blocks_increases_but_not_utilization_emergency(self):
        self.fritz.read_channels.side_effect = TransportError("unavailable")
        self.qbt.limit = cap_bytes(100)
        with self.assertLogs("fritz_qbt", level="WARNING"):
            self.assertTrue(self.poll())
        self.assertEqual(self.qbt.cap_commands, [])
        self.clock.advance(60)
        with self.assertLogs("fritz_qbt", level="WARNING"):
            self.assertTrue(self.poll(80))
        self.assertEqual(self.qbt.limit, cap_bytes(10))

    def test_unknown_channel_model_cannot_raise_a_tier_cap_even_with_zero_release_delay(self):
        self.settings = replace(self.settings, strategy="tiers", tiers=TierSettings(release_seconds=0))
        self.controller = self.make_controller()
        self.qbt.limit = cap_bytes(10)
        self.fritz.read_channels.return_value = parse_upstream_channels(channels(("unknown",)))
        for _ in range(5):
            self.assertTrue(self.poll(0))
            self.clock.advance(60)
        self.assertEqual(self.qbt.cap_commands, [])

    def test_capacity_drop_can_reduce_even_when_utilization_sample_is_duplicate(self):
        self.assertTrue(self.poll(0))
        first_limit = self.qbt.limit
        stamp = self.controller.last_processed
        self.clock.advance(60)
        self.fritz.read_channels.return_value = parse_upstream_channels(channels(("4QAM",)))
        self.assertTrue(self.poll(0, stamp=stamp))
        self.assertLess(self.qbt.limit, first_limit)

    def test_capacity_change_preserves_measurements_and_policy_state(self):
        self.controller._read_docsis()
        self.controller.upload_history.add(self.clock.wall - 10, self.clock.wall - 10, self.clock.mono - 10, 0)
        self.controller.upload_history.add(self.clock.wall - 5, self.clock.wall - 5, self.clock.mono - 5, 1000)
        history = list(self.controller.upload_history.readings)
        self.controller.adaptive_policy._safe_since = self.clock.mono
        self.controller.adaptive_policy._background.append((self.clock.wall, 50))
        self.controller.tier_policy._release_since = self.clock.mono
        self.clock.advance(60)
        self.fritz.read_channels.return_value = parse_upstream_channels(channels(("16QAM",)))
        self.controller._read_docsis()
        self.assertEqual(list(self.controller.upload_history.readings), history)
        self.assertEqual(self.controller.adaptive_policy._safe_since, self.clock.mono - 60)
        self.assertEqual(list(self.controller.adaptive_policy._background), [(self.clock.wall - 60, 50)])
        self.assertEqual(self.controller.tier_policy._release_since, self.clock.mono - 60)

    def test_observation_age_is_checked_at_final_write(self):
        original = self.qbt.ensure_upload_limit

        def delayed(*args, **kwargs):
            self.clock.advance(91)
            return original(*args, **kwargs)

        self.qbt.ensure_upload_limit = delayed
        with self.assertLogs("fritz_qbt", level="WARNING"):
            self.assertFalse(self.poll())
        self.assertEqual(self.qbt.cap_commands, [])

    def test_dry_run_and_repeat_polls_do_not_send_repeated_commands(self):
        self.controller = self.make_controller(dry_run=True)
        self.assertTrue(self.poll())
        self.assertEqual(self.qbt.cap_commands, [])
        self.controller = self.make_controller()
        for _ in range(4):
            self.assertTrue(self.poll())
            self.clock.advance(60)
        self.assertEqual(len(self.qbt.cap_commands), 1)

    def test_capacity_used_for_credit_and_budget_are_the_same(self):
        policy = AdaptivePolicy(AdaptiveSettings(), TierSettings())
        decision = policy.decide(Sample(1000, 40, 20), cap_bytes(2500),
                                 UploadWindow(100_000, 60, 60), 0, node_capacity_mbps=8)
        self.assertEqual(decision.credited_percent, 10)
        self.assertEqual(decision.background_percent, 30)
        self.assertLessEqual(decision.budget_bytes, 450_000)
