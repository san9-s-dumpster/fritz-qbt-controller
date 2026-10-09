import json
import unittest
from unittest.mock import Mock

from fritz_qbt.errors import AuthenticationError, HttpStatus, LoginBlocked, ProtocolError, TransportError
from fritz_qbt.fritzbox import FritzBox, SEGMENT_PATH, challenge_response, parse_segment


def segment(values=None, *, last=1791547200, interval=60000):
    values = [61, 62, 63] if values is None else values
    return {
        "lastSampleTime": last,
        "sampleInterval": interval,
        "data": [
            {"type": "own", "upstream": [1] * len(values), "downstream": [2] * len(values)},
            {"type": "total", "upstream": values, "downstream": [20] * len(values)},
        ],
    }


def session(sid="0000000000000000", challenge="2$10000$5A1711$2000$5A1722", block=0):
    return (f"<SessionInfo><SID>{sid}</SID><Challenge>{challenge}</Challenge>"
            f"<BlockTime>{block}</BlockTime></SessionInfo>").encode()


class SegmentTests(unittest.TestCase):
    def test_own_is_paired_with_selected_total_index(self):
        body = segment([60, None, None])
        body["data"][0]["upstream"] = [20, 30, 40]
        sample = parse_segment(body)
        self.assertEqual(sample.own_upstream_percent, 20)
        self.assertEqual(sample.sample_interval_seconds, 60)

    def test_null_own_does_not_borrow_an_older_reading(self):
        body = segment([60, 61])
        body["data"][0]["upstream"] = [20, None]
        self.assertIsNone(parse_segment(body).own_upstream_percent)

    def test_bad_optional_own_preserves_valid_total_emergency(self):
        for value in (None, True, "20", -1, 81, float("nan"), float("inf")):
            body = segment([80])
            body["data"][0]["upstream"] = [value]
            with self.subTest(value=value):
                sample = parse_segment(body)
                self.assertEqual(sample.upstream_percent, 80)
                self.assertIsNone(sample.own_upstream_percent)

    def test_ambiguous_missing_or_short_own_is_unavailable(self):
        for kind in ("missing", "duplicate", "short", "not-array"):
            body = segment()
            if kind == "missing":
                body["data"].pop(0)
            elif kind == "duplicate":
                body["data"].append(body["data"][0])
            else:
                body["data"][0]["upstream"] = [] if kind == "short" else {}
            with self.subTest(kind=kind):
                self.assertIsNone(parse_segment(body).own_upstream_percent)

    def test_zero_own_is_available(self):
        body = segment([0])
        body["data"][0]["upstream"] = [0]
        self.assertEqual(parse_segment(body).own_upstream_percent, 0)

    def test_reads_total_upstream_percent_without_scaling(self):
        sample = parse_segment(segment([5, 60, 45]))
        self.assertEqual(sample.upstream_percent, 45)
        self.assertEqual(sample.timestamp, 1791547200)

    def test_trailing_null_uses_matching_older_timestamp(self):
        sample = parse_segment(segment([90, None, None]))
        self.assertEqual(sample.upstream_percent, 90)
        self.assertEqual(sample.timestamp, 1791547080)

    def test_fractional_millisecond_interval(self):
        sample = parse_segment(segment([61, None], interval=1500))
        self.assertEqual(sample.timestamp, 1791547198.5)

    def test_zero_is_a_valid_reading(self):
        self.assertEqual(parse_segment(segment([None, 0])).upstream_percent, 0)

    def test_rejects_all_null(self):
        with self.assertRaises(ProtocolError):
            parse_segment(segment([None, None]))

    def test_rejects_malformed_or_out_of_range_latest_value(self):
        for value in (True, "60", -1, 101, float("nan"), float("inf"), {}, []):
            with self.subTest(value=value), self.assertRaises(ProtocolError):
                parse_segment(segment([50, value]))

    def test_rejects_ambiguous_total_series(self):
        body = segment()
        body["data"].append(body["data"][1])
        with self.assertRaises(ProtocolError):
            parse_segment(body)

    def test_rejects_absent_timing_fields(self):
        for key in ("lastSampleTime", "sampleInterval"):
            body = segment()
            del body[key]
            with self.subTest(key=key), self.assertRaises(ProtocolError):
                parse_segment(body)

    def test_rejects_invalid_timing(self):
        for key in ("lastSampleTime", "sampleInterval"):
            for value in (0, -1, True, None, "60000", float("nan")):
                body = segment()
                body[key] = value
                with self.subTest(key=key, value=value), self.assertRaises(ProtocolError):
                    parse_segment(body)

    def test_rejects_mismatched_series_lengths(self):
        body = segment()
        body["data"][1]["downstream"].pop()
        with self.assertRaises(ProtocolError):
            parse_segment(body)

    def test_requires_total_series_and_object_shape(self):
        for body in ([], None, {}, {"data": {}}, {**segment(), "data": []}):
            with self.subTest(body=body), self.assertRaises(ProtocolError):
                parse_segment(body)


