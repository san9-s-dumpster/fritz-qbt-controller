"""Validated TOML configuration; passwords only come from files or environment."""

import math
import os
from dataclasses import dataclass, field
from pathlib import Path
import tomllib

from .errors import ConfigError
from .http import validate_url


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


def load_config(path: Path) -> Settings:
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, tomllib.TOMLDecodeError):
        raise ConfigError("Cannot read configuration or invalid TOML") from None
    if set(data) - {"fritzbox", "qbittorrent", "control"}:
        raise ConfigError("Unknown top-level configuration section")
    for name in ("fritzbox", "qbittorrent", "control"):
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
    if set(control) - set(bounds) - {"poll_phase_seconds"}:
        raise ConfigError("Unknown control setting")
    options = {key: _number(control, key, *bound) for key, bound in bounds.items()}
    if options["disable_at"] >= options["enable_at"]:
        raise ConfigError("disable_at must be lower than enable_at")
    if options["error_backoff_max_seconds"] < options["poll_seconds"]:
        raise ConfigError("error_backoff_max_seconds must be at least poll_seconds")
    if "poll_phase_seconds" in control:
        options["poll_phase_seconds"] = _number(control, "poll_phase_seconds", 0, 0, 86400)
        if options["poll_phase_seconds"] >= options["poll_seconds"]:
            raise ConfigError("poll_phase_seconds must be lower than poll_seconds")
    return Settings(
        _endpoint(data.get("fritzbox", {}), "FRITZ", path.parent),
        _endpoint(data.get("qbittorrent", {}), "QBT", path.parent),
        **options,
    )
