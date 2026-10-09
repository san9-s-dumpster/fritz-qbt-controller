"""Validated TOML configuration; passwords only come from files or environment."""

import math
import os
from dataclasses import dataclass, field
from pathlib import Path
import tomllib

from .errors import ConfigError
from .adaptive import AdaptiveSettings
from .docsis import DocsisSettings
from .http import validate_url
from .tiers import Band, TierSettings, cap_bytes


@dataclass(frozen=True)
class Endpoint:
    url: str
    username: str
    password: str = field(repr=False)
    ca_file: str | None = None


@dataclass(frozen=True)
class Settings:
    fritzbox: Endpoint
    qbittorrent: Endpoint
    poll_seconds: float = 60
    enable_at: float = 60
    disable_at: float = 45
    min_hold_seconds: float = 180
    max_sample_age_seconds: float = 150
    future_tolerance_seconds: float = 10
    timeout_seconds: float = 10
    error_backoff_max_seconds: float = 300
    poll_phase_seconds: float | None = None
    strategy: str = "mode"
    tiers: TierSettings = field(default_factory=TierSettings)
    adaptive: AdaptiveSettings = field(default_factory=AdaptiveSettings)
    docsis: DocsisSettings = field(default_factory=DocsisSettings)


def _number(table, name, default, minimum, maximum):
    value = table.get(name, default)
    if (
        isinstance(value, bool) or not isinstance(value, (int, float))
        or not math.isfinite(value) or not minimum <= value <= maximum
    ):
        raise ConfigError(f"Invalid numeric setting: {name}")
    return float(value)


def _text(table, name, default=None):
    value = table.get(name, default)
    if not isinstance(value, str):
        raise ConfigError(f"Setting {name} must be a string")
    return value


def _path(base: Path, value: str) -> Path:
    path = Path(value).expanduser()
    return path if path.is_absolute() else base / path


def _endpoint(table, prefix, base):
    allowed = {"url", "username", "username_env", "password_env", "password_file", "ca_file"}
    if set(table) - allowed:
        raise ConfigError(f"Unknown {prefix.lower()} settings; passwords must be in files or environment")
    url = validate_url(_text(table, "url"))
    if "username" in table and "username_env" in table:
        raise ConfigError(f"Choose one username source for {prefix}")
    username = _text(table, "username") if "username" in table else os.environ.get(
        _text(table, "username_env", prefix + "_USERNAME"), ""
    )
    if "password_env" in table and "password_file" in table:
        raise ConfigError(f"Choose one password source for {prefix}")
    if "password_file" in table:
        try:
            password = _path(base, _text(table, "password_file")).read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            raise ConfigError(f"Cannot read {prefix} password file") from None
        password = password.removesuffix("\n").removesuffix("\r")
    else:
        password = os.environ.get(_text(table, "password_env", prefix + "_PASSWORD"), "")
    if not username or not password:
        raise ConfigError(f"Missing {prefix} username/password; configure credentials locally")
    ca = _text(table, "ca_file", "")
    return Endpoint(url, username, password, str(_path(base, ca)) if ca else None)


