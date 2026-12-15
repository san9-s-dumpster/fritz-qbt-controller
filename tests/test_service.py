from dataclasses import replace
import threading
import unittest
from unittest.mock import Mock

from fritz_qbt.config import Endpoint, Settings
from fritz_qbt.docsis import parse_upstream_channels
from fritz_qbt.errors import LoginBlocked, TransportError
from fritz_qbt.fritzbox import Sample
from fritz_qbt.service import Controller
from tests.test_docsis import channels


class Clock:
    wall = 1791547200.0
    mono = 1000.0

    def advance(self, seconds):
        self.wall += seconds
        self.mono += seconds


class FakeQbt:
    def __init__(self):
        self.limit = 0
        self.mode = False
        self.cap_commands = []
        self.get_uploaded_bytes = Mock(return_value=20_000_000)
        self.reset_session = Mock()

    def get_mode(self):
        return self.mode

    def get_upload_limit(self):
        return self.limit

    def ensure_upload_limit(self, desired, *, before_write=None):
        if self.limit != desired and (before_write is None or before_write(self.limit)):
            self.cap_commands.append(desired)
            self.limit = desired
        return self.limit


class ServiceTests(unittest.TestCase):
    def setUp(self):
        endpoint = Endpoint("http://example.invalid", "test-user", "test-secret")
        self.clock = Clock()
        self.fritz = Mock()
        self.fritz.read_channels.return_value = parse_upstream_channels(channels(("16QAM",) * 4, rate=5000))
        self.qbt = FakeQbt()
        self.controller = Controller(Settings(endpoint, endpoint),
                                     self.fritz, self.qbt, dry_run=False,
                                     wall_clock=lambda: self.clock.wall, monotonic=lambda: self.clock.mono)

    def poll(self, total=40, own=None, age=0):
        self.fritz.read_sample.return_value = Sample(self.clock.wall - age, total, own)
        return self.controller.poll_once()

    def test_uses_each_new_minute_directly_in_both_directions(self):
        self.qbt.limit = 97 * 1024
        for total, expected in ((40, 2441 * 1024), (90, 1024), (30, 3417 * 1024)):
            self.assertTrue(self.poll(total))
            self.assertEqual(self.qbt.limit, expected)
            self.clock.advance(60)
        self.assertEqual(self.qbt.cap_commands, [2441 * 1024, 1024, 3417 * 1024])

    def test_uses_measured_qbittorrent_bytes_from_the_same_interval(self):
        for second in range(-65, 1, 5):
            self.controller.upload_history.add(self.clock.wall + second, self.clock.wall + second,
                                               self.clock.mono + second, (65 + second) * 300_000)
        # Delay the next stats read because the minute boundary is already observed.
        self.controller._next_stats_at = self.clock.mono + 5
        with self.assertLogs("fritz_qbt", level="INFO") as logs:
            self.assertTrue(self.poll(65, own=10))
        self.assertEqual(self.qbt.limit, 292 * 1024)
        self.assertEqual(len(logs.output), 1)
        self.assertIn("qBittorrent credit 292.97 KiB/s", logs.output[0])
        self.assertIn("Cap set from unlimited to 292.00 KiB/s", logs.output[0])

    def test_dry_run_reports_the_live_cap_and_sends_no_write(self):
        self.qbt.limit = 97 * 1024
        self.controller.dry_run = True
        with self.assertLogs("fritz_qbt", level="INFO") as logs:
            self.assertTrue(self.poll())
        self.assertIn("Would set cap from 97.00 KiB/s to 2.38 MiB/s (dry run)", logs.output[0])
        self.assertEqual(self.qbt.cap_commands, [])

    def test_unavailable_counters_use_zero_credit(self):
        self.qbt.get_uploaded_bytes.side_effect = TransportError("unavailable")
        with self.assertLogs("fritz_qbt", level="WARNING"):
            self.assertTrue(self.poll(60, own=20))
        self.assertEqual(self.qbt.cap_commands, [488 * 1024])

    def test_short_counter_outage_preserves_credit_through_session_renewal(self):
        origin = self.clock.wall

        def uploaded():
            second = self.clock.wall - origin
            if second in (25, 30):
                raise TransportError("timeout")
            return int(second * 300_000)

        self.qbt.get_uploaded_bytes.side_effect = uploaded
        with self.assertLogs("fritz_qbt", level="WARNING"):
            for _ in range(12):
                self.controller._sample_upload()
                self.clock.advance(5)
        self.assertTrue(self.poll(65, own=10))
        self.qbt.reset_session.assert_called_once_with()
        self.assertEqual(self.qbt.limit, 292 * 1024)

    def test_gap_over_15_seconds_requires_new_measurements(self):
        self.controller._sample_upload()
        self.clock.advance(5)
        self.qbt.get_uploaded_bytes.side_effect = TransportError("offline")
        with self.assertLogs("fritz_qbt", level="WARNING"):
            self.controller._sample_upload()
        self.qbt.get_uploaded_bytes.side_effect = None
        self.clock.advance(11)
        self.controller._sample_upload()
        self.assertEqual(len(self.controller.upload_history.readings), 1)
        self.assertEqual(self.controller.upload_history.readings[0].started_at, self.clock.wall)

    def test_short_retries_allow_for_latency_then_back_off_if_still_offline(self):
        origin = self.clock.wall
        reads = []
        stop = threading.Event()

        def uploaded():
            reads.append(self.clock.wall - origin)
            self.clock.advance(0.125)
            if len(reads) > 1:
                raise TransportError("offline")
            return 1000

        self.qbt.get_uploaded_bytes.side_effect = uploaded
        stop.wait = self.clock.advance
        with self.assertLogs("fritz_qbt", level="WARNING"):
            self.controller._wait_with_stats(stop, 80)
        self.assertEqual(len(reads), 5)
        self.assertLess(reads[3] - reads[0], 15)
        self.assertGreaterEqual(reads[4] - reads[3], 60)

    def test_isolated_failures_preserve_sessions_and_repeated_counter_failures_renew_qbt(self):
        self.fritz.read_sample.side_effect = [
            TransportError("timeout"), Sample(self.clock.wall, 40), TransportError("timeout")
        ]
        with self.assertLogs("fritz_qbt", level="WARNING"):
            self.assertFalse(self.controller.poll_once())
            self.assertTrue(self.controller.poll_once())
            self.assertFalse(self.controller.poll_once())
        self.fritz.reset_session.assert_not_called()
        self.qbt.reset_session.assert_not_called()
        self.qbt.get_uploaded_bytes.side_effect = TransportError("timeout")
        with self.assertLogs("fritz_qbt", level="WARNING"):
            for _ in range(2):
                self.clock.advance(60)
                self.controller._sample_upload()
        self.qbt.reset_session.assert_called_once_with()
        self.fritz.reset_session.assert_not_called()

    def test_duplicate_sample_cannot_change_the_cap(self):
        self.assertTrue(self.poll())
        self.clock.advance(60)
        self.qbt.limit = 97 * 1024
        self.assertTrue(self.poll(0, age=60))
        self.assertEqual(self.qbt.cap_commands, [2441 * 1024])
        self.assertEqual(self.qbt.limit, 97 * 1024)

    def test_alternative_mode_and_invalid_timestamps_preserve_the_cap(self):
        self.qbt.mode = True
        with self.assertLogs("fritz_qbt", level="WARNING"):
            self.assertFalse(self.poll())
        self.qbt.mode = False
        self.assertTrue(self.poll())
        for age in (151, -11, 60):
            with self.subTest(age=age), self.assertLogs("fritz_qbt", level="WARNING"):
                self.assertFalse(self.poll(0, age=age))
        self.assertEqual(self.qbt.cap_commands, [2441 * 1024])

    def test_final_write_checks_that_the_minute_is_still_fresh(self):
        original = self.qbt.ensure_upload_limit

        def delayed(*args, **kwargs):
            self.clock.advance(151)
            return original(*args, **kwargs)

        self.qbt.ensure_upload_limit = delayed
        with self.assertLogs("fritz_qbt", level="WARNING"):
            self.assertFalse(self.poll())
        self.assertEqual(self.qbt.cap_commands, [])

    def test_concurrent_manual_cap_change_defers_the_write(self):
        original = self.qbt.ensure_upload_limit

        def change(*args, **kwargs):
            self.qbt.limit = 97 * 1024
            return original(*args, **kwargs)

        self.qbt.ensure_upload_limit = change
        with self.assertLogs("fritz_qbt", level="INFO") as logs:
            self.assertTrue(self.poll())
        self.assertIn("update deferred", logs.output[0])
        self.assertEqual(self.qbt.cap_commands, [])

    def test_missing_or_incomplete_channel_data_preserves_the_cap(self):
        self.controller.settings = replace(self.controller.settings, expected_upstream_channels=4)
        self.fritz.read_channels.side_effect = TransportError("unavailable")
        with self.assertLogs("fritz_qbt", level="WARNING"):
            self.assertFalse(self.poll(90))
        self.fritz.read_channels.side_effect = None
        self.fritz.read_channels.return_value = parse_upstream_channels(channels(("64QAM",)))
        with self.assertLogs("fritz_qbt", level="WARNING") as logs:
            self.assertFalse(self.poll(90))
        self.assertIn("channel table is incomplete", logs.output[0])
        self.assertEqual(self.qbt.cap_commands, [])
        self.assertIsNone(self.controller.last_processed)

    def test_final_write_checks_that_channel_data_is_still_fresh(self):
        original = self.qbt.ensure_upload_limit

        def delayed(*args, **kwargs):
            self.clock.advance(91)
            return original(*args, **kwargs)

        self.qbt.ensure_upload_limit = delayed
        with self.assertLogs("fritz_qbt", level="WARNING") as logs:
            self.assertFalse(self.poll())
        self.assertIn("channel observation is stale", logs.output[0])
        self.assertEqual(self.qbt.cap_commands, [])

    def test_counter_reads_continue_between_phase_aligned_router_polls(self):
        origin = self.clock.wall
        starts = []
        counters = []
        stop = threading.Event()
        self.controller.dry_run = True

        def router():
            starts.append(self.clock.wall - origin)
            stamp = self.clock.wall - self.clock.wall % 60
            return Sample(stamp, 40, 20)

        def uploaded():
            counters.append(self.clock.wall - origin)
            return int((self.clock.wall - origin) * 1_000_000)

        def wait(seconds):
            self.clock.advance(seconds)
            if self.clock.wall - origin >= 130:
                stop.set()

        self.fritz.read_sample.side_effect = router
        self.qbt.get_uploaded_bytes.side_effect = uploaded
        stop.wait = wait
        self.controller.run(stop)
        self.assertEqual(starts, [0, 5, 65, 125])
        self.assertEqual(counters, list(range(0, 130, 5)))
        self.assertEqual(self.qbt.cap_commands, [])

    def test_counter_read_can_finish_while_router_request_is_blocked(self):
        sampled = threading.Event()
        stop = threading.Event()

        def router():
            self.assertTrue(sampled.wait(2))
            stop.set()
            return Sample(self.clock.wall, 40)

        def uploaded():
            sampled.set()
            return 1000

        self.controller.dry_run = True
        self.fritz.read_sample.side_effect = router
        self.qbt.get_uploaded_bytes.side_effect = uploaded
        self.controller.run(stop)
        self.qbt.get_uploaded_bytes.assert_called_once_with()

    def test_router_backoff_and_blocktime_keep_counter_credit_until_recovery(self):
        origin = self.clock.wall
        polls = []
        counters = []
        stop = threading.Event()

        def router():
            polls.append(self.clock.wall - origin)
            if len(polls) <= 4:
                raise TransportError("unavailable")
            if len(polls) == 5:
                raise LoginBlocked(600)
            return Sample(self.clock.wall, 65, 10)

        def uploaded():
            counters.append(self.clock.wall - origin)
            return int(counters[-1] * 300_000)

        def wait(seconds):
            self.clock.advance(seconds)
            if self.clock.wall - origin >= 1325:
                stop.set()

        self.fritz.read_sample.side_effect = router
        self.qbt.get_uploaded_bytes.side_effect = uploaded
        stop.wait = wait
        with self.assertLogs("fritz_qbt", level="WARNING"):
            self.controller.run(stop)
        self.assertEqual(polls, [0, 60, 180, 420, 720, 1320])
        self.assertEqual(counters, list(range(0, 1325, 5)))
        self.assertEqual(self.qbt.cap_commands, [292 * 1024])
