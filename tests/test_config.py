from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from fritz_qbt.__main__ import main
from fritz_qbt.locking import instance_lock
from fritz_qbt.config import load_config
from fritz_qbt.errors import ConfigError, ControllerError
from fritz_qbt.http import validate_url

CONFIG = '''
[fritzbox]
url = "http://fritz.box"
[qbittorrent]
url = "http://localhost:8080/qbt"
'''
FAKE_ENV = {"FRITZ_USERNAME": "router-user", "FRITZ_PASSWORD": "test-router-secret",
            "QBT_USERNAME": "qbt-user", "QBT_PASSWORD": "test-qbt-secret"}


class ConfigTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "config.toml"
        self.env = patch.dict("os.environ", FAKE_ENV, clear=True)
        self.env.start()
        self.addCleanup(self.env.stop)

    def load(self, text=CONFIG):
        self.path.write_text(text, encoding="utf-8")
        return load_config(self.path)

    def test_environment_credentials_and_defaults(self):
        settings = self.load()
        self.assertEqual(settings.fritzbox.username, "router-user")
        self.assertEqual(settings.qbittorrent.password, "test-qbt-secret")
        self.assertEqual(settings.poll_seconds, 60)
        self.assertEqual(settings.poll_phase_seconds, 5)
        self.assertEqual(settings.stats_poll_seconds, 5)
        self.assertNotIn("test-qbt-secret", repr(settings))

    def test_relative_password_file_and_preserved_whitespace(self):
        (self.path.parent / "password.txt").write_text(" space & + secret \n", encoding="utf-8")
        settings = self.load(CONFIG.replace('[fritzbox]', '[fritzbox]\npassword_file="password.txt"'))
        self.assertEqual(settings.fritzbox.password, " space & + secret ")

    def test_poll_phase_validation(self):
        self.assertEqual(self.load(CONFIG + '[control]\npoll_phase_seconds=0').poll_phase_seconds, 0)
        for phase in ('-1', '60', 'true', 'nan'):
            with self.subTest(phase=phase), self.assertRaises(ConfigError):
                self.load(CONFIG + '[control]\npoll_phase_seconds=' + phase)

    def test_shipped_example_loads_with_password_files(self):
        root = Path(__file__).resolve().parent.parent
        text = (root / "config.example.toml").read_text(encoding="utf-8")
        secrets = self.path.parent / "secrets"
        secrets.mkdir()
        (secrets / "fritz-password").write_text("mock-router\n", encoding="utf-8")
        (secrets / "qbt-password").write_text("mock-qbt\n", encoding="utf-8")
        settings = self.load(text)
        self.assertEqual(settings.own_connection_mbps, 80)
        self.assertEqual(settings.expected_upstream_channels, 0)

    def test_invalid_docsis_values_are_rejected(self):
        for entry in ('default_symbol_rate_ksps=5.12', 'default_symbol_rate_ksps=5120000',
                      'max_channel_age_seconds=0', 'unknown=1', 'expected_upstream_channels=true',
                      'expected_upstream_channels=-1', 'expected_upstream_channels=65',
                      'expected_upstream_channels=4.0'):
            with self.subTest(entry=entry), self.assertRaises(ConfigError):
                self.load(CONFIG + '[docsis]\n' + entry)

    def test_rejects_invalid_numbers(self):
        for entry in ('poll_seconds=0', 'stats_poll_seconds=0', 'own_connection_mbps=inf',
                      'timeout_seconds=true', 'future_tolerance_seconds=nan',
                      'poll_seconds="60"', 'error_backoff_max_seconds=30'):
            with self.subTest(entry=entry), self.assertRaises(ConfigError):
                self.load(CONFIG + '[control]\n' + entry)

    def test_rejects_unknown_or_inline_secret_settings(self):
        for extra in ('[control]\nunknown=60', '[tiers]\n', 'password="secret"'):
            text = CONFIG + extra if not extra.startswith('password') else CONFIG.replace(
                '[fritzbox]', '[fritzbox]\n' + extra,
            )
            with self.subTest(extra=extra), self.assertRaises(ConfigError):
                self.load(text)

    def test_rejects_multiple_credential_sources(self):
        for extra in ('password_env="FRITZ_PASSWORD"\npassword_file="anything"',
                      'username="person"\nusername_env="FRITZ_USERNAME"'):
            with self.subTest(extra=extra), self.assertRaises(ConfigError):
                self.load(CONFIG.replace('[fritzbox]', '[fritzbox]\n' + extra))

    def test_missing_credentials_fail_without_leaking_environment(self):
        with patch.dict("os.environ", {}, clear=True), self.assertRaises(ConfigError) as exc:
            self.load()
        self.assertNotIn("test-router-secret", str(exc.exception))

    def test_bad_toml_does_not_log_input(self):
        with self.assertRaises(ConfigError) as exc:
            self.load('password = "test-qbt-secret')
        self.assertNotIn("test-qbt-secret", str(exc.exception))

    def test_bad_table_shape_fails_cleanly(self):
        with self.assertRaises(ConfigError):
            self.load('control=12\n' + CONFIG)

    def test_url_validation(self):
        for url in ("http://host", "https://host:443/qbt/", "http://[::1]:8080"):
            self.assertEqual(validate_url(url), url.rstrip("/"))
        for url in ("ftp://host", "http://", "http://user:secret@host", "http://@host",
                    "http://host?q=secret", "http://host#fragment", "http://host:99999", "http://host:0",
                    "http://host/\n", "http://bad host"):
            with self.subTest(url=url), self.assertRaises(ConfigError):
                validate_url(url)

    def test_check_config_does_not_create_network_client(self):
        self.load()
        with patch("fritz_qbt.__main__.HttpClient") as http, patch("fritz_qbt.__main__.logging.basicConfig"):
            self.assertEqual(main(["--config", str(self.path), "--check-config"]), 0)
        http.assert_not_called()

    def test_only_one_controller_per_user(self):
        with patch.dict("os.environ", {"XDG_RUNTIME_DIR": self.temp.name}):
            with instance_lock():
                with self.assertRaises(ControllerError):
                    with instance_lock():
                        self.fail("second instance acquired the lock")
            with instance_lock():
                pass
