from dataclasses import replace
import threading
import unittest
from unittest.mock import Mock

from fritz_qbt.config import Endpoint, Settings
from fritz_qbt.errors import LoginBlocked, TransportError
from fritz_qbt.fritzbox import Sample
from fritz_qbt.qbittorrent import QBittorrent
from fritz_qbt.service import Controller


class Clock:
    wall = 1791547200.0
    mono = 1000.0

    def advance(self, seconds):
        self.wall += seconds
        self.mono += seconds


class FakeQbt:
    def __init__(self, clock, mode=False):
        self.mode = mode
        self.clock = clock
        self.commands = []
        self.reads = 0
        self.error = None

    def get_mode(self):
        self.reads += 1
        if self.error:
            raise self.error
        return self.mode

    def ensure_mode(self, desired, *, dry_run=True, before_write=None):
        current = self.get_mode()
        if not dry_run and current != desired and (before_write is None or before_write(current)):
            self.commands.append(desired)
            self.mode = desired
        return self.mode


class ServiceTests(unittest.TestCase):
    def setUp(self):
        endpoint = Endpoint("http://example.invalid", "test-user", "test-password")
        self.settings = Settings(endpoint, endpoint)
        self.clock = Clock()
        self.fritz = Mock()
        self.qbt = FakeQbt(self.clock)
        self.controller = Controller(self.settings, self.fritz, self.qbt, dry_run=False,
                                     wall_clock=lambda: self.clock.wall, monotonic=lambda: self.clock.mono)

    def poll(self, value, age=0):
        self.fritz.read_sample.return_value = Sample(self.clock.wall - age, value)
        return self.controller.poll_once()

    def test_complete_hysteresis_and_hold_sequence(self):
        self.assertTrue(self.poll(60))
        self.clock.advance(60)
        self.assertTrue(self.poll(59))
        self.clock.advance(60)
        self.assertTrue(self.poll(45))
        self.assertEqual(self.qbt.commands, [True])
        self.clock.advance(60)
        self.assertTrue(self.poll(45))
        self.assertEqual(self.qbt.commands, [True, False])

    def test_repeated_fresh_high_samples_do_not_repeat_commands(self):
        for _ in range(5):
            self.assertTrue(self.poll(70))
            self.clock.advance(60)
        self.assertEqual(self.qbt.commands, [True])

    def test_duplicate_sample_never_decides_again(self):
        self.assertTrue(self.poll(59))
        self.clock.advance(60)
        # Even changed values at an identical timestamp are not a new sample.
        self.assertTrue(self.poll(90, age=60))
        self.assertEqual(self.qbt.commands, [])

    def test_duplicate_low_sample_does_not_release_after_hold(self):
        self.qbt.mode = True
        self.assertTrue(self.poll(40))
        self.clock.advance(180)
        # Raise age allowance for this test; timestamp is still a duplicate.
        self.controller.settings = replace(self.settings, max_sample_age_seconds=300)
        self.assertTrue(self.poll(40, age=180))
        self.assertEqual(self.qbt.commands, [])
        self.clock.advance(1)
        self.assertTrue(self.poll(40))
        self.assertEqual(self.qbt.commands, [False])

    def test_stale_sample_preserves_both_modes_without_qbt_request(self):
        for mode in (False, True):
            self.qbt.mode = mode
            with self.subTest(mode=mode), self.assertLogs("fritz_qbt", level="WARNING"):
                self.assertFalse(self.poll(90 if not mode else 0, age=151))
            self.assertEqual(self.qbt.mode, mode)
        self.assertEqual(self.qbt.reads, 0)

    def test_freshness_boundary_is_inclusive(self):
        self.assertTrue(self.poll(60, age=150))
        self.assertEqual(self.qbt.commands, [True])

    def test_future_sample_preserves_mode(self):
        with self.assertLogs("fritz_qbt", level="WARNING"):
            self.assertFalse(self.poll(90, age=-11))
        self.assertEqual(self.qbt.commands, [])

    def test_timestamp_regression_preserves_mode(self):
        self.assertTrue(self.poll(50))
        with self.assertLogs("fritz_qbt", level="WARNING"):
            self.assertFalse(self.poll(80, age=1))
        self.assertEqual(self.qbt.commands, [])

    def test_router_connection_error_preserves_mode(self):
        self.qbt.mode = True
        self.fritz.read_sample.side_effect = TransportError("router unavailable")
        with self.assertLogs("fritz_qbt", level="WARNING"):
            self.assertFalse(self.controller.poll_once())
        self.assertTrue(self.qbt.mode)
        self.assertEqual(self.qbt.reads, 0)

    def test_qbt_connection_error_does_not_mark_sample_processed(self):
        self.qbt.error = TransportError("qbt unavailable")
        with self.assertLogs("fritz_qbt", level="WARNING"):
            self.assertFalse(self.poll(80))
        self.assertIsNone(self.controller.last_processed)
        self.qbt.error = None
        self.assertTrue(self.poll(80))
        self.assertEqual(self.qbt.commands, [True])
        self.assertEqual(self.controller.failures, 0)

    def test_default_dry_run_simulates_hold_without_writes(self):
        self.controller.dry_run = True
        self.assertTrue(self.poll(80))
        self.clock.advance(60)
        self.assertTrue(self.poll(40))
        self.assertTrue(self.controller._simulated_mode)
        self.clock.advance(120)
        self.assertTrue(self.poll(40))
        self.assertFalse(self.controller._simulated_mode)
        self.assertEqual(self.qbt.commands, [])

    def test_data_can_expire_during_qbt_state_request(self):
        self.fritz.read_sample.return_value = Sample(self.clock.wall - 149, 80)
        original = self.qbt.get_mode

        def delayed():
            self.clock.advance(2)
            return original()

        self.qbt.get_mode = delayed
        with self.assertLogs("fritz_qbt", level="WARNING"):
            self.assertFalse(self.controller.poll_once())
        self.assertEqual(self.qbt.commands, [])

    def test_data_can_expire_during_final_prewrite_read(self):
        self.fritz.read_sample.return_value = Sample(self.clock.wall - 148, 80)
        original = self.qbt.get_mode

        def delayed():
            self.clock.advance(2)
            return original()

        self.qbt.get_mode = delayed
        with self.assertLogs("fritz_qbt", level="WARNING"):
            self.assertFalse(self.controller.poll_once())
        self.assertEqual(self.qbt.commands, [])

    def test_newly_observed_external_alternative_mode_gets_hold(self):
        self.assertTrue(self.poll(40))
        self.assertEqual(self.qbt.commands, [])
        self.clock.advance(60)
        self.qbt.mode = True
        self.assertTrue(self.poll(40))
        self.assertEqual(self.qbt.commands, [])
        self.clock.advance(180)
        self.assertTrue(self.poll(40))
        self.assertEqual(self.qbt.commands, [False])

    def test_ambiguous_applied_toggle_is_reconciled_next_poll(self):
        http = Mock()
        http.base_url = "http://localhost:8080"
        http.request.side_effect = [b"0", b"0", TransportError("lost response"), b"1"]
        real_qbt = QBittorrent(http, "user", "secret")
        real_qbt._authenticated = True
        real_qbt._explicit_set = False
        self.controller.qbittorrent = real_qbt
        with self.assertLogs("fritz_qbt", level="WARNING"):
            self.assertFalse(self.poll(80))
        self.assertTrue(self.poll(80))
        self.assertEqual(http.request.call_count, 4)

    def test_loop_waits_on_fixed_cadence_and_bounded_backoff(self):
        waits = []
        stop = threading.Event()
        outcomes = iter([True, False, False, False, False, True])

        def poll():
            self.clock.advance(5)
            ok = next(outcomes)
            self.controller.failures = 0 if ok else self.controller.failures + 1
            return ok

        def wait(seconds):
            waits.append(seconds)
            self.clock.advance(seconds)
            if len(waits) == 6:
                stop.set()

        self.controller.poll_once = poll
        stop.wait = wait
        self.controller.run(stop)
        self.assertEqual(waits, [55, 60, 120, 240, 300, 55])

    def test_blocktime_is_not_shortened_by_backoff_cap(self):
        self.fritz.read_sample.side_effect = LoginBlocked(600)
        stop = Mock()
        stop.is_set.side_effect = [False, True]
        with self.assertLogs("fritz_qbt", level="WARNING"):
            self.controller.run(stop)
        stop.wait.assert_called_once_with(600)

    def test_phase_polling_aligns_after_startup_and_keeps_error_backoff(self):
        self.controller.settings = replace(self.settings, poll_phase_seconds=5)
        waits = []
        starts = []
        stop = threading.Event()
        outcomes = iter([True, True, False, True])

        def poll():
            starts.append(self.clock.wall % 60)
            self.clock.advance(1)
            ok = next(outcomes)
            self.controller.failures = 0 if ok else self.controller.failures + 1
            return ok

        def wait(seconds):
            waits.append(seconds)
            self.clock.advance(seconds)
            if len(waits) == 4:
                stop.set()

        self.controller.poll_once = poll
        stop.wait = wait
        self.controller.run(stop)
        self.assertEqual(starts, [0, 5, 5, 6])
        self.assertEqual(waits, [4, 59, 60, 58])
