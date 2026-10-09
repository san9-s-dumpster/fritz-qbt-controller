from copy import deepcopy
import json
import unittest
from unittest.mock import Mock

from fritz_qbt.docsis import ModulationGuard, parse_upstream_channels
from fritz_qbt.errors import AuthenticationError, HttpStatus, ProtocolError
from fritz_qbt.fritzbox import FritzBox
from tests.test_fritzbox import session


def channels(modulations=("64QAM",) * 4, rate=None, ofdma=0):
    rows = [{"channelID": str(index + 1), "type": mod} for index, mod in enumerate(modulations)]
    if rate is not None:
        for row in rows:
            row["symbolRate"] = rate
    return {"data": {"channelUs": {"docsis30": rows, "docsis31": [{}] * ofdma}}}


class ChannelParsingTests(unittest.TestCase):
    def test_per_channel_rates_sum_without_counting_ofdma(self):
        result = parse_upstream_channels(channels(("32QAM", "32QAM", "16QAM", "64QAM"), ofdma=1))
        self.assertEqual([row.gross_mbps for row in result.channels], [25.6, 25.6, 20.48, 30.72])
        self.assertAlmostEqual(result.gross_mbps, 102.4)
        self.assertEqual(result.ofdma_count, 1)
        self.assertTrue(all(row.symbol_rate_assumed for row in result.channels))

    def test_reported_rate_is_used_instead_of_default(self):
        result = parse_upstream_channels(channels(("64QAM",), rate="2560"))
        self.assertEqual(result.gross_mbps, 15.36)
        self.assertFalse(result.channels[0].symbol_rate_assumed)
        self.assertEqual(parse_upstream_channels(channels(("64QAM",)), 2560).gross_mbps, 15.36)

    def test_qam_variants_and_qpsk_are_understood(self):
        for modulation, order in (("8-QAM", 8), ("qam_4", 4), ("QPSK", 4), ("BPSK", 2),
                                  ("16 qam", 16), ("QAM32", 32)):
            with self.subTest(modulation=modulation):
                row = parse_upstream_channels(channels((modulation,))).channels[0]
                self.assertEqual(row.qam_order, order)

    def test_explicit_modulation_takes_precedence_over_type(self):
        body = channels(("ATDMA",))
        body["data"]["channelUs"]["docsis30"][0]["modulation"] = "16QAM"
        self.assertEqual(parse_upstream_channels(body).channels[0].qam_order, 16)

    def test_unknown_modulation_is_not_silently_dropped_from_sum(self):
        for value in ("OFDM", "3QAM", "256QAM", "secret-server-text", None, True, "9" * 5000 + "QAM"):
            with self.subTest(value=str(value)[:20]):
                result = parse_upstream_channels(channels(("64QAM", value)))
                self.assertIsNone(result.gross_mbps)
                self.assertIsNone(result.channels[-1].qam_order)
                self.assertEqual(result.channels[-1].modulation, "unknown")

    def test_invalid_reported_symbol_rate_does_not_use_assumed_default(self):
        for value in ("nan", "inf", True, 0, -1, 5.12, 5120000, "nonsense"):
            with self.subTest(value=value):
                result = parse_upstream_channels(channels(rate=value))
                self.assertIsNone(result.gross_mbps)
                self.assertFalse(result.channels[0].symbol_rate_assumed)

    def test_missing_empty_malformed_and_duplicate_tables_fail_safely(self):
        original = channels()
        cases = [None, [], {}, {"data": {}}, channels(())]
        for key, value in (("docsis30", {}), ("docsis31", {}), ("docsis30", [None])):
            body = deepcopy(original)
            body["data"]["channelUs"][key] = value
            cases.append(body)
        duplicate = deepcopy(original)
        duplicate["data"]["channelUs"]["docsis30"][1]["channelID"] = "1"
        cases.append(duplicate)
        for body in cases:
            with self.subTest(body=body), self.assertRaises(ProtocolError):
                parse_upstream_channels(body)

    def test_bad_ids_fail_without_echoing_router_text(self):
        for value in (None, True, -1, "secret", "1.0"):
            body = channels()
            body["data"]["channelUs"]["docsis30"][0]["channelID"] = value
            with self.subTest(value=value), self.assertRaises(ProtocolError) as exc:
                parse_upstream_channels(body)
            self.assertNotIn("secret", str(exc.exception))


