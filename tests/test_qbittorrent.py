import unittest
from unittest.mock import Mock

from fritz_qbt.errors import AuthenticationError, HttpStatus, ProtocolError, TransportError
from fritz_qbt.qbittorrent import QBittorrent


class QbtTests(unittest.TestCase):
    def client(self, replies, *, logged_in=True):
        http = Mock()
        http.base_url = "http://localhost:8080/qbt"
        http.request.side_effect = replies
        http.has_cookie.return_value = True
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
        client, http = self.client([b"Ok."], logged_in=False)
        http.has_cookie.return_value = False
        with self.assertRaises(AuthenticationError):
            client.get_mode()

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
