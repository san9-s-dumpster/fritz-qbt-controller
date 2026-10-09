from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from fritz_qbt.__main__ import instance_lock, main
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
        self.assertEqual(settings.enable_at, 60)
        self.assertEqual(settings.disable_at, 45)
        self.assertEqual(settings.min_hold_seconds, 180)
        self.assertNotIn("test-qbt-secret", repr(settings))

    def test_relative_password_file_and_preserved_whitespace(self):
        (self.path.parent / "password.txt").write_text(" space & + secret \n", encoding="utf-8")
        settings = self.load(CONFIG.replace('[fritzbox]', '[fritzbox]\npassword_file="password.txt"'))
        self.assertEqual(settings.fritzbox.password, " space & + secret ")

    def test_custom_thresholds_and_optional_zero_hold(self):
        settings = self.load(CONFIG + '[control]\nenable_at=70\ndisable_at=30\nmin_hold_seconds=0\n')
        self.assertEqual((settings.enable_at, settings.disable_at, settings.min_hold_seconds), (70, 30, 0))

    def test_optional_poll_phase_and_validation(self):
        self.assertIsNone(self.load().poll_phase_seconds)
        self.assertEqual(self.load(CONFIG + '[control]\npoll_phase_seconds=5').poll_phase_seconds, 5)
        for phase in ('-1', '60', 'true', 'nan'):
            with self.subTest(phase=phase), self.assertRaises(ConfigError):
                self.load(CONFIG + '[control]\npoll_phase_seconds=' + phase)

    def test_tiers_are_opt_in_with_80_percent_emergency(self):
        self.assertEqual(self.load().strategy, "mode")
        settings = self.load(CONFIG + '[control]\nstrategy="tiers"\n')
        self.assertEqual(settings.tiers.node_capacity_mbps, 80)
        self.assertEqual(settings.tiers.emergency_at, 80)
        self.assertEqual(settings.tiers.emergency_upload_kbps, 10)

    def test_shipped_samples_load_with_local_credential_sources(self):
        root = Path(__file__).resolve().parent.parent
        for name, strategy in (("config.example.toml", "mode"), ("config.tiers.example.toml", "tiers"),
                               ("config.adaptive.example.toml", "adaptive")):
            text = (root / name).read_text(encoding="utf-8")
            text = text.replace('password_file = "secrets/fritz-password"', 'password_env = "FRITZ_PASSWORD"')
            text = text.replace('password_file = "secrets/qbt-password"', 'password_env = "QBT_PASSWORD"')
            with self.subTest(name=name):
                self.assertEqual(self.load(text).strategy, strategy)

    def test_custom_tiers(self):
        settings = self.load(CONFIG + '[tiers]\nnode_capacity_mbps=40\nemergency_at=90\n'
                             'bands=[{at=0,upload_kbps=500},{at=50,upload_kbps=50}]')
        self.assertEqual(settings.tiers.bands[1].upload_kbps, 50)

    def test_adaptive_shadow_is_separate_and_disabled_by_default(self):
        self.assertFalse(self.load().adaptive.shadow_enabled)
        settings = self.load(CONFIG + '[control]\nstrategy="tiers"\n'
                             '[adaptive]\nshadow_enabled=true\nown_connection_mbps=40\n')
        self.assertEqual(settings.strategy, "tiers")
        self.assertEqual(settings.adaptive.own_connection_mbps, 40)
        self.assertEqual(settings.adaptive.recovery_seconds, 180)

    def test_invalid_adaptive_settings_are_rejected(self):
        for extra in ('shadow_enabled=1', 'shadow_enabled="true"', 'target_percent=80',
                      'own_connection_mbps=0', 'uplink_fraction=2', 'stats_poll_seconds=0',
                      'window_end_offset_seconds=60', 'cap_step_kbps=501', 'unknown=1',
                      'ramp_headroom_fraction=nan', 'recovery_seconds=-1',
                      'startup_budget_fraction=-1', 'startup_budget_fraction=1.1',
                      'startup_budget_fraction=true', 'startup_budget_fraction=nan'):
            with self.subTest(extra=extra), self.assertRaises(ConfigError):
                self.load(CONFIG + '[control]\nstrategy="tiers"\n[adaptive]\n' + extra)
        with self.assertRaises(ConfigError):
            self.load(CONFIG + '[adaptive]\nshadow_enabled=true')

    def test_adaptive_is_third_strategy_and_does_not_require_shadow_enabled(self):
        settings = self.load(CONFIG + '[control]\nstrategy="adaptive"')
        self.assertEqual(settings.strategy, "adaptive")
        self.assertFalse(settings.adaptive.shadow_enabled)
        self.assertEqual(settings.adaptive.target_percent, 75)
        self.assertEqual(settings.adaptive.startup_budget_fraction, 0.5)

    def test_startup_fraction_can_be_changed_or_disabled(self):
        for fraction in (0, 0.25, 1):
            with self.subTest(fraction=fraction):
                settings = self.load(CONFIG + '[control]\nstrategy="adaptive"\n[adaptive]\n'
                                     f'startup_budget_fraction={fraction}')
                self.assertEqual(settings.adaptive.startup_budget_fraction, fraction)

    def test_invalid_tiers_fail_cleanly(self):
        entries = ('node_capacity_mbps=0', 'emergency_at=70', 'reserve_percent=80',
                   'hysteresis_percent=80', 'release_seconds=-1', 'emergency_upload_kbps=0',
                   'emergency_upload_kbps=100', 'bands=[]', 'bands=2', 'bands=[{}]',
                   'bands=[{at=1,upload_kbps=500}]',
                   'bands=[{at=0,upload_kbps=500},{at=50,upload_kbps=600}]',
                   'bands=[{at=0,upload_kbps=500},{at=0,upload_kbps=50}]',
                   'bands=[{at=0,upload_kbps=500},{at=80,upload_kbps=50}]',
                   'bands=[{at=0,upload_kbps=true}]', 'unknown=1', 'emergency_at=nan')
        for entry in entries:
            with self.subTest(entry=entry), self.assertRaises(ConfigError):
                self.load(CONFIG + '[tiers]\n' + entry)
        with self.assertRaises(ConfigError):
            self.load(CONFIG + '[control]\nstrategy="something"')

    def test_dynamic_docsis_capacity_is_opt_in_and_numeric_strategies_only(self):
        self.assertFalse(self.load().docsis.dynamic_capacity)
        settings = self.load(CONFIG + '[control]\nstrategy="adaptive"\n[docsis]\ndynamic_capacity=true')
        self.assertTrue(settings.docsis.dynamic_capacity)
        self.assertEqual(settings.docsis.capacity_efficiency, 0.8)
        with self.assertRaises(ConfigError):
            self.load(CONFIG + '[docsis]\ndynamic_capacity=true')

    def test_modulation_guard_is_independent_and_validated(self):
        self.assertFalse(self.load().docsis.modulation_guard)
        settings = self.load(CONFIG + '[control]\nstrategy="tiers"\n[docsis]\n'
                             'modulation_guard=true\nexpected_upstream_channels=4')
        self.assertTrue(settings.docsis.modulation_guard)
        self.assertFalse(settings.docsis.dynamic_capacity)
        self.assertEqual(settings.docsis.expected_upstream_channels, 4)
        self.assertEqual(settings.docsis.degraded_target_percent, 70)
        self.assertEqual(settings.docsis.degraded_ramp_upload_kbps, 250)
        self.assertEqual(settings.docsis.degraded_ramp_headroom_fraction, 0.125)
        self.assertEqual(settings.docsis.healthy_hold_seconds, 180)
        for entry in ('modulation_guard=1', 'expected_upstream_channels=true',
                      'expected_upstream_channels=-1', 'expected_upstream_channels=65',
                      'expected_upstream_channels=4.0'):
            with self.subTest(entry=entry), self.assertRaises(ConfigError):
                self.load(CONFIG + '[control]\nstrategy="tiers"\n[docsis]\n' + entry)
        with self.assertRaises(ConfigError):
            self.load(CONFIG + '[docsis]\nmodulation_guard=true')

    def test_invalid_docsis_settings_are_rejected(self):
        for entry in ('dynamic_capacity=1', 'capacity_efficiency=0', 'capacity_efficiency=1.1',
                      'capacity_efficiency=nan', 'default_symbol_rate_ksps=5.12',
                      'default_symbol_rate_ksps=5120000', 'max_sample_age_seconds=0', 'unknown=1',
                      'degraded_target_percent=0', 'degraded_target_percent=101',
                      'degraded_ramp_upload_kbps=0', 'degraded_ramp_headroom_fraction=0',
                      'degraded_ramp_headroom_fraction=1.1', 'healthy_hold_seconds=-1',
                      'healthy_hold_seconds=true', 'degraded_target_percent=nan'):
            with self.subTest(entry=entry), self.assertRaises(ConfigError):
                self.load(CONFIG + '[control]\nstrategy="adaptive"\n[docsis]\n' + entry)

    def test_obsolete_8qam_cap_has_clear_migration_error(self):
        with self.assertRaisesRegex(ConfigError, "degraded_upload_kbps is obsolete"):
            self.load(CONFIG + '[control]\nstrategy="adaptive"\n[docsis]\ndegraded_upload_kbps=300')

    def test_cautious_ramp_must_fit_adaptive_step_when_active(self):
        with self.assertRaisesRegex(ConfigError, "degraded ramp"):
            self.load(CONFIG + '[control]\nstrategy="adaptive"\n[docsis]\n'
                      'modulation_guard=true\ndegraded_ramp_upload_kbps=10')
        self.load(CONFIG + '[control]\nstrategy="tiers"\n[docsis]\n'
                  'modulation_guard=true\ndegraded_ramp_upload_kbps=10')

    def test_rejects_equal_or_reversed_hysteresis(self):
        for low in (60, 70):
            with self.subTest(low=low), self.assertRaises(ConfigError):
                self.load(CONFIG + f'[control]\ndisable_at={low}\n')

    def test_rejects_invalid_numbers(self):
        for entry in ('poll_seconds=0', 'min_hold_seconds=-1', 'enable_at=101',
                      'timeout_seconds=true', 'disable_at=nan', 'enable_at=inf',
                      'poll_seconds="60"', 'error_backoff_max_seconds=30'):
            with self.subTest(entry=entry), self.assertRaises(ConfigError):
                self.load(CONFIG + '[control]\n' + entry)

    def test_rejects_unknown_or_inline_secret_settings(self):
        for extra in ('[control]\nenbale_at=60', '[unexpected]\n', 'password="secret"'):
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