class ChannelAuthenticationTests(unittest.TestCase):
    def test_sid_is_reused_and_query_is_read_only_with_sid_in_body(self):
        http = Mock()
        http.request.return_value = json.dumps(channels()).encode()
        client = FritzBox(http, "user", "test-secret")
        client._sid = "0123456789abcdef"
        self.assertEqual(client.read_channels().gross_mbps, 122.88)
        client.read_channels()
        self.assertEqual(http.request.call_count, 2)
        call = http.request.call_args
        self.assertEqual(call.args, ("/data.lua",))
        self.assertEqual(call.kwargs["method"], "POST")
        self.assertEqual(call.kwargs["form"]["page"], "docInfo")
        self.assertEqual(call.kwargs["form"]["sid"], "0123456789abcdef")
        self.assertNotIn("query", call.kwargs)

    def test_http_denial_or_login_page_renews_only_once(self):
        for denied in (HttpStatus(403), b'{"pid":"login"}', b'{"sid":"0000000000000000"}',
                       b'<html><form id="loginForm"></form></html>'):
            http = Mock()
            http.request.side_effect = [denied, session(), session("abcdef0123456789"),
                                        json.dumps(channels()).encode()]
            client = FritzBox(http, "user", "1example!")
            client._sid = "0123456789abcdef"
            with self.subTest(denied=denied):
                self.assertEqual(len(client.read_channels().channels), 4)
                self.assertEqual(http.request.call_count, 4)

    def test_repeated_denial_and_bad_json_do_not_loop(self):
        http = Mock()
        http.request.side_effect = [HttpStatus(401), session(), session("abcdef0123456789"), HttpStatus(401)]
        client = FritzBox(http, "user", "1example!")
        client._sid = "0123456789abcdef"
        with self.assertRaises(AuthenticationError):
            client.read_channels()
        self.assertIsNone(client._sid)
        self.assertEqual(http.request.call_count, 4)
        http.request.side_effect = None
        http.request.return_value = b"not-json"
        client._sid = "0123456789abcdef"
        with self.assertRaises(ProtocolError):
            client.read_channels()


class ModulationGuardTests(unittest.TestCase):
    def test_one_low_channel_triggers_even_if_other_channels_are_healthy(self):
        for modulation in ("8QAM", "4QAM", "QPSK", "BPSK"):
            snapshot = parse_upstream_channels(channels(("64QAM", "32QAM", "16QAM", modulation)))
            with self.subTest(modulation=modulation):
                decision = ModulationGuard().observe(snapshot)
                self.assertEqual(decision.emergency, modulation != "8QAM")
                self.assertIn("upstream modulation", decision.reason)

    def test_critical_or_unknown_channels_override_an_8qam_ceiling(self):
        for modulations in (("8QAM", "4QAM", "64QAM", "64QAM"),
                            ("8QAM", "unknown", "64QAM", "64QAM"),
                            ("8QAM", "64QAM", "64QAM")):
            with self.subTest(modulations=modulations):
                self.assertTrue(ModulationGuard(4).observe(parse_upstream_channels(channels(modulations))).emergency)

    def test_all_channels_at_16_or_better_are_required_for_recovery(self):
        guard = ModulationGuard(4)
        self.assertIsNone(guard.observe(parse_upstream_channels(channels(("16QAM", "32QAM", "64QAM", "16QAM")))))
        self.assertIn("unknown", guard.observe(parse_upstream_channels(channels(("unknown",) * 4))).reason)
        self.assertIn("incomplete", guard.observe(parse_upstream_channels(channels(("64QAM",) * 3))).reason)
        self.assertIn("unavailable", guard.observe(None).reason)

    def test_a_disappearing_channel_is_not_treated_as_recovery(self):
        guard = ModulationGuard()
        self.assertIsNotNone(guard.observe(parse_upstream_channels(channels(("4QAM",) + ("64QAM",) * 3))))
        self.assertIn("incomplete", guard.observe(parse_upstream_channels(channels(("64QAM",) * 3))).reason)
        self.assertIsNone(guard.observe(parse_upstream_channels(channels(("16QAM",) * 4))))

    def test_modulation_guard_does_not_require_symbol_rates(self):
        snapshot = parse_upstream_channels(channels(rate="invalid"))
        self.assertIsNone(snapshot.gross_mbps)
        self.assertIsNone(ModulationGuard().observe(snapshot))
