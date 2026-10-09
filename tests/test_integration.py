"""Real HTTP on ephemeral loopback servers; never contacts the user's services."""

from contextlib import contextmanager
from dataclasses import replace
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import MagicMock, Mock, patch
from urllib.error import URLError
from urllib.parse import parse_qs, urlsplit

from fritz_qbt.__main__ import main
from fritz_qbt.adaptive import AdaptiveSettings
from fritz_qbt.docsis import DocsisSettings
from fritz_qbt.config import Endpoint, Settings
from fritz_qbt.errors import HttpStatus, ProtocolError, TransportError
from fritz_qbt.fritzbox import FritzBox
from fritz_qbt.http import HttpClient, parse_json
from fritz_qbt.qbittorrent import QBittorrent
from fritz_qbt.probe import ProbeHttp, measure
from fritz_qbt.service import Controller
from tests.test_fritzbox import segment, session
from tests.test_docsis import channels
from tests.test_service import Clock


@contextmanager
def fake_server():
    state = Mock()
    state.mode = False
    state.supports_set = True
    state.cookie_name = "SID"
    state.login_body = b"Ok."
    state.login_status = 200
    state.upload_limit = 0
    state.upload_changes = []
    state.transfer_stats = {"up_info_data": 123456, "up_info_speed": 1000}
    state.stats_supplier = None
    state.upload_reply_status = 200
    state.sample = segment([80])
    state.docsis = channels(("32QAM", "32QAM", "16QAM", "64QAM"), ofdma=1)
    state.docsis_status = 200
    state.events = []
    state.changes = []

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
                    body = state.stats_supplier() if state.stats_supplier else state.transfer_stats
                    self.respond(200, json.dumps(body).encode())
                    return
                if path.endswith("/setUploadLimit") and method == "POST":
                    state.upload_limit = int(form["limit"][0]) // 1024 * 1024
                    state.upload_changes.append(state.upload_limit)
                    self.respond(state.upload_reply_status)
                    return
                if path.endswith("/setSpeedLimitsMode") and method == "POST":
                    if not state.supports_set:
                        self.respond(404)
                        return
                    state.mode = form.get("mode") == ["1"]
                    state.changes.append(state.mode)
                    self.respond(200)
                    return
                if path.endswith("/toggleSpeedLimitsMode") and method == "POST":
                    state.mode = not state.mode
                    state.changes.append(state.mode)
                    self.respond(200)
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


def clients(state, *, startup_budget_fraction=0):
    fritz_endpoint = Endpoint(state.base_url + "/router", "router & user", "1example!")
    qbt_endpoint = Endpoint(state.base_url + "/qbt", "admin & user", "test secret & +")
    fritz = FritzBox(HttpClient(fritz_endpoint.url), fritz_endpoint.username, fritz_endpoint.password)
    qbt = QBittorrent(HttpClient(qbt_endpoint.url), qbt_endpoint.username, qbt_endpoint.password)
    return Settings(fritz_endpoint, qbt_endpoint,
                    adaptive=AdaptiveSettings(startup_budget_fraction=startup_budget_fraction)), fritz, qbt