class SegmentRetryTests(unittest.TestCase):
    def setUp(self):
        self.http = Mock()
        self.sleep = Mock()
        self.client = FritzBox(self.http, "user", "test-secret", sleep=self.sleep)
        self.client._sid = "0123456789abcdef"
        body = segment()
        body["data"][1]["downstream"].pop()
        self.mismatch = json.dumps(body).encode()

    def test_one_retry_reads_a_fresh_snapshot_without_relogin(self):
        self.http.request.side_effect = [self.mismatch, json.dumps(segment([40])).encode()]
        with self.assertLogs("fritz_qbt", level="WARNING") as logs:
            sample = self.client.read_sample()
        self.assertEqual(sample.upstream_percent, 40)
        self.assertEqual(sample.timestamp, 1791547200)
        self.sleep.assert_called_once_with(1)
        self.assertEqual(self.http.request.call_count, 2)
        self.assertEqual(self.http.request.call_args_list[0], self.http.request.call_args_list[1])
        self.assertIn("retrying once", logs.output[0])

    def test_persistent_mismatch_fails_after_one_retry(self):
        self.http.request.return_value = self.mismatch
        with self.assertLogs("fritz_qbt", level="WARNING"), self.assertRaisesRegex(ProtocolError, "series lengths"):
            self.client.read_sample()
        self.assertEqual(self.http.request.call_count, 2)
        self.sleep.assert_called_once_with(1)

    def test_other_invalid_data_and_transport_errors_are_not_retried(self):
        malformed = segment()
        malformed["data"][1]["downstream"] = None
        for response in (b"invalid-json", json.dumps(segment([101])).encode(),
                         json.dumps(malformed).encode(), TransportError("unavailable"), HttpStatus(500)):
            with self.subTest(response=response):
                self.http.request.reset_mock()
                self.http.request.side_effect = [response]
                with self.assertRaises((ProtocolError, TransportError)):
                    self.client.read_sample()
                self.assertEqual(self.http.request.call_count, 1)
        self.sleep.assert_not_called()

    def test_retry_failure_is_propagated_without_another_request(self):
        self.http.request.side_effect = [self.mismatch, TransportError("unavailable")]
        with self.assertLogs("fritz_qbt", level="WARNING"), self.assertRaises(TransportError):
            self.client.read_sample()
        self.assertEqual(self.http.request.call_count, 2)
        self.sleep.assert_called_once_with(1)

    def test_retry_does_not_rearm_authentication_renewal(self):
        self.http.request.side_effect = [HttpStatus(403), session(), session("abcdef0123456789"),
                                        self.mismatch, HttpStatus(403)]
        with self.assertLogs("fritz_qbt", level="WARNING"), self.assertRaises(AuthenticationError):
            self.client.read_sample()
        self.assertEqual(self.http.request.call_count, 5)
        self.sleep.assert_called_once_with(1)
        self.assertIsNone(self.client._sid)


