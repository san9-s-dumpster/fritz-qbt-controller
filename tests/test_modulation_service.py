from dataclasses import replace
import unittest
from unittest.mock import Mock

from fritz_qbt.config import Endpoint, Settings
from fritz_qbt.docsis import DocsisSettings, parse_upstream_channels
from fritz_qbt.errors import TransportError
from fritz_qbt.fritzbox import Sample
from fritz_qbt.qbittorrent import TransferStats
from fritz_qbt.service import Controller
from fritz_qbt.tiers import cap_bytes
from tests.test_docsis import channels
from tests.test_service import Clock
from tests.test_tier_service import FakeTierQbt


class ModulationServiceTests(unittest.TestCase):
    def setUp(self):
        endpoint = Endpoint("http://example.invalid", "user", "test-secret")
        self.settings = Settings(endpoint, endpoint, strategy="tiers",
                                 docsis=DocsisSettings(modulation_guard=True, expected_upstream_channels=4))
        self.clock = Clock()
        self.fritz = Mock()
        self.fritz.read_channels.return_value = parse_upstream_channels(channels(("64QAM",) * 3 + ("4QAM",)))
        self.fritz.read_sample.return_value = Sample(self.clock.wall, 0)
        self.qbt = FakeTierQbt(self.clock)
        self.qbt.limit = cap_bytes(2500)
        self.qbt.get_transfer_stats = Mock(return_value=TransferStats(123456, 0))
        self.controller = self.make_controller()

    def make_controller(self, dry_run=False):
        return Controller(self.settings, self.fritz, self.qbt, dry_run=dry_run,
                          wall_clock=lambda: self.clock.wall, monotonic=lambda: self.clock.mono)

    def poll(self, modulations=None, total=0, age=0):
        if modulations is not None:
            self.fritz.read_channels.return_value = parse_upstream_channels(channels(modulations))
        self.fritz.read_sample.return_value = Sample(self.clock.wall - age, total)
        return self.controller.poll_once()

    def test_one_bad_channel_overrides_tiers_and_adaptive_without_counter_or_utilization_read(self):
        for strategy in ("tiers", "adaptive"):
            self.settings = replace(self.settings, strategy=strategy)
            self.qbt.limit = cap_bytes(2500)
            self.controller = self.make_controller()
            self.fritz.read_sample.side_effect = TransportError("utilization unavailable")
            def stats():
                self.assertEqual(self.qbt.limit, cap_bytes(10))
                raise TransportError("counter unavailable")
            self.qbt.get_transfer_stats.side_effect = stats
            with self.subTest(strategy=strategy), self.assertLogs("fritz_qbt", level="WARNING"):
                self.assertTrue(self.poll())
            self.assertEqual(self.qbt.limit, cap_bytes(10))
            self.fritz.read_sample.assert_not_called()
        self.assertEqual(self.qbt.commands, [])

    def test_dry_run_changes_neither_limits_nor_mode(self):
        self.controller = self.make_controller(dry_run=True)
        with self.assertLogs("fritz_qbt", level="INFO") as logs:
            self.assertTrue(self.poll())
        self.assertEqual(self.qbt.cap_commands + self.qbt.commands, [])
        self.assertEqual(self.qbt.limit, cap_bytes(2500))
        self.assertIn("DRY-RUN: would set modulation emergency", "\n".join(logs.output))

    def test_repeated_degraded_polls_do_not_repeat_cap_commands(self):
        for _ in range(5):
            with self.assertLogs("fritz_qbt", level="WARNING"):
                self.assertTrue(self.poll())
            self.clock.advance(60)
        self.assertEqual(self.qbt.cap_commands, [cap_bytes(10)])

    def test_existing_lower_cap_is_preserved(self):
        self.qbt.limit = 1024
        with self.assertLogs("fritz_qbt", level="WARNING"):
            self.assertTrue(self.poll())
        self.assertEqual(self.qbt.cap_commands, [])
        self.assertEqual(self.qbt.limit, 1024)

    def test_unlimited_upload_is_reduced_to_emergency(self):
        self.qbt.limit = 0
        with self.assertLogs("fritz_qbt", level="WARNING"):
            self.assertTrue(self.poll())
        self.assertEqual(self.qbt.limit, cap_bytes(10))

    def test_external_lower_cap_at_prewrite_is_never_raised(self):
        original = self.qbt.ensure_upload_limit
        def changed(*args, **kwargs):
            self.qbt.limit = 1024
            return original(*args, **kwargs)
        self.qbt.ensure_upload_limit = changed
        with self.assertLogs("fritz_qbt", level="WARNING"):
            self.assertTrue(self.poll())
        self.assertEqual(self.qbt.limit, 1024)
        self.assertEqual(self.qbt.cap_commands, [])

    def test_missing_or_unknown_data_cannot_release_an_emergency(self):
        with self.assertLogs("fritz_qbt", level="WARNING"):
            self.assertTrue(self.poll())
        for kind in ("missing", "unknown", "incomplete"):
            self.clock.advance(300)
            if kind == "missing":
                self.fritz.read_channels.side_effect = TransportError("unavailable")
            else:
                self.fritz.read_channels.side_effect = None
                self.fritz.read_channels.return_value = parse_upstream_channels(channels(
                    ("unknown",) * 4 if kind == "unknown" else ("64QAM",) * 3))
            with self.subTest(kind=kind), self.assertLogs("fritz_qbt", level="WARNING"):
                self.assertTrue(self.poll())
            self.assertEqual(self.qbt.limit, cap_bytes(10))
        self.assertEqual(self.qbt.cap_commands, [cap_bytes(10)])

    def test_guard_alone_keeps_static_capacity_and_normal_release_delay(self):
        with self.assertLogs("fritz_qbt", level="WARNING"):
            self.assertTrue(self.poll())
        for seconds, expected_kbps in ((60, 10), (120, 10), (60, 2500)):
            self.clock.advance(seconds)
            self.assertTrue(self.poll(("16QAM",) * 4))
            self.assertEqual(self.qbt.limit, cap_bytes(expected_kbps))
        self.assertEqual(self.qbt.cap_commands, [cap_bytes(10), cap_bytes(2500)])
        self.assertEqual(self.controller._node_capacity, 80)

    def test_regression_restarts_the_recovery_delay(self):
        with self.assertLogs("fritz_qbt", level="WARNING"):
            self.assertTrue(self.poll())
        self.clock.advance(60)
        self.assertTrue(self.poll(("16QAM",) * 4))
        self.clock.advance(120)
        with self.assertLogs("fritz_qbt", level="WARNING"):
            self.assertTrue(self.poll(("4QAM",) + ("64QAM",) * 3))
        for second in (60, 120):
            self.clock.advance(second)
            self.assertTrue(self.poll(("16QAM",) * 4))
            self.assertEqual(self.qbt.limit, cap_bytes(10))
        self.clock.advance(60)
        self.assertTrue(self.poll(("16QAM",) * 4))
        self.assertEqual(self.qbt.limit, cap_bytes(2500))

    def test_alternative_mode_is_not_changed_to_enforce_the_guard(self):
        self.qbt.mode = True
        with self.assertLogs("fritz_qbt", level="WARNING"):
            self.assertFalse(self.poll())
        self.assertEqual(self.qbt.cap_commands + self.qbt.commands, [])

    def test_channel_age_is_rechecked_before_an_emergency_write(self):
        original = self.qbt.ensure_upload_limit
        def delayed(*args, **kwargs):
            self.clock.advance(91)
            return original(*args, **kwargs)
        self.qbt.ensure_upload_limit = delayed
        with self.assertLogs("fritz_qbt", level="WARNING"):
            self.assertFalse(self.poll())
        self.assertEqual(self.qbt.cap_commands, [])

    def test_8qam_ceiling_applies_to_both_strategies_before_optional_stats(self):
        for strategy in ("tiers", "adaptive"):
            self.settings = replace(self.settings, strategy=strategy)
            self.controller = self.make_controller()
            self.qbt.limit = 0
            self.qbt.cap_commands.clear()
            def stats():
                self.assertEqual(self.qbt.limit, cap_bytes(300))
                return TransferStats(123456, 0)
            self.qbt.get_transfer_stats.side_effect = stats
            with self.subTest(strategy=strategy):
                self.assertTrue(self.poll(("8QAM",) + ("64QAM",) * 3))
                self.assertEqual(self.qbt.cap_commands, [cap_bytes(300)])
        self.assertEqual(self.qbt.commands, [])

    def test_8qam_is_a_ceiling_and_stricter_utilization_limits_win(self):
        for strategy, total, expected in (("tiers", 70, 100), ("tiers", 80, 10), ("adaptive", 80, 10)):
            self.settings = replace(self.settings, strategy=strategy)
            self.controller = self.make_controller()
            self.qbt.limit = cap_bytes(2500)
            self.qbt.cap_commands.clear()
            with self.subTest(strategy=strategy, total=total):
                self.assertTrue(self.poll(("8QAM",) + ("64QAM",) * 3, total=total))
                self.assertEqual(self.qbt.cap_commands, [cap_bytes(expected)])

    def test_8qam_dry_run_does_not_write(self):
        self.controller = self.make_controller(dry_run=True)
        with self.assertLogs("fritz_qbt", level="INFO") as logs:
            self.assertTrue(self.poll(("8QAM",) + ("64QAM",) * 3))
        self.assertEqual(self.qbt.cap_commands + self.qbt.commands, [])
        self.assertEqual(self.controller._simulated_limit, cap_bytes(300))
        self.assertIn("8-QAM upload ceiling", "\n".join(logs.output))

    def test_8qam_repeated_polls_send_one_command(self):
        for _ in range(5):
            self.assertTrue(self.poll(("8QAM",) + ("64QAM",) * 3))
            self.clock.advance(60)
        self.assertEqual(self.qbt.cap_commands, [cap_bytes(300)])

    def test_4_to_8_to_16_each_requires_sustained_improvement(self):
        with self.assertLogs("fritz_qbt", level="WARNING"):
            self.assertTrue(self.poll())
        for minute in range(1, 5):
            self.clock.advance(60)
            self.assertTrue(self.poll(("8QAM",) + ("64QAM",) * 3))
            self.assertEqual(self.qbt.limit, cap_bytes(10 if minute < 4 else 300))
        # Spend long enough at the ceiling to expose an incorrectly reused timer.
        for _ in range(4):
            self.clock.advance(60)
            self.assertTrue(self.poll())
        for minute in range(1, 5):
            self.clock.advance(60)
            self.assertTrue(self.poll(("16QAM",) * 4))
            self.assertEqual(self.qbt.limit, cap_bytes(300 if minute < 4 else 2500))
        self.assertEqual(self.qbt.cap_commands, [cap_bytes(n) for n in (10, 300, 2500)])

    def test_8qam_regression_restarts_healthy_recovery(self):
        self.assertTrue(self.poll(("8QAM",) + ("64QAM",) * 3))
        self.clock.advance(60)
        self.assertTrue(self.poll(("16QAM",) * 4))
        self.clock.advance(120)
        self.assertTrue(self.poll(("8QAM",) + ("64QAM",) * 3))
        for minute in range(1, 5):
            self.clock.advance(60)
            self.assertTrue(self.poll(("16QAM",) * 4))
            self.assertEqual(self.qbt.limit, cap_bytes(300 if minute < 4 else 2500))

    def test_fresh_8qam_tightens_even_with_stale_or_failed_utilization(self):
        for strategy in ("tiers", "adaptive"):
            for kind in ("stale", "future", "connection"):
                for current in (0, cap_bytes(2500), 1024):
                    self.settings = replace(self.settings, strategy=strategy)
                    self.controller = self.make_controller()
                    self.qbt.limit = current
                    self.qbt.cap_commands.clear()
                    self.fritz.read_sample.side_effect = (TransportError("unavailable")
                                                         if kind == "connection" else None)
                    with self.subTest(strategy=strategy, kind=kind, current=current), \
                            self.assertLogs("fritz_qbt", level="WARNING"):
                        self.assertFalse(self.poll(("8QAM",) + ("64QAM",) * 3,
                                                   age=151 if kind == "stale" else -11 if kind == "future" else 0))
                    expected = cap_bytes(300) if current == 0 else min(current, cap_bytes(300))
                    self.assertEqual(self.qbt.limit, expected)
                    self.assertEqual(len(self.qbt.cap_commands), int(expected != current))

    def test_duplicate_utilization_permits_8qam_reduction_but_never_increase(self):
        for strategy in ("tiers", "adaptive"):
            for total in (0, 80):
                self.settings = replace(self.settings, strategy=strategy)
                self.controller = self.make_controller()
                self.qbt.limit = cap_bytes(2500)
                self.assertTrue(self.poll(("16QAM",) * 4, total=total))
                self.qbt.limit = cap_bytes(2500)  # An external change on a duplicate sample.
                self.qbt.cap_commands.clear()
                with self.subTest(strategy=strategy, total=total):
                    self.assertTrue(self.poll(("8QAM",) + ("64QAM",) * 3, total=total))
                    self.assertEqual(self.qbt.cap_commands, [cap_bytes(10 if total == 80 else 300)])
                    self.qbt.limit = 1024
                    self.qbt.cap_commands.clear()
                    self.assertTrue(self.poll(("16QAM",) * 4, total=total))
                    self.assertEqual(self.qbt.cap_commands, [])

    def test_channel_age_is_rechecked_for_8qam_with_static_capacity(self):
        original = self.qbt.ensure_upload_limit
        def delayed(*args, **kwargs):
            self.clock.advance(91)
            return original(*args, **kwargs)
        self.qbt.ensure_upload_limit = delayed
        with self.assertLogs("fritz_qbt", level="WARNING"):
            self.assertFalse(self.poll(("8QAM",) + ("64QAM",) * 3))
        self.assertEqual(self.qbt.cap_commands, [])

    def test_external_lower_cap_at_8qam_prewrite_requires_recovery(self):
        original = self.qbt.ensure_upload_limit
        def changed(*args, **kwargs):
            self.qbt.limit = 1024
            return original(*args, **kwargs)
        self.qbt.ensure_upload_limit = changed
        self.assertTrue(self.poll(("8QAM",) + ("64QAM",) * 3))
        self.assertEqual(self.qbt.cap_commands, [])
        self.assertEqual(self.qbt.limit, 1024)
