"""Real HTTP on ephemeral loopback servers; never contacts the user's services."""

from contextlib import contextmanager
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import signal
import subprocess
import tempfile
import threading
import time
import unittest
from unittest.mock import MagicMock, Mock, patch
from urllib.error import URLError
from urllib.parse import parse_qs, urlsplit

from fritz_qbt.__main__ import main
from fritz_qbt.config import Endpoint, Settings
from fritz_qbt.eddie import main as eddie_main
from fritz_qbt.errors import HttpStatus, ProtocolError, TransportError
from fritz_qbt.fritzbox import FritzBox
from fritz_qbt.http import HttpClient, parse_json
from fritz_qbt.locking import instance_lock
from fritz_qbt.qbittorrent import QBittorrent
from fritz_qbt.service import Controller
from tests.test_fritzbox import segment, session
from tests.test_docsis import channels
from tests.test_service import Clock


@contextmanager
def fake_server():
    state = Mock()
    state.mode = False
    state.cookie_name = "SID"
    state.login_body = b"Ok."
    state.login_status = 200
    state.upload_limit = 0
    state.upload_changes = []
    state.uploaded_bytes = 123456
    state.upload_reply_status = 200
    state.sample = segment([80])
    state.docsis = channels(("32QAM", "32QAM", "16QAM", "64QAM"), ofdma=1)
    state.docsis_status = 200
    state.events = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def respond(self, code, body=b"", headers=None):
            self.send_response(code)
            self.send_header("Content-Length", str(len(body)))
            for key, value in (headers or {}).items():
                self.send_header(key, value)
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            self.handle_request("GET")

        def do_POST(self):
            self.handle_request("POST")

        def handle_request(self, method):
            parts = urlsplit(self.path)
            path = parts.path
            raw = self.rfile.read(int(self.headers.get("Content-Length", "0")))
            form = parse_qs(raw.decode())
            state.events.append((method, path))
            if path == "/redirect":
                self.respond(302, headers={"Location": "/should-never-be-called"})
                return
            if path == "/router/login_sid.lua":
                if parse_qs(parts.query).get("version") != ["2"]:
                    self.respond(400)
                elif method == "GET":
                    self.respond(200, session())
                elif form == {"username": ["router & user"], "response": [
                    "5A1722$1798a1672bca7c6463d6b245f82b53703b0f50813401b03e4045a5861e689adb"]}:
                    self.respond(200, session("0123456789abcdef"))
                else:
                    self.respond(200, session())
                return
            if path == "/router/api/v0/monitor/segment/0":
                if self.headers.get("Authorization") != "AVM-SID 0123456789abcdef":
                    self.respond(403)
                else:
                    self.respond(200, json.dumps(state.sample).encode())
                return
            if path == "/router/data.lua" and method == "POST":
                if form.get("sid") != ["0123456789abcdef"] or form.get("page") != ["docInfo"]:
                    self.respond(403)
                else:
                    self.respond(state.docsis_status, json.dumps(state.docsis).encode())
                return
            if path == "/qbt/api/v2/auth/login":
                if form == {"username": ["admin & user"], "password": ["test secret & +"]}:
                    self.respond(state.login_status, state.login_body, {
                        "Set-Cookie": state.cookie_name + "=fake-session; Path=/qbt; HttpOnly",
                    })
                else:
                    self.respond(200, b"Fails.")
                return
            if path.startswith("/qbt/api/"):
                if state.cookie_name + "=fake-session" not in self.headers.get("Cookie", ""):
                    self.respond(403)
                    return
                if self.headers.get("Referer") != state.base_url + "/qbt/":
                    self.respond(403)
                    return
                if path.endswith("/speedLimitsMode") and method == "GET":
                    self.respond(200, b"1" if state.mode else b"0")
                    return
                if path.endswith("/uploadLimit") and method == "GET":
                    self.respond(200, str(state.upload_limit).encode())
                    return
                if path.endswith("/info") and method == "GET":
                    self.respond(200, json.dumps({"up_info_data": state.uploaded_bytes}).encode())
                    return
                if path.endswith("/setUploadLimit") and method == "POST":
                    state.upload_limit = int(form["limit"][0]) // 1024 * 1024
                    state.upload_changes.append(state.upload_limit)
                    self.respond(state.upload_reply_status)
                    return
            self.respond(404)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    state.base_url = f"http://127.0.0.1:{server.server_port}"
    try:
        yield state
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def clients(state):
    fritz_endpoint = Endpoint(state.base_url + "/router", "router & user", "1example!")
    qbt_endpoint = Endpoint(state.base_url + "/qbt", "admin & user", "test secret & +")
    fritz = FritzBox(HttpClient(fritz_endpoint.url), fritz_endpoint.username, fritz_endpoint.password)
    qbt = QBittorrent(HttpClient(qbt_endpoint.url), qbt_endpoint.username, qbt_endpoint.password)
    return Settings(fritz_endpoint, qbt_endpoint), fritz, qbt


