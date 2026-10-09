"""CLI defaults to authenticated read-only dry-run; --apply explicitly enables writes."""

import argparse
from contextlib import contextmanager
import fcntl
import logging
import os
from pathlib import Path
import signal
import threading

from .config import load_config
from .errors import ControllerError
from .fritzbox import FritzBox
from .http import HttpClient
from .qbittorrent import QBittorrent
from .service import Controller
from .formatting import cap, rate
from .tiers import cap_bytes


@contextmanager
def instance_lock():
    runtime = Path(os.environ.get("XDG_RUNTIME_DIR", "/tmp"))
    path = runtime / f"fritz-qbt-{os.getuid()}.lock"
    try:
        fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    except OSError:
        raise ControllerError("Cannot open service instance lock") from None
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise ControllerError("Another controller instance is already running") from None
        yield
    finally:
        os.close(fd)


def main(argv=None):
    parser = argparse.ArgumentParser(description="FRITZ!Box upstream → qBittorrent speed-limit service")
    parser.add_argument("--config", type=Path, default=Path("config.toml"))
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="Read/authenticate and simulate control (default)")
    mode.add_argument("--apply", action="store_true", help="Permit actual qBittorrent mode/upload-cap changes")
    parser.add_argument("--once", action="store_true", help="Poll once; exit 1 on connection/data failure")
    parser.add_argument("--check-config", action="store_true", help="Validate config and credential availability without network")
    parser.add_argument("--log-level", choices=["DEBUG", "INFO", "WARNING", "ERROR"], default="INFO")
    args = parser.parse_args(argv)
    logging.basicConfig(level=args.log_level, format="%(asctime)s %(levelname)s %(message)s")
    log = logging.getLogger("fritz_qbt")
    try:
        settings = load_config(args.config.expanduser())
        if args.check_config:
            log.info("Configuration and credential sources are valid; no network requests made")
            return 0
        dry_run = not args.apply
        fritz = FritzBox(HttpClient(settings.fritzbox.url, settings.timeout_seconds, settings.fritzbox.ca_file),
                         settings.fritzbox.username, settings.fritzbox.password)
        qbt = QBittorrent(HttpClient(settings.qbittorrent.url, settings.timeout_seconds, settings.qbittorrent.ca_file),
                          settings.qbittorrent.username, settings.qbittorrent.password)
        controller = Controller(settings, fritz, qbt, dry_run=dry_run)
        stop = threading.Event()
        for sig in (signal.SIGINT, signal.SIGTERM):
            signal.signal(sig, lambda *_: stop.set())
        with instance_lock():
            node_kind = "fallback" if settings.docsis.dynamic_capacity else "estimate"
            log.info("Starting %s; strategy=%s poll=%.0fs phase=%s",
                     "DRY-RUN" if dry_run else "LIVE CONTROL", settings.strategy,
                     settings.poll_seconds, settings.poll_phase_seconds)
            if settings.docsis.dynamic_capacity:
                log.info("DOCSIS dynamic SC-QAM capacity enabled; fixed node estimate is fallback only; "
                         "efficiency=%.2f assumed symbol rate=%.0f ksymbol/s; estimate is SC-QAM only",
                         settings.docsis.capacity_efficiency, settings.docsis.default_symbol_rate_ksps)
            if settings.docsis.modulation_guard:
                log.info("DOCSIS modulation guard enabled: 8-QAM cautious adaptive target=%.1f%% "
                         "ramp<=%s headroom_fraction=%.3f healthy_hold=%.0fs; <=4-QAM emergency=%s; "
                         "expected channels=%s",
                         min(settings.adaptive.target_percent, settings.docsis.degraded_target_percent),
                         rate(min(settings.adaptive.ramp_upload_kbps, settings.docsis.degraded_ramp_upload_kbps) * 1000),
                         min(settings.adaptive.ramp_headroom_fraction, settings.docsis.degraded_ramp_headroom_fraction),
                         settings.docsis.healthy_hold_seconds,
                         cap(cap_bytes(settings.tiers.emergency_upload_kbps)),
                         settings.docsis.expected_upstream_channels or "learned from observations")
            if settings.strategy == "tiers":
                log.info("Node %s=%.1f Mbit/s emergency>=%.1f%% cap=%s reserve=%.1fpp release=%.0fs",
                         node_kind, settings.tiers.node_capacity_mbps, settings.tiers.emergency_at,
                         cap(cap_bytes(settings.tiers.emergency_upload_kbps)), settings.tiers.reserve_percent,
                         settings.tiers.release_seconds)
            elif settings.strategy == "mode":
                log.info("Enable>=%.1f%% restore<=%.1f%% hold=%.0fs",
                         settings.enable_at, settings.disable_at, settings.min_hold_seconds)
            else:
                if settings.adaptive.startup_budget_fraction > 0:
                    log.info("Adaptive startup: %.0f%% of conservative budget once per run; zero own-upload credit",
                             settings.adaptive.startup_budget_fraction * 100)
                log.info("ADAPTIVE: node %s=%.1f Mbit/s target=%.1f%% emergency>=%.1f%% cap=%s "
                         "uplink estimate=%.1f Mbit/s recovery=%.0fs stats=%.0fs "
                         "window end=sample%+.0fs (unverified)",
                         node_kind, settings.tiers.node_capacity_mbps, settings.adaptive.target_percent,
                         settings.tiers.emergency_at, cap(cap_bytes(settings.tiers.emergency_upload_kbps)),
                         settings.adaptive.own_connection_mbps, settings.adaptive.recovery_seconds,
                         settings.adaptive.stats_poll_seconds, settings.adaptive.window_end_offset_seconds)
            if settings.adaptive.shadow_enabled and settings.strategy == "tiers":
                log.info("SHADOW ONLY: own-aware proposals never applied, including with --apply; "
                         "strategy=%s owns control; uplink estimate=%.1f Mbit/s target=%.1f%% "
                         "stats=%.0fs window end=sample%+.0fs (unverified)",
                         settings.strategy, settings.adaptive.own_connection_mbps,
                         settings.adaptive.target_percent, settings.adaptive.stats_poll_seconds,
                         settings.adaptive.window_end_offset_seconds)
            if args.once:
                return 0 if controller.poll_once() else 1
            controller.run(stop)
            log.info("Stopped; qBittorrent settings left as observed")
    except ControllerError as exc:
        log.error("%s", exc)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
