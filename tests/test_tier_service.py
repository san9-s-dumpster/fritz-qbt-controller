from dataclasses import replace
import unittest
from unittest.mock import Mock

from fritz_qbt.config import Endpoint, Settings
from fritz_qbt.errors import TransportError
from fritz_qbt.fritzbox import Sample
from fritz_qbt.service import Controller
from fritz_qbt.tiers import cap_bytes
from tests.test_service import Clock, FakeQbt


class FakeTierQbt(FakeQbt):
    def __init__(self, clock):
        super().__init__(clock)
        self.limit = 0
        self.cap_commands = []

    def get_upload_limit(self):
        self.reads += 1
        return self.limit

    def ensure_upload_limit(self, desired, *, dry_run=True, before_write=None):
        current = self.get_upload_limit()
        if not dry_run and current != desired and (before_write is None or before_write(current)):
            self.cap_commands.append(desired)
            self.limit = desired
        return self.limit


class TierServiceTests(unittest.TestCase):
    def setUp(self):
        endpoint = Endpoint("http://example.invalid", "user", "test-secret")
        self.settings = Settings(endpoint, endpoint, strategy="tiers")
        self.clock = Clock()
        self.fritz = Mock()
        self.qbt = FakeTierQbt(self.clock)
        self.controller = Controller(self.settings, self.fritz, self.qbt, dry_run=False,
                                     wall_clock=lambda: self.clock.wall, monotonic=lambda: self.clock.mono)

    def poll(self, percent, age=0):
        self.fritz.read_sample.return_value = Sample(self.clock.wall - age, percent)
        return self.controller.poll_once()

    def test_complete_tighten_emergency_and_delayed_release_sequence(self):
        self.assertTrue(self.poll(0))
        self.clock.advance(60)
        self.assertTrue(self.poll(60))
        self.clock.advance(60)
        self.assertTrue(self.poll(80))
        self.clock.advance(60)
        self.assertTrue(self.poll(69))
        self.clock.advance(120)
        self.assertTrue(self.poll(69))
        self.assertEqual(self.qbt.limit, cap_bytes(10))
        self.clock.advance(60)
        self.assertTrue(self.poll(69))
        self.assertEqual(self.qbt.cap_commands, [cap_bytes(n) for n in (2500, 600, 10, 100)])
        self.assertEqual(self.qbt.commands, [])

    def test_dry_run_simulates_but_sends_no_upload_or_mode_commands(self):
        self.controller.dry_run = True
        self.assertTrue(self.poll(60))
        self.clock.advance(60)
        self.assertTrue(self.poll(80))
        self.assertEqual(self.controller._simulated_limit, cap_bytes(10))
        self.assertEqual(self.qbt.limit, 0)
        self.assertEqual(self.qbt.cap_commands + self.qbt.commands, [])

    def test_duplicate_sample_cannot_increase_after_delay(self):
        self.qbt.limit = cap_bytes(10)
        self.assertTrue(self.poll(0))
        self.controller.settings = replace(self.settings, max_sample_age_seconds=300)
        self.clock.advance(180)
        self.assertTrue(self.poll(0, age=180))
        self.assertEqual(self.qbt.cap_commands, [])
        self.clock.advance(1)
        self.assertTrue(self.poll(0))
        self.assertEqual(self.qbt.cap_commands, [cap_bytes(2500)])

    def test_stale_future_and_regressing_data_do_not_write(self):
        self.qbt.limit = cap_bytes(10)
        self.assertTrue(self.poll(0))
        for age in (151, -11, 1):
            with self.subTest(age=age), self.assertLogs("fritz_qbt", level="WARNING"):
                self.assertFalse(self.poll(0, age=age))
        self.assertEqual(self.qbt.cap_commands, [])

    def test_connection_failure_restarts_release_delay(self):
        self.qbt.limit = cap_bytes(10)
        self.assertTrue(self.poll(0))
        self.clock.advance(179)
        self.fritz.read_sample.side_effect = TransportError("unavailable")
        with self.assertLogs("fritz_qbt", level="WARNING"):
            self.assertFalse(self.controller.poll_once())
        self.fritz.read_sample.side_effect = None
        self.clock.advance(1)
        self.assertTrue(self.poll(0))
        self.assertEqual(self.qbt.cap_commands, [])
        self.clock.advance(180)
        self.assertTrue(self.poll(0))
        self.assertEqual(self.qbt.cap_commands, [cap_bytes(2500)])

    def test_alternative_mode_aborts_without_changing_either_profile(self):
        self.qbt.mode = True
        with self.assertLogs("fritz_qbt", level="WARNING"):
            self.assertFalse(self.poll(80))
        self.assertEqual(self.qbt.cap_commands + self.qbt.commands, [])
        self.assertIsNone(self.controller.last_processed)

    def test_freshness_is_rechecked_at_final_write(self):
        self.fritz.read_sample.return_value = Sample(self.clock.wall - 148, 80)
        original = self.qbt.get_upload_limit

        def delayed():
            self.clock.advance(2)
            return original()

        self.qbt.get_upload_limit = delayed
        with self.assertLogs("fritz_qbt", level="WARNING"):
            self.assertFalse(self.controller.poll_once())
        self.assertEqual(self.qbt.cap_commands, [])

    def test_fresh_high_samples_do_not_repeat_numeric_commands(self):
        for _ in range(5):
            self.assertTrue(self.poll(80))
            self.clock.advance(60)
        self.assertEqual(self.qbt.cap_commands, [cap_bytes(10)])

    def test_external_lower_cap_during_prewrite_gets_a_release_hold(self):
        self.qbt.limit = cap_bytes(2500)
        original = self.qbt.ensure_upload_limit

        def external_change(*args, **kwargs):
            self.qbt.limit = cap_bytes(10)
            return original(*args, **kwargs)

        self.qbt.ensure_upload_limit = external_change
        self.assertTrue(self.poll(60))
        self.assertEqual(self.qbt.cap_commands, [])
        self.assertEqual(self.qbt.limit, cap_bytes(10))