class AuthTests(unittest.TestCase):
    def test_pbkdf2_against_official_avm_vector(self):
        self.assertEqual(
            challenge_response("2$10000$5A1711$2000$5A1722", "1example!"),
            "5A1722$1798a1672bca7c6463d6b245f82b53703b0f50813401b03e4045a5861e689adb",
        )

    def test_legacy_against_official_avm_vector(self):
        self.assertEqual(challenge_response("1234567z", "äbc"),
                         "1234567z-9e224a41eeefa284df7bb0f26c2913e2")

    def test_legacy_unicode_above_255_uses_dot(self):
        self.assertEqual(challenge_response("12345678", "a€☀"),
                         challenge_response("12345678", "a.."))

    def test_rejects_malformed_challenges(self):
        for value in ("", "2$1$a$2$b", "2$0$aa$1$bb", "2$10000001$aa$1$bb", "2$1$$1$bb"):
            with self.subTest(value=value), self.assertRaises(ProtocolError):
                challenge_response(value, "secret")

    def test_login_post_and_authorization_and_sid_reuse(self):
        http = Mock()
        http.request.side_effect = [session(), session("0123456789abcdef"),
                                    json.dumps(segment()).encode(), json.dumps(segment()).encode()]
        client = FritzBox(http, "user & name", "1example!")
        client.read_sample()
        client.read_sample()
        self.assertEqual(http.request.call_count, 4)
        post = http.request.call_args_list[1]
        self.assertEqual(post.kwargs["method"], "POST")
        self.assertEqual(post.kwargs["query"], {"version": 2})
        self.assertEqual(post.kwargs["form"]["username"], "user & name")
        self.assertNotIn("password", post.kwargs["form"])
        http.request.assert_called_with(SEGMENT_PATH, headers={"Authorization": "AVM-SID 0123456789abcdef"})

    def test_blocktime_defers_login_without_blocking_or_resubmitting(self):
        http = Mock()
        http.request.return_value = session(block=200)
        client = FritzBox(http, "user", "secret", monotonic=lambda: 100)
        for _ in range(2):
            with self.assertRaises(LoginBlocked) as raised:
                client.login()
            self.assertEqual(raised.exception.seconds, 200)
        self.assertEqual(http.request.call_count, 1)

    def test_invalid_or_zero_sid_fails(self):
        for sid in ("0000000000000000", "", "garbage"):
            http = Mock()
            http.request.side_effect = [session(), session(sid)]
            with self.subTest(sid=sid), self.assertRaises(AuthenticationError):
                FritzBox(http, "user", "secret").login()

    def test_expired_sid_renews_once(self):
        http = Mock()
        http.request.side_effect = [HttpStatus(403), session(), session("abcdef0123456789"),
                                    json.dumps(segment()).encode()]
        client = FritzBox(http, "user", "secret")
        client._sid = "0123456789abcdef"
        self.assertEqual(client.read_sample().upstream_percent, 63)
        self.assertEqual(http.request.call_count, 4)

    def test_repeated_access_denial_does_not_loop(self):
        http = Mock()
        http.request.side_effect = [HttpStatus(401), session(), session("abcdef0123456789"), HttpStatus(401)]
        client = FritzBox(http, "user", "secret")
        client._sid = "0123456789abcdef"
        with self.assertRaises(AuthenticationError):
            client.read_sample()
        self.assertIsNone(client._sid)
        self.assertEqual(http.request.call_count, 4)

    def test_invalid_xml_and_json_rejected(self):
        for raw in (b"<html/>", b"broken"):
            http = Mock()
            http.request.return_value = raw
            with self.subTest(raw=raw), self.assertRaises(ProtocolError):
                FritzBox(http, "user", "secret").login()
