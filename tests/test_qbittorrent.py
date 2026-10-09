import json
import unittest
from http.cookiejar import Cookie, CookieJar
from unittest.mock import Mock

from fritz_qbt.errors import AuthenticationError, HttpStatus, ProtocolError, TransportError
from fritz_qbt.qbittorrent import QBittorrent


class QbtTests(unittest.TestCase):
    def test_transfer_stats_reads_actual_bytes_not_configured_cap(self):
        client, http = self.client([b'{"up_info_data":123456,"up_info_speed":1000,"up_rate_limit":0}'])
        stats = client.get_transfer_stats()
        self.assertEqual((stats.uploaded_bytes, stats.upload_bytes_per_second), (123456, 1000))
        self.assertEqual(http.request.call_args.args, ("/api/v2/transfer/info",))
        self.assertEqual(http.request.call_args.kwargs["method"], "GET")

    def test_transfer_stats_rejects_missing_or_invalid_counters(self):
        for field in ("up_info_data", "up_info_speed"):
            for value in (None, True, -1, "100", 1.5):
                body = {"up_info_data": 100, "up_info_speed": 0, field: value}
                client, _ = self.client([json.dumps(body).encode()])
                with self.subTest(field=field, value=value), self.assertRaises(ProtocolError):
                    client.get_transfer_stats()
        for body in (b"[]", b"{}", b"invalid"):
            client, _ = self.client([body])
            with self.subTest(body=body), self.assertRaises(ProtocolError):
                client.get_transfer_stats()

    def client(self, replies, *, logged_in=True, cookie_name="SID", cookie_expires=None):
        http = Mock()
        http.base_url = "http://localhost:8080/qbt"
        http.cookies = CookieJar()
        http.cookies.clear = Mock(wraps=http.cookies.clear)
        responses = iter(replies)

        def request(path, **kwargs):
            result = next(responses)
            if isinstance(result, Exception):
                raise result
            if path == "/api/v2/auth/login" and result.strip() in {b"Ok.", b""} and cookie_name:
                http.cookies.set_cookie(Cookie(
                    version=0, name=cookie_name, value="test-session", port=None, port_specified=False,
                    domain="localhost", domain_specified=False, domain_initial_dot=False,
                    path="/qbt", path_specified=True, secure=False, expires=cookie_expires,
                    discard=cookie_expires is None, comment=None, comment_url=None, rest={},
                ))
            return result

        http.request.side_effect = request
        client = QBittorrent(http, "admin & user", "super-secret")
        client._authenticated = logged_in
        return client, http

    def test_login_uses_form_cookie_and_referer(self):
        client, http = self.client([b"Ok.", b"1"], logged_in=False)
        self.assertTrue(client.get_mode())
        post = http.request.call_args_list[0]
        self.assertEqual(post.args, ("/api/v2/auth/login",))
        self.assertEqual(post.kwargs["form"]["username"], "admin & user")
        self.assertEqual(post.kwargs["headers"]["Referer"], "http://localhost:8080/qbt/")
        http.cookies.clear.assert_called_once()

    def test_wrong_password_rejected_even_on_http_200(self):
        client, _ = self.client([b"Fails."], logged_in=False)
        with self.assertRaises(AuthenticationError):
            client.get_mode()

    def test_success_without_sid_cookie_rejected(self):
        client, http = self.client([b"Ok."], logged_in=False, cookie_name=None)
        with self.assertRaises(AuthenticationError):
            client.get_mode()

    def test_qbt_52_empty_login_body_with_port_cookie_is_accepted(self):
        client, http = self.client([b"", b"1"], logged_in=False, cookie_name="QBT_SID_8080")
        self.assertTrue(client.get_mode())
        self.assertTrue(client._authenticated)
        self.assertEqual(http.request.call_count, 2)

    def test_cookie_can_use_internal_port_behind_reverse_proxy(self):
        client, _ = self.client([b"", b"0"], logged_in=False, cookie_name="QBT_SID_9090")
        self.assertFalse(client.get_mode())
        self.assertTrue(client._authenticated)

    def test_empty_login_body_without_cookie_is_rejected(self):
        client, http = self.client([b""], logged_in=False, cookie_name=None)
        with self.assertRaises(AuthenticationError):
            client.get_mode()
        self.assertFalse(client._authenticated)
        self.assertEqual(http.request.call_count, 1)

    def test_unrelated_or_malformed_cookie_is_not_a_session(self):
        for name in ("other", "QBT_SID_", "QBT_SID_bad", "QBT_SID_8080_extra"):
            client, _ = self.client([b""], logged_in=False, cookie_name=name)
            with self.subTest(name=name), self.assertRaises(AuthenticationError):
                client.get_mode()

    def test_expired_session_cookies_are_rejected(self):
        for name in ("SID", "QBT_SID_8080"):
            client, _ = self.client([b"Ok."], logged_in=False, cookie_name=name, cookie_expires=1)
            with self.subTest(name=name), self.assertRaises(AuthenticationError):
                client.get_mode()

    def test_qbt_52_expired_read_session_renews_once(self):
        client, http = self.client([HttpStatus(403), b"", b"1"], cookie_name="QBT_SID_8080")
        self.assertTrue(client.get_mode())
        self.assertEqual(http.request.call_count, 3)

    def test_already_correct_does_not_send_command(self):
        client, http = self.client([b"1"])
        self.assertTrue(client.ensure_mode(True, dry_run=False))
        self.assertEqual(http.request.call_count, 1)

    def test_dry_run_never_sends_command(self):
        client, http = self.client([b"0"])
        self.assertFalse(client.ensure_mode(True))
        self.assertEqual(http.request.call_count, 1)

    def test_explicit_set_then_verify(self):
        client, http = self.client([b"0", b"", b"1"])
        self.assertTrue(client.ensure_mode(True, dry_run=False))
        post = http.request.call_args_list[1]
        self.assertEqual(post.args, ("/api/v2/transfer/setSpeedLimitsMode",))
        self.assertEqual(post.kwargs["form"], {"mode": 1})
        self.assertEqual(post.kwargs["method"], "POST")

    def test_legacy_endpoint_fallback_reads_before_toggle(self):
        client, http = self.client([b"0", HttpStatus(404), b"0", b"", b"1"])
        self.assertTrue(client.ensure_mode(True, dry_run=False))
        paths = [c.args[0] for c in http.request.call_args_list]
        self.assertEqual(paths, ["/api/v2/transfer/speedLimitsMode", "/api/v2/transfer/setSpeedLimitsMode",
                                 "/api/v2/transfer/speedLimitsMode", "/api/v2/transfer/toggleSpeedLimitsMode",
                                 "/api/v2/transfer/speedLimitsMode"])

    def test_fallback_rechecks_external_change(self):
        client, http = self.client([b"0", HttpStatus(404), b"1", b"1"])
        self.assertTrue(client.ensure_mode(True, dry_run=False))
        self.assertNotIn("/api/v2/transfer/toggleSpeedLimitsMode", [c.args[0] for c in http.request.call_args_list])

    def test_cached_legacy_support_uses_only_one_guarded_toggle(self):
        client, http = self.client([b"1", b"", b"0"])
        client._explicit_set = False
        self.assertFalse(client.ensure_mode(False, dry_run=False))
        self.assertEqual(http.request.call_count, 3)

    def test_ambiguous_timeout_does_not_retry_toggle(self):
        client, http = self.client([b"0", TransportError("timeout"), b"1"])
        client._explicit_set = False
        with self.assertRaises(TransportError):
            client.ensure_mode(True, dry_run=False)
        self.assertEqual(http.request.call_count, 2)
        # Next poll observes the applied change and issues no second toggle.
        self.assertTrue(client.ensure_mode(True, dry_run=False))
        self.assertEqual(http.request.call_count, 3)

    def test_unverified_change_fails_without_repeating(self):
        client, http = self.client([b"0", b"", b"0"])
        with self.assertRaises(ProtocolError):
            client.ensure_mode(True, dry_run=False)
        self.assertEqual(http.request.call_count, 3)

    def test_expired_read_session_renews_once(self):
        client, http = self.client([HttpStatus(403), b"Ok.", b"1"])
        self.assertTrue(client.get_mode())
        self.assertEqual(http.request.call_count, 3)

    def test_repeated_access_denial_does_not_loop(self):
        client, http = self.client([HttpStatus(403), b"Ok.", HttpStatus(403)])
        with self.assertRaises(AuthenticationError):
            client.get_mode()
        self.assertEqual(http.request.call_count, 3)
        self.assertFalse(client._authenticated)

    def test_expired_mutation_is_not_retried(self):
        client, http = self.client([b"0", HttpStatus(403)])
        with self.assertRaises(HttpStatus):
            client.ensure_mode(True, dry_run=False)
        self.assertEqual(http.request.call_count, 2)
        self.assertFalse(client._authenticated)

    def test_server_error_does_not_fallback_to_toggle(self):
        client, http = self.client([b"0", HttpStatus(500)])
        with self.assertRaises(HttpStatus):
            client.ensure_mode(True, dry_run=False)
        self.assertTrue(client._explicit_set)
        self.assertEqual(http.request.call_count, 2)

    def test_rejects_invalid_mode(self):
        for value in (b"", b"true", b"2", b"<html>login</html>"):
            client, _ = self.client([value])
            with self.subTest(value=value), self.assertRaises(ProtocolError):
                client.get_mode()

    def test_prewrite_freshness_guard_can_veto(self):
        client, http = self.client([b"0"])
        self.assertFalse(client.ensure_mode(True, dry_run=False, before_write=lambda _: False))
        self.assertEqual(http.request.call_count, 1)

    def test_fallback_rechecks_guard_before_toggle(self):
        client, http = self.client([b"0", HttpStatus(404), b"0"])
        guard = Mock(side_effect=[True, False])
        self.assertFalse(client.ensure_mode(True, dry_run=False, before_write=guard))
        self.assertEqual(http.request.call_count, 3)
        self.assertEqual(guard.call_count, 2)

    def test_upload_cap_is_set_in_bytes_and_verified(self):
        client, http = self.client([b"0", b"0", b"", b"9216", b"0"])
        self.assertEqual(client.ensure_upload_limit(9216, dry_run=False), 9216)
        post = http.request.call_args_list[2]
        self.assertEqual(post.args, ("/api/v2/transfer/setUploadLimit",))
        self.assertEqual(post.kwargs["form"], {"limit": 9216})
        self.assertEqual(post.kwargs["method"], "POST")

    def test_upload_cap_dry_run_and_matching_value_never_write(self):
        for reply, dry_run in ((b"0", True), (b"9216", False)):
            client, http = self.client([reply])
            with self.subTest(reply=reply):
                self.assertEqual(client.ensure_upload_limit(9216, dry_run=dry_run), int(reply))
                self.assertEqual(http.request.call_count, 1)

    def test_upload_cap_refuses_alternative_profile(self):
        client, http = self.client([b"0", b"1"])
        with self.assertRaises(ProtocolError):
            client.ensure_upload_limit(9216, dry_run=False)
        self.assertEqual(http.request.call_count, 2)

    def test_upload_cap_guard_can_veto(self):
        client, http = self.client([b"0", b"0"])
        self.assertEqual(client.ensure_upload_limit(9216, dry_run=False, before_write=lambda _: False), 0)
        self.assertEqual(http.request.call_count, 2)

    def test_ambiguous_upload_cap_write_is_not_retried(self):
        client, http = self.client([b"0", b"0", TransportError("lost response"), b"9216"])
        with self.assertRaises(TransportError):
            client.ensure_upload_limit(9216, dry_run=False)
        self.assertEqual(client.ensure_upload_limit(9216, dry_run=False), 9216)
        self.assertEqual(http.request.call_count, 4)

    def test_unverified_upload_cap_or_profile_change_fails(self):
        for confirmed, mode in ((b"1000", b"0"), (b"9216", b"1")):
            client, _ = self.client([b"0", b"0", b"", confirmed, mode])
            with self.subTest(confirmed=confirmed, mode=mode), self.assertRaises(ProtocolError):
                client.ensure_upload_limit(9216, dry_run=False)

    def test_unlimited_or_unrepresentable_caps_cannot_be_sent(self):
        for limit in (0, -1, 1, 10000, True, 9216.0, 2**31):
            client, http = self.client([])
            with self.subTest(limit=limit), self.assertRaises(ProtocolError):
                client.ensure_upload_limit(limit, dry_run=False)
            http.request.assert_not_called()

    def test_invalid_upload_reads_fail_and_old_unlimited_normalizes_to_zero(self):
        for reply in (b"bad", b"true", b"-2", b"2147483648", b"", b"9.5"):
            client, _ = self.client([reply])
            with self.subTest(reply=reply), self.assertRaises(ProtocolError):
                client.get_upload_limit()
        client, _ = self.client([b"-1"])
        self.assertEqual(client.get_upload_limit(), 0)