class IntegrationTests(unittest.TestCase):
    def test_real_http_startup_half_budget_dry_run_live_and_immediate_braking(self):
        with fake_server() as state:
            settings, fritz, qbt = clients(state, startup_budget_fraction=0.5)
            settings = replace(settings, strategy="adaptive", docsis=DocsisSettings(
                dynamic_capacity=True, modulation_guard=True, expected_upstream_channels=4))
            clock = Clock()
            state.upload_limit = 9216
            state.sample = segment([12.05], last=clock.wall)
            state.sample["data"][0]["upstream"] = [0.37]
            dry_run = Controller(settings, fritz, qbt, dry_run=True,
                                 wall_clock=lambda: clock.wall, monotonic=lambda: clock.mono)
            with self.assertLogs("fritz_qbt", level="INFO") as logs:
                self.assertTrue(dry_run.poll_once())
            self.assertEqual(state.upload_changes + state.changes, [])
            self.assertIn("startup: 50%", "\n".join(logs.output))
            state.events.clear()
            controller = Controller(settings, fritz, qbt, dry_run=False,
                                    wall_clock=lambda: clock.wall, monotonic=lambda: clock.mono)
            self.assertTrue(controller.poll_once())
            self.assertEqual(len(state.upload_changes), 1)
            self.assertGreater(state.upload_limit, 3_000_000)
            self.assertLessEqual(state.upload_limit, 0.5 * (75 - 12.05) / 100 * 81.92 * 1_000_000 / 8)
            first_write = state.events.index(("POST", "/qbt/api/v2/transfer/setUploadLimit"))
            self.assertFalse(any(path.endswith("/info") for _, path in state.events[:first_write]))
            clock.advance(60)
            state.sample = segment([80], last=clock.wall)
            self.assertTrue(controller.poll_once())
            self.assertEqual(state.upload_changes[-1], 9216)
            clock.advance(60)
            state.sample = segment([12.05], last=clock.wall)
            state.sample["data"][0]["upstream"] = [0.37]
            self.assertTrue(controller.poll_once())
            self.assertEqual(len(state.upload_changes), 2)
            self.assertEqual(state.changes, [])
            self.assertFalse(any("Download" in path for _, path in state.events))

    def test_real_http_8qam_profile_ramps_then_restores_normal_and_preserves_emergency(self):
        with fake_server() as state:
            settings, fritz, qbt = clients(state)
            settings = replace(settings, strategy="adaptive", docsis=DocsisSettings(
                modulation_guard=True, expected_upstream_channels=4))
            clock = Clock()
            clock.advance(5)
            origin = clock.wall
            speed = 3_500_000
            state.docsis = channels(("8QAM",) + ("64QAM",) * 3)
            state.upload_limit = 2499584
            controller = Controller(settings, fritz, qbt, dry_run=False,
                                    wall_clock=lambda: clock.wall, monotonic=lambda: clock.mono)
            def stats():
                clock.advance(0.01)
                return {"up_info_data": int((clock.wall - origin + 300) * speed), "up_info_speed": speed}
            state.stats_supplier = stats
            for second in range(-65, 0, 5):
                controller.upload_history.add(origin + second, origin + second,
                                              clock.mono + second, (300 + second) * speed)
            for minute in range(8):
                if minute:
                    target = clock.wall + 60
                    while clock.wall + 5 < target:
                        clock.advance(5)
                        controller._sample_upload()
                    clock.advance(target - clock.wall)
                if minute == 4:
                    state.docsis = channels(("16QAM",) * 4)
                state.sample = segment([40], last=clock.wall - clock.wall % 60)
                state.sample["data"][0]["upstream"] = [20]
                previous = state.upload_limit
                self.assertTrue(controller.poll_once())
                if minute == 3:
                    self.assertGreater(state.upload_limit, previous)
                    self.assertLessEqual(state.upload_limit - previous, 250_000)
                elif minute == 7:
                    self.assertGreater(state.upload_limit - previous, 250_000)
                    self.assertLessEqual(state.upload_limit - previous, 500_000)
                    self.assertFalse(controller.modulation_recovery.degraded)
                else:
                    self.assertEqual(state.upload_limit, previous)
            state.docsis = channels(("4QAM",) + ("64QAM",) * 3)
            state.sample = segment([0], last=1)
            with self.assertLogs("fritz_qbt", level="WARNING"):
                self.assertTrue(controller.poll_once())
            self.assertEqual(state.upload_limit, 9216)
            self.assertEqual(len(state.upload_changes), 3)
            self.assertEqual(state.changes, [])
            self.assertFalse(any("Download" in path for _, path in state.events))

    def test_cli_adaptive_docsis_config_dry_run_queries_channels_without_writes(self):
        with fake_server() as state, tempfile.TemporaryDirectory() as tmp:
            state.docsis = channels(("4QAM",) + ("64QAM",) * 3)
            path = Path(tmp) / "config.toml"
            path.write_text(
                f'[fritzbox]\nurl="{state.base_url}/router"\nusername="router & user"\n'
                'password_env="TEST_FRITZ_PASSWORD"\n'
                f'[qbittorrent]\nurl="{state.base_url}/qbt"\nusername="admin & user"\n'
                'password_env="TEST_QBT_PASSWORD"\n[control]\nstrategy="adaptive"\n'
                '[docsis]\ndynamic_capacity=true\nmodulation_guard=true\nexpected_upstream_channels=4\n',
                encoding="utf-8",
            )
            with patch.dict("os.environ", {"TEST_FRITZ_PASSWORD": "1example!",
                                           "TEST_QBT_PASSWORD": "test secret & +", "XDG_RUNTIME_DIR": tmp}), \
                 patch("fritz_qbt.__main__.signal.signal"), patch("fritz_qbt.__main__.logging.basicConfig"), \
                 self.assertLogs("fritz_qbt", level="INFO") as logs:
                self.assertEqual(main(["--config", str(path), "--dry-run", "--once"]), 0)
            self.assertEqual(state.upload_changes + state.changes, [])
            self.assertIn(("POST", "/router/data.lua"), state.events)
            output = "\n".join(logs.output)
            self.assertIn("ADAPTIVE: node fallback=", output)
            self.assertIn("MODULATION EMERGENCY", output)
            self.assertIn("DRY-RUN: would set modulation emergency", output)
            for secret in ("1example!", "fake-session", "0123456789abcdef", "test secret & +"):
                self.assertNotIn(secret, output)

    def test_real_http_modulation_emergency_dry_run_live_and_delayed_recovery(self):
        with fake_server() as state:
            settings, fritz, qbt = clients(state)
            settings = replace(settings, strategy="tiers", docsis=DocsisSettings(
                dynamic_capacity=True, modulation_guard=True, expected_upstream_channels=4))
            clock = Clock()
            state.upload_limit = 2499584
            state.docsis = channels(("64QAM",) * 3 + ("4QAM",))
            state.sample = segment([0], last=1)  # Stale utilization must not prevent a channel emergency.
            controller = Controller(settings, fritz, qbt,
                                    wall_clock=lambda: clock.wall, monotonic=lambda: clock.mono)
            with self.assertLogs("fritz_qbt", level="WARNING"):
                self.assertTrue(controller.poll_once())
            self.assertEqual(state.upload_changes, [])
            controller = Controller(settings, fritz, qbt, dry_run=False,
                                    wall_clock=lambda: clock.wall, monotonic=lambda: clock.mono)
            with self.assertLogs("fritz_qbt", level="WARNING"):
                self.assertTrue(controller.poll_once())
            self.assertEqual(state.upload_changes, [9216])
            self.assertNotIn(("GET", "/router/api/v0/monitor/segment/0"), state.events)
            for elapsed, expected in ((60, 9216), (120, 9216), (60, 2499584)):
                clock.advance(elapsed)
                state.docsis = channels(("16QAM",) * 4)
                state.sample = segment([0], last=clock.wall)
                self.assertTrue(controller.poll_once())
                self.assertEqual(state.upload_limit, expected)
            self.assertEqual(state.upload_changes, [9216, 2499584])
            self.assertEqual(state.changes, [])
            self.assertFalse(any("Download" in path for _, path in state.events))

    def test_real_http_channel_failure_cannot_release_modulation_emergency(self):
        with fake_server() as state:
            settings, fritz, qbt = clients(state)
            settings = replace(settings, strategy="adaptive", docsis=DocsisSettings(modulation_guard=True))
            state.docsis_status = 500
            state.upload_limit = 0
            controller = Controller(settings, fritz, qbt, dry_run=False)
            for _ in range(2):
                with self.assertLogs("fritz_qbt", level="WARNING"):
                    self.assertTrue(controller.poll_once())
            self.assertEqual(state.upload_changes, [9216])
            self.assertEqual(state.changes, [])
            self.assertFalse(any("Download" in path for _, path in state.events))

    def test_real_http_channel_query_reuses_sid_and_reports_partial_capacity(self):
        with fake_server() as state:
            _, fritz, _ = clients(state)
            result = fritz.read_channels()
            self.assertAlmostEqual(result.gross_mbps, 102.4)
            self.assertEqual(result.ofdma_count, 1)
            fritz.read_sample()
            self.assertEqual(state.events.count(("POST", "/router/login_sid.lua")), 1)
            self.assertEqual(state.events.count(("POST", "/router/data.lua")), 1)
            self.assertEqual(state.upload_changes + state.changes, [])

    def test_real_http_dynamic_capacity_dry_run_and_verified_reduction(self):
        with fake_server() as state:
            settings, fritz, qbt = clients(state)
            settings = replace(settings, strategy="adaptive", docsis=DocsisSettings(dynamic_capacity=True))
            clock = Clock()
            state.docsis = channels(("64QAM",))
            state.sample = segment([40], last=clock.wall)
            state.upload_limit = 6_000_000 // 1024 * 1024
            for dry_run in (True, False):
                controller = Controller(settings, fritz, qbt, dry_run=dry_run,
                                        wall_clock=lambda: clock.wall, monotonic=lambda: clock.mono)
                self.assertTrue(controller.poll_once())
                self.assertAlmostEqual(controller._node_capacity, 24.576)
                if dry_run:
                    self.assertEqual(state.upload_changes, [])
            self.assertEqual(len(state.upload_changes), 1)
            self.assertLessEqual(state.upload_limit, 1_075_200)
            self.assertEqual(state.changes, [])
            self.assertFalse(any("Download" in path for _, path in state.events))

    def test_real_http_adaptive_recovery_ramp_and_emergency_are_verified(self):
        with fake_server() as state:
            settings, fritz, qbt = clients(state)
            settings = replace(settings, strategy="adaptive")
            clock = Clock()
            clock.advance(5)
            origin = clock.wall
            speed = 2_450_000
            state.upload_limit = 2499584
            controller = Controller(settings, fritz, qbt, dry_run=False,
                                    wall_clock=lambda: clock.wall, monotonic=lambda: clock.mono)

            def stats():
                clock.advance(0.01)
                return {"up_info_data": int((clock.wall - origin + 300) * speed), "up_info_speed": speed}

            state.stats_supplier = stats
            for second in range(-65, 0, 5):
                controller.upload_history.add(origin + second, origin + second,
                                              clock.mono + second, (300 + second) * speed)
            for minute in range(4):
                if minute:
                    target = clock.wall + 60
                    while clock.wall + 5 < target:
                        clock.advance(5)
                        controller._sample_upload()
                    clock.advance(target - clock.wall)
                state.sample = segment([40], last=clock.wall - clock.wall % 60)
                state.sample["data"][0]["upstream"] = [20]
                self.assertTrue(controller.poll_once())
                self.assertEqual(len(state.upload_changes), 1 if minute == 3 else 0)
            self.assertEqual(state.upload_changes, [2949120])
            clock.advance(60)
            state.sample = segment([80], last=clock.wall - clock.wall % 60)
            state.sample["data"][0]["upstream"] = [None]
            self.assertTrue(controller.poll_once())
            self.assertEqual(state.upload_changes, [2949120, 9216])
            self.assertEqual(state.changes, [])
            self.assertEqual(state.events.count(("POST", "/qbt/api/v2/auth/login")), 1)

    def test_real_http_adaptive_dry_run_writes_no_limits(self):
        with fake_server() as state:
            settings, fritz, qbt = clients(state)
            settings = replace(settings, strategy="adaptive")
            clock = Clock()
            controller = Controller(settings, fritz, qbt,
                                    wall_clock=lambda: clock.wall, monotonic=lambda: clock.mono)
            self.assertTrue(controller.poll_once())
            self.assertEqual(state.upload_changes + state.changes, [])

    def test_shadow_stats_failure_preserves_existing_emergency_write_only(self):
        with fake_server() as state:
            settings, fritz, qbt = clients(state)
            settings = replace(settings, strategy="tiers", adaptive=AdaptiveSettings(shadow_enabled=True))
            state.transfer_stats = {"up_info_data": None}
            clock = Clock()
            controller = Controller(settings, fritz, qbt, dry_run=False,
                                    wall_clock=lambda: clock.wall, monotonic=lambda: clock.mono)
            with self.assertLogs("fritz_qbt", level="WARNING"):
                self.assertTrue(controller.poll_once())
            self.assertEqual(state.upload_changes, [9216])
            self.assertEqual(state.changes, [])
            self.assertEqual(controller.failures, 0)

    def test_authenticated_transfer_reads_reuse_session_without_mutations(self):
        with fake_server() as state:
            state.cookie_name = "QBT_SID_8080"
            state.login_body = b""
            _, fritz, qbt = clients(state)
            self.assertEqual(fritz.read_sample().own_upstream_percent, 1)
            self.assertEqual(qbt.get_transfer_stats().uploaded_bytes, 123456)
            self.assertEqual(qbt.get_transfer_stats().upload_bytes_per_second, 1000)
            self.assertEqual(state.events.count(("POST", "/qbt/api/v2/auth/login")), 1)
            self.assertEqual(state.changes + state.upload_changes, [])
            self.assertTrue(all(method == "GET" or path.endswith("/login") or path.endswith("/login_sid.lua")
                                for method, path in state.events))

    def test_real_http_tiers_dry_run_and_verified_emergency_command(self):
        with fake_server() as state:
            state.cookie_name = "QBT_SID_8080"
            state.login_body = b""
            settings, fritz, qbt = clients(state)
            settings = replace(settings, strategy="tiers")
            clock = Clock()
            controller = Controller(settings, fritz, qbt,
                                    wall_clock=lambda: clock.wall, monotonic=lambda: clock.mono)
            self.assertTrue(controller.poll_once())
            self.assertEqual(state.upload_changes, [])
            self.assertEqual(state.changes, [])
            controller = Controller(settings, fritz, qbt, dry_run=False,
                                    wall_clock=lambda: clock.wall, monotonic=lambda: clock.mono)
            self.assertTrue(controller.poll_once())
            self.assertEqual(state.upload_changes, [9216])
            clock.advance(60)
            state.sample = segment([90], last=clock.wall)
            self.assertTrue(controller.poll_once())
            self.assertEqual(state.upload_changes, [9216])
            self.assertEqual(state.changes, [])
            self.assertEqual(state.events.count(("POST", "/qbt/api/v2/auth/login")), 1)

    def test_real_http_ambiguous_numeric_write_reconciles_without_repeating(self):
        with fake_server() as state:
            settings, fritz, qbt = clients(state)
            settings = replace(settings, strategy="tiers")
            clock = Clock()
            controller = Controller(settings, fritz, qbt, dry_run=False,
                                    wall_clock=lambda: clock.wall, monotonic=lambda: clock.mono)
            state.upload_reply_status = 500  # Simulate the change applying before a failed response.
            with self.assertLogs("fritz_qbt", level="WARNING"):
                self.assertFalse(controller.poll_once())
            self.assertEqual(state.upload_changes, [9216])
            self.assertIsNone(controller.last_processed)
            self.assertTrue(controller.poll_once())
            self.assertEqual(state.upload_changes, [9216])

    def test_timing_probe_reuses_router_login_and_never_contacts_qbt(self):
        with fake_server() as state:
            clock = Clock()
            http = ProbeHttp(state.base_url + "/router")
            fritz = FritzBox(http, "router & user", "1example!")
            report = measure(fritz, http, duration=3, interval=1,
                             wall_clock=lambda: clock.wall, monotonic=lambda: clock.mono,
                             sleep=clock.advance)
            self.assertEqual(len(report["observations"]), 3)
            self.assertEqual(state.events.count(("POST", "/router/login_sid.lua")), 1)
            self.assertTrue(all(path.startswith("/router/") for _, path in state.events))
            self.assertEqual(report["observations"][0]["sample_interval_seconds"], 60)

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
                self.assertEqual(state.changes, [])
                self.assertIn("DRY-RUN: would set alternative", "\n".join(logs.output))
                self.assertEqual(state.events.count(("POST", "/qbt/api/v2/auth/login")), 1)
                self.assertNotIn("fake-session", "\n".join(logs.output))

    def test_real_http_login_cookies_hysteresis_and_hold(self):
        for supports_set in (True, False):
            with self.subTest(supports_set=supports_set), fake_server() as state:
                state.supports_set = supports_set
                settings, fritz, qbt = clients(state)
                clock = Clock()
                controller = Controller(settings, fritz, qbt, dry_run=False,
                                        wall_clock=lambda: clock.wall, monotonic=lambda: clock.mono)
                self.assertTrue(controller.poll_once())
                self.assertTrue(state.mode)
                clock.advance(60)
                state.sample = segment([45], last=clock.wall)
                self.assertTrue(controller.poll_once())
                self.assertTrue(state.mode)
                clock.advance(120)
                state.sample = segment([45], last=clock.wall)
                self.assertTrue(controller.poll_once())
                self.assertFalse(state.mode)
                self.assertEqual(state.changes, [True, False])
                self.assertEqual(state.events.count(("POST", "/qbt/api/v2/auth/login")), 1)
                self.assertEqual(state.events.count(("POST", "/router/login_sid.lua")), 1)

    def test_real_http_dry_run_has_no_mode_mutations(self):
        with fake_server() as state:
            settings, fritz, qbt = clients(state)
            clock = Clock()
            controller = Controller(settings, fritz, qbt,
                                    wall_clock=lambda: clock.wall, monotonic=lambda: clock.mono)
            with self.assertLogs("fritz_qbt", level="INFO") as logs:
                self.assertTrue(controller.poll_once())
            self.assertFalse(state.mode)
            self.assertEqual(state.changes, [])
            self.assertIn("DRY-RUN: would set alternative", "\n".join(logs.output))
            for secret in ("1example!", "fake-session", "0123456789abcdef", "test secret & +"):
                self.assertNotIn(secret, "\n".join(logs.output))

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

    def test_cli_once_defaults_to_dry_run_and_bad_data_returns_one(self):
        with fake_server() as state, tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.toml"
            path.write_text(
                f'[fritzbox]\nurl="{state.base_url}/router"\nusername="router & user"\n'
                'password_env="TEST_FRITZ_PASSWORD"\n'
                f'[qbittorrent]\nurl="{state.base_url}/qbt"\nusername="admin & user"\n'
                'password_env="TEST_QBT_PASSWORD"\n', encoding="utf-8",
            )
            state.sample = segment([80], last=time.time())
            with patch.dict("os.environ", {"TEST_FRITZ_PASSWORD": "1example!",
                                           "TEST_QBT_PASSWORD": "test secret & +", "XDG_RUNTIME_DIR": tmp}), \
                 patch("fritz_qbt.__main__.signal.signal"), patch("fritz_qbt.__main__.logging.basicConfig"):
                self.assertEqual(main(["--config", str(path), "--once"]), 0)
                self.assertEqual(state.changes, [])
                state.sample = segment([80], last=1)
                with self.assertLogs("fritz_qbt", level="WARNING"):
                    self.assertEqual(main(["--config", str(path), "--once"]), 1)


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