def _tiers(table):
    bounds = {
        "node_capacity_mbps": (80, 0.1, 100000),
        "emergency_at": (80, 1, 100),
        "emergency_upload_kbps": (10, 1.024, 1000000),
        "reserve_percent": (5, 0, 100),
        "hysteresis_percent": (5, 0, 100),
        "release_seconds": (180, 0, 86400),
    }
    if set(table) - set(bounds) - {"bands"}:
        raise ConfigError("Unknown tiers setting")
    values = {key: _number(table, key, *bound) for key, bound in bounds.items()}
    if values["reserve_percent"] >= values["emergency_at"]:
        raise ConfigError("reserve_percent must be lower than emergency_at")
    if values["hysteresis_percent"] >= values["emergency_at"]:
        raise ConfigError("hysteresis_percent must be lower than emergency_at")
    bands = TierSettings().bands
    if "bands" in table:
        raw = table["bands"]
        if not isinstance(raw, list) or not 1 <= len(raw) <= 20:
            raise ConfigError("tiers.bands must contain 1 to 20 bands")
        bands = []
        for entry in raw:
            if not isinstance(entry, dict) or set(entry) != {"at", "upload_kbps"}:
                raise ConfigError("Each tier band requires at and upload_kbps")
            bands.append(Band(_number(entry, "at", 0, 0, 100),
                              _number(entry, "upload_kbps", 0, 1.024, 1000000)))
        bands = tuple(bands)
    if bands[0].at != 0 or bands[-1].at >= values["emergency_at"]:
        raise ConfigError("Tier bands must start at 0 and stay below emergency_at")
    for left, right in zip(bands, bands[1:]):
        if left.at >= right.at or cap_bytes(left.upload_kbps) <= cap_bytes(right.upload_kbps):
            raise ConfigError("Tier thresholds must increase and effective upload caps must decrease")
    if cap_bytes(bands[-1].upload_kbps) <= cap_bytes(values["emergency_upload_kbps"]):
        raise ConfigError("Emergency cap must be lower than every tier cap")
    return TierSettings(bands=bands, **values)


def _adaptive(table, tiers, strategy):
    bounds = {
        "own_connection_mbps": (80, 0.1, 100000),
        "uplink_fraction": (0.9, 0.01, 1),
        "target_percent": (75, 0.01, 100),
        "recovery_seconds": (180, 0, 86400),
        "background_window_seconds": (180, 60, 900),
        "ramp_upload_kbps": (500, 1.024, 1000000),
        "ramp_headroom_fraction": (0.25, 0.01, 1),
        "cap_step_kbps": (50, 1.024, 1000000),
        "saturation_fraction": (0.8, 0.01, 1),
        "stats_poll_seconds": (5, 1, 10),
        "window_end_offset_seconds": (0, -300, 0),
        "startup_budget_fraction": (0.5, 0, 1),
    }
    if set(table) - set(bounds) - {"shadow_enabled"}:
        raise ConfigError("Unknown adaptive setting")
    enabled = table.get("shadow_enabled", False)
    if not isinstance(enabled, bool):
        raise ConfigError("adaptive.shadow_enabled must be true or false")
    values = {key: _number(table, key, *bound) for key, bound in bounds.items()}
    if values["target_percent"] >= tiers.emergency_at:
        raise ConfigError("adaptive.target_percent must be lower than tiers.emergency_at")
    if enabled and strategy == "mode":
        raise ConfigError("Adaptive settings require strategy = tiers (shadow) or adaptive")
    if values["cap_step_kbps"] > values["ramp_upload_kbps"]:
        raise ConfigError("adaptive.cap_step_kbps must not exceed ramp_upload_kbps")
    return AdaptiveSettings(shadow_enabled=enabled, **values)