class IntegrationTests(unittest.TestCase):
    def test_cli_reads_channels_in_dry_run_and_rejects_stale_data(self):
        with fake_server() as state, tempfile.TemporaryDirectory() as tmp:
            state.docsis = channels(("4QAM",) + ("64QAM",) * 3)
            state.sample = segment([80], last=time.time())
            path = Path(tmp) / "config.toml"
            path.write_text(
                f'[fritzbox]\nurl="{state.base_url}/router"\nusername="router & user"\n'
                'password_env="TEST_FRITZ_PASSWORD"\n'
                f'[qbittorrent]\nurl="{state.base_url}/qbt"\nusername="admin & user"\n'
                'password_env="TEST_QBT_PASSWORD"\n'
                '[docsis]\nexpected_upstream_channels=4\n',
                encoding="utf-8",
            )
            with patch.dict("os.environ", {"TEST_FRITZ_PASSWORD": "1example!",
                                           "TEST_QBT_PASSWORD": "test secret & +", "XDG_RUNTIME_DIR": tmp}), \
                 patch("fritz_qbt.__main__.signal.signal"), patch("fritz_qbt.__main__.logging.basicConfig"), \
                 self.assertLogs("fritz_qbt", level="INFO") as logs:
                self.assertEqual(main(["--config", str(path), "--once"]), 0)
                state.sample = segment([80], last=1)
                self.assertEqual(main(["--config", str(path), "--dry-run", "--once"]), 1)
            self.assertEqual(state.upload_changes, [])
            self.assertIn(("POST", "/router/data.lua"), state.events)
            output = "\n".join(logs.output)
            self.assertIn("target 65% of DOCSIS capacity", output)
            self.assertIn("Would set cap from unlimited to 1.00 KiB/s (dry run)", output)
            for secret in ("1example!", "fake-session", "0123456789abcdef", "test secret & +"):
                self.assertNotIn(secret, output)

    def test_eddie_skips_startup_when_controller_already_holds_lock(self):
        with tempfile.TemporaryDirectory() as runtime, patch.dict("os.environ", {"XDG_RUNTIME_DIR": runtime}), \
             patch("fritz_qbt.eddie.signal.signal"), patch("fritz_qbt.eddie.logging.basicConfig"), \
             patch("fritz_qbt.eddie._find_qbittorrent") as find_qbt, instance_lock():
            self.assertEqual(eddie_main(["--apply"]), 0)
            find_qbt.assert_not_called()

    def test_eddie_keeps_controller_across_reconnects_and_stops_on_qbittorrent_exit(self):
        start_process = subprocess.Popen

        def start_placeholder():
            child = start_process(["/usr/bin/sleep", "30"])

            def clean_up():
                if child.poll() is None:
                    child.kill()
                child.wait(timeout=3)

            self.addCleanup(clean_up)
            return child

        with fake_server() as state, tempfile.TemporaryDirectory() as runtime:
            settings, _, _ = clients(state)
            qbt_process = start_placeholder()
            controllers = []

            def start(command, **kwargs):
                if command == ["/usr/bin/qbittorrent"]:
                    self.assertTrue(kwargs["start_new_session"])
                    return qbt_process
                self.assertIn("--apply", command)
                # Only initial startup needs the launcher's readiness check.
                self.assertEqual(state.events.count(("GET", "/qbt/api/v2/transfer/uploadLimit")), 1)
                self.assertFalse(controllers, "VPN Up replaced the running controller")
                self.assertIsNone(qbt_process.poll())
                controller_process = start_placeholder()
                controllers.append(controller_process)
                for _ in range(2):
                    self.assertEqual(eddie_main(["--apply"]), 0)
                    self.assertIsNone(controller_process.poll())
                    self.assertIsNone(qbt_process.poll())
                qbt_process.terminate()
                return controller_process

            with patch.dict("os.environ", {"XDG_RUNTIME_DIR": runtime}), \
                 patch("fritz_qbt.eddie.signal.signal"), \
                 patch("fritz_qbt.eddie._find_qbittorrent", return_value=None) as find_qbt, \
                 patch("fritz_qbt.eddie.load_config", return_value=settings), \
                 patch("fritz_qbt.eddie.logging.basicConfig"), \
                 patch("fritz_qbt.eddie.subprocess.Popen", side_effect=start), \
                 self.assertLogs("fritz_qbt.eddie", level="INFO") as logs:
                self.assertEqual(eddie_main(["--apply"]), 0)
            find_qbt.assert_called_once_with()
            self.assertEqual(len(controllers), 1)
            self.assertEqual(controllers[0].returncode, -signal.SIGTERM)
            self.assertIn("qBittorrent exited | stopping upload controller", "\n".join(logs.output))

    def test_repeated_http_400_renews_sessions_before_the_next_poll(self):
        with fake_server() as state:
            settings, fritz, qbt = clients(state)
            clock = Clock()
            controller = Controller(settings, fritz, qbt, dry_run=False,
                                    wall_clock=lambda: clock.wall, monotonic=lambda: clock.mono)
            self.assertTrue(controller.poll_once())
            clock.wall += 8 * 3600
            state.docsis_status = 400
            with self.assertLogs("fritz_qbt", level="WARNING"):
                for delay in (60, 120):
                    state.sample = segment([40], last=clock.wall)
                    self.assertFalse(controller.poll_once())
                    clock.advance(delay)
            self.assertEqual(state.upload_changes, [1024])
            self.assertEqual(state.events.count(("POST", "/router/login_sid.lua")), 1)
            state.docsis_status = 200
            state.sample = segment([40], last=clock.wall)
            self.assertTrue(controller.poll_once())
            self.assertEqual(state.events.count(("POST", "/router/login_sid.lua")), 2)
            self.assertEqual(state.events.count(("POST", "/qbt/api/v2/auth/login")), 2)
            self.assertEqual(len(state.upload_changes), 2)
            self.assertGreater(state.upload_limit, 1024)
            self.assertEqual(controller.failures, 0)

    def test_real_http_channel_query_reuses_sid_and_reports_partial_capacity(self):
        with fake_server() as state:
            _, fritz, _ = clients(state)
            result = fritz.read_channels()
            self.assertAlmostEqual(result.gross_mbps, 102.4)
            self.assertEqual(result.ofdma_count, 1)
            fritz.read_sample()
            self.assertEqual(state.events.count(("POST", "/router/login_sid.lua")), 1)
            self.assertEqual(state.events.count(("POST", "/router/data.lua")), 1)

    def test_real_http_adaptive_verifies_each_minute_using_dynamic_capacity(self):
        with fake_server() as state:
            settings, fritz, qbt = clients(state)
            clock = Clock()
            state.upload_limit = 6_000_000 // 1024 * 1024
            controller = Controller(settings, fritz, qbt, dry_run=False,
                                    wall_clock=lambda: clock.wall, monotonic=lambda: clock.mono)
            for percent, modulation in ((40, "64QAM"), (40, "4QAM"), (90, "4QAM"), (40, "64QAM")):
                state.docsis = channels((modulation,))
                state.sample = segment([percent], last=clock.wall)
                self.assertTrue(controller.poll_once())
                clock.advance(60)
            self.assertEqual(state.upload_changes, [959_488, 319_488, 1024, 959_488])
            writes = [path for method, path in state.events if method == "POST" and "/transfer/" in path]
            self.assertEqual(writes, ["/qbt/api/v2/transfer/setUploadLimit"] * 4)
            self.assertEqual(state.events.count(("POST", "/qbt/api/v2/auth/login")), 1)

    def test_authenticated_transfer_reads_reuse_session_without_mutations(self):
        with fake_server() as state:
            state.cookie_name = "QBT_SID_8080"
            state.login_body = b""
            _, fritz, qbt = clients(state)
            self.assertEqual(fritz.read_sample().own_upstream_percent, 1)
            self.assertEqual(qbt.get_uploaded_bytes(), 123456)
            self.assertEqual(qbt.get_upload_limit(), 0)
            self.assertEqual(state.events.count(("POST", "/qbt/api/v2/auth/login")), 1)
            self.assertEqual(state.upload_changes, [])
            self.assertTrue(all(method == "GET" or path.endswith("/login") or path.endswith("/login_sid.lua")
                                for method, path in state.events))

    def test_real_http_ambiguous_numeric_write_reconciles_without_repeating(self):
        with fake_server() as state:
            settings, fritz, qbt = clients(state)
            clock = Clock()
            controller = Controller(settings, fritz, qbt, dry_run=False,
                                    wall_clock=lambda: clock.wall, monotonic=lambda: clock.mono)
            state.upload_reply_status = 500  # Simulate the change applying before a failed response.
            with self.assertLogs("fritz_qbt", level="WARNING"):
                self.assertFalse(controller.poll_once())
            self.assertEqual(state.upload_changes, [1024])
            self.assertIsNone(controller.last_processed)
            self.assertTrue(controller.poll_once())
            self.assertEqual(state.upload_changes, [1024])

    def test_qbt_52_cookie_works_with_empty_200_and_204_responses(self):
        for status in (200, 204):
            with self.subTest(status=status), fake_server() as state:
                state.cookie_name = "QBT_SID_8080"
                state.login_body = b""
                state.login_status = status
                settings, fritz, qbt = clients(state)
                clock = Clock()
                controller = Controller(settings, fritz, qbt,
                                        wall_clock=lambda: clock.wall, monotonic=lambda: clock.mono)
                with self.assertLogs("fritz_qbt", level="INFO") as logs:
                    self.assertTrue(controller.poll_once())
                self.assertEqual(state.upload_changes, [])
                self.assertIn("(dry run)", "\n".join(logs.output))
                self.assertEqual(state.events.count(("POST", "/qbt/api/v2/auth/login")), 1)
                self.assertNotIn("fake-session", "\n".join(logs.output))

    def test_real_http_ignores_environment_proxies(self):
        with fake_server() as state, patch.dict("os.environ", {
            "http_proxy": "http://127.0.0.1:1", "HTTP_PROXY": "http://127.0.0.1:1", "no_proxy": "",
        }):
            _, fritz, _ = clients(state)
            self.assertEqual(fritz.read_sample().upstream_percent, 80)

    def test_redirect_is_refused(self):
        with fake_server() as state:
            http = HttpClient(state.base_url)
            with self.assertRaises(HttpStatus) as exc:
                http.request("/redirect")
            self.assertEqual(exc.exception.status, 302)
            self.assertEqual(state.events, [("GET", "/redirect")])


class TransportTests(unittest.TestCase):
    def test_exception_messages_do_not_expose_urls_or_secrets(self):
        http = HttpClient("http://localhost")
        http.opener = Mock()
        http.opener.open.side_effect = URLError("http://localhost/?sid=secret-session password=secret")
        with self.assertRaises(TransportError) as exc:
            http.request("/test")
        self.assertNotIn("secret", str(exc.exception))
        self.assertNotIn("localhost", str(exc.exception))

    def test_response_size_limit(self):
        http = HttpClient("http://localhost")
        http.opener = MagicMock()
        http.opener.open.return_value.__enter__.return_value.read.return_value = b"too long"
        with patch("fritz_qbt.http.MAX_BODY", 1), self.assertRaises(ProtocolError):
            http.request("/test")

    def test_invalid_json(self):
        for raw in (b"bad json", b"\xff"):
            with self.subTest(raw=raw[:12]), self.assertRaises(ProtocolError):
                parse_json(raw)

    def test_json_decoder_recursion_error_is_sanitized(self):
        with patch("fritz_qbt.http.json.loads", side_effect=RecursionError), self.assertRaises(ProtocolError):
            parse_json(b"{}")
