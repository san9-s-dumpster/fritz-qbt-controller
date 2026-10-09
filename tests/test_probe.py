import unittest
from unittest.mock import Mock, patch

from fritz_qbt.errors import AuthenticationError
from fritz_qbt.fritzbox import Sample, SEGMENT_PATH
from fritz_qbt.probe import ProbeHttp, measure
from tests.test_service import Clock


class ProbeTests(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.http = Mock(last_sample_time=1791547200, sample_interval_seconds=60)
        self.fritz = Mock()

    def measure(self, **kwargs):
        return measure(self.fritz, self.http, wall_clock=lambda: self.clock.wall,
                       monotonic=lambda: self.clock.mono, sleep=self.clock.advance, **kwargs)

    def test_distinguishes_sample_labels_from_publication_bounds(self):
        self.fritz.read_sample.side_effect = [Sample(1791547140, 20), Sample(1791547140, 20),
                                             Sample(1791547200, 80)]
        callback = Mock()
        report = self.measure(duration=3, interval=1, on_update=callback)
        self.assertEqual(len(report["observations"]), 3)
        self.assertEqual(len(report["updates"]), 1)
        edge = report["updates"][0]
        self.assertEqual(edge["publication_earliest"], 1791547201)
        self.assertEqual(edge["publication_latest"], 1791547202)
        self.assertEqual(edge["age_at_detection_seconds"], 2)
        callback.assert_called_once_with(edge)
        self.assertEqual(report["finished_at"] - report["started_at"], 3)

    def test_timestamp_regression_is_not_counted_as_another_publication(self):
        self.fritz.read_sample.side_effect = [Sample(100, 20), Sample(90, 20), Sample(100, 20)]
        self.assertEqual(self.measure(duration=3)["updates"], [])

    def test_slow_requests_do_not_create_a_catchup_burst(self):
        starts = []

        def read():
            starts.append(self.clock.mono)
            self.clock.advance(2)
            return Sample(self.clock.wall, 50)

        self.fritz.read_sample.side_effect = read
        report = self.measure(duration=5, interval=1)
        self.assertEqual(starts, [1000, 1002, 1004])
        self.assertEqual(report["observations"][0]["request_seconds"], 2)

    def test_failure_aborts_without_saving_exception_secrets(self):
        self.fritz.read_sample.side_effect = AuthenticationError("password=secret")
        report = self.measure(duration=180)
        self.fritz.read_sample.assert_called_once()
        self.assertEqual(report["errors"], [{"at": self.clock.wall, "error_type": "AuthenticationError"}])
        self.assertNotIn("secret", repr(report))

    def test_router_interval_is_converted_from_milliseconds(self):
        http = ProbeHttp("http://example.invalid")
        with patch("fritz_qbt.probe.HttpClient.request", return_value=b'{"lastSampleTime": 100, "sampleInterval": 60000}'):
            http.request(SEGMENT_PATH)
        self.assertEqual(http.last_sample_time, 100)
        self.assertEqual(http.sample_interval_seconds, 60)