def load_config(path: Path) -> Settings:
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, tomllib.TOMLDecodeError):
        raise ConfigError("Cannot read configuration or invalid TOML") from None
    if set(data) - {"fritzbox", "qbittorrent", "control", "tiers", "adaptive", "docsis"}:
        raise ConfigError("Unknown top-level configuration section")
    for name in ("fritzbox", "qbittorrent", "control", "tiers", "adaptive", "docsis"):
        if not isinstance(data.get(name, {}), dict):
            raise ConfigError(f"{name} must be a TOML table")
    control = data.get("control", {})
    bounds = {
        "poll_seconds": (60, 1, 86400),
        "enable_at": (60, 0, 100),
        "disable_at": (45, 0, 100),
        "min_hold_seconds": (180, 0, 86400),
        "max_sample_age_seconds": (150, 1, 86400),
        "future_tolerance_seconds": (10, 0, 300),
        "timeout_seconds": (10, 0.1, 120),
        "error_backoff_max_seconds": (300, 1, 86400),
    }
    if set(control) - set(bounds) - {"poll_phase_seconds", "strategy"}:
        raise ConfigError("Unknown control setting")
    options = {key: _number(control, key, *bound) for key, bound in bounds.items()}
    strategy = _text(control, "strategy", "mode")
    if strategy not in {"mode", "tiers", "adaptive"}:
        raise ConfigError("strategy must be mode, tiers or adaptive")
    if options["disable_at"] >= options["enable_at"]:
        raise ConfigError("disable_at must be lower than enable_at")
    if options["error_backoff_max_seconds"] < options["poll_seconds"]:
        raise ConfigError("error_backoff_max_seconds must be at least poll_seconds")
    if "poll_phase_seconds" in control:
        options["poll_phase_seconds"] = _number(control, "poll_phase_seconds", 0, 0, 86400)
        if options["poll_phase_seconds"] >= options["poll_seconds"]:
            raise ConfigError("poll_phase_seconds must be lower than poll_seconds")
    tiers = _tiers(data.get("tiers", {}))
    # An absent shadow section must also work with lower custom emergency thresholds.
    adaptive_table = dict(data.get("adaptive", {}))
    adaptive_table.setdefault("target_percent", min(75, tiers.emergency_at * 0.9375))
    adaptive = _adaptive(adaptive_table, tiers, strategy)
    docsis_table = data.get("docsis", {})
    docsis_bounds = {
        "degraded_target_percent": (70, 0.01, 100),
        "degraded_ramp_upload_kbps": (250, 1.024, 1_000_000),
        "degraded_ramp_headroom_fraction": (0.125, 0.01, 1),
        "healthy_hold_seconds": (180, 0, 86400),
        "capacity_efficiency": (0.8, 0.01, 1),
        "default_symbol_rate_ksps": (5120, 160, 5120),
        "max_sample_age_seconds": (90, 1, 300),
    }
    if "degraded_upload_kbps" in docsis_table:
        raise ConfigError("docsis.degraded_upload_kbps is obsolete; remove it and use degraded_target_percent and degraded_ramp_upload_kbps")
    if set(docsis_table) - set(docsis_bounds) - {"dynamic_capacity", "modulation_guard", "expected_upstream_channels"}:
        raise ConfigError("Unknown docsis setting")
    dynamic = docsis_table.get("dynamic_capacity", False)
    if not isinstance(dynamic, bool):
        raise ConfigError("docsis.dynamic_capacity must be true or false")
    guard = docsis_table.get("modulation_guard", False)
    if not isinstance(guard, bool):
        raise ConfigError("docsis.modulation_guard must be true or false")
    expected = docsis_table.get("expected_upstream_channels", 0)
    if isinstance(expected, bool) or not isinstance(expected, int) or not 0 <= expected <= 64:
        raise ConfigError("docsis.expected_upstream_channels must be an integer from 0 to 64")
    if (dynamic or guard) and strategy == "mode":
        raise ConfigError("DOCSIS capacity/modulation control requires strategy = tiers or adaptive")
    docsis = DocsisSettings(dynamic_capacity=dynamic, modulation_guard=guard,
                           expected_upstream_channels=expected, **{
        key: _number(docsis_table, key, *bound) for key, bound in docsis_bounds.items()
    })
    if (guard and (strategy == "adaptive" or adaptive.shadow_enabled)
            and adaptive.cap_step_kbps > min(adaptive.ramp_upload_kbps, docsis.degraded_ramp_upload_kbps)):
        raise ConfigError("adaptive.cap_step_kbps must not exceed the degraded ramp_upload_kbps")
    return Settings(
        _endpoint(data.get("fritzbox", {}), "FRITZ", path.parent),
        _endpoint(data.get("qbittorrent", {}), "QBT", path.parent),
        strategy=strategy, tiers=tiers, adaptive=adaptive, docsis=docsis,
        **options,
    )
