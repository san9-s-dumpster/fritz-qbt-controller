"""Measure segment publication timing without contacting qBittorrent."""

import argparse
import json
import math
from pathlib import Path
import time
from datetime import datetime, timezone

from .config import load_config
from .errors import ControllerError
from .fritzbox import FritzBox, SEGMENT_PATH
from .http import HttpClient, parse_json


class ProbeHttp(HttpClient):
    last_sample_time = None
    sample_interval_seconds = None

    def request(self, path, **kwargs):
        raw = super().request(path, **kwargs)
        if path == SEGMENT_PATH:
            body = parse_json(raw)
            if isinstance(body, dict):
                self.last_sample_time = body.get("lastSampleTime")
                interval = body.get("sampleInterval")
                self.sample_interval_seconds = interval / 1000 if isinstance(interval, (int, float)) else None
        return raw


def measure(fritz, http, *, duration=180, interval=1, wall_clock=time.time,
            monotonic=time.monotonic, sleep=time.sleep, on_update=None):
    """Record only numeric samples/timing; no raw responses or credentials."""
    started = wall_clock()
    start_mono = monotonic()
    deadline = start_mono + duration
    next_poll = start_mono
    observations = []
    updates = []
    errors = []
    previous = None
    newest = None
    while monotonic() < deadline:
        remaining = next_poll - monotonic()
        if remaining > 0:
            sleep(min(remaining, max(0, deadline - monotonic())))
        if monotonic() >= deadline:
            break
        request_start = wall_clock()
        request_mono = monotonic()
        try:
            sample = fritz.read_sample()
            received = wall_clock()
            row = {
                "request_started_at": request_start,
                "received_at": received,
                "request_seconds": monotonic() - request_mono,
                "router_last_sample_time": http.last_sample_time,
                "sample_interval_seconds": http.sample_interval_seconds,
                "upstream_sample_time": sample.timestamp,
                "total_upstream_percent": sample.upstream_percent,
                "upstream_sample_age_seconds": received - sample.timestamp,
            }
            observations.append(row)
            if newest is not None and sample.timestamp > newest:
                edge = {
                    "sample_time": sample.timestamp,
                    # Server-side snapshot is between request start and receipt.
                    "publication_earliest": previous["request_started_at"],
                    "publication_latest": received,
                    "detected_second_utc": received % 60,
                    "age_at_detection_seconds": received - sample.timestamp,
                    "upstream_percent": sample.upstream_percent,
                }
                updates.append(edge)
                if on_update:
                    on_update(edge)
            previous = row
            newest = sample.timestamp if newest is None else max(newest, sample.timestamp)
        except ControllerError as exc:
            errors.append({"at": wall_clock(), "error_type": type(exc).__name__})
            # Abort rather than repeatedly attempting credentials on auth/network failure.
            break
        next_poll = max(next_poll + interval, monotonic())
    return {
        "started_at": started, "finished_at": wall_clock(),
        "requested_duration_seconds": duration, "probe_interval_seconds": interval,
        "observations": observations, "updates": updates, "errors": errors,
    }


def _bounded(value, lower, upper, label):
    parsed = float(value)
    if not math.isfinite(parsed) or not lower <= parsed <= upper:
        raise argparse.ArgumentTypeError(f"{label} must be between {lower} and {upper}")
    return parsed


def main(argv=None):
    parser = argparse.ArgumentParser(description="Read-only FRITZ!Box upstream publication timing probe")
    parser.add_argument("--config", type=Path, default=Path("config.toml"))
    parser.add_argument("--duration", type=lambda v: _bounded(v, 1, 3600, "Duration"), default=180)
    parser.add_argument("--interval", type=lambda v: _bounded(v, 0.5, 60, "Interval"), default=1)
    parser.add_argument("--output", type=Path, help="Save numeric observations as JSON; must be a new file")
    args = parser.parse_args(argv)
    if args.output and args.output.exists():
        parser.error("Output already exists; choose a new file")
    try:
        settings = load_config(args.config.expanduser())
        endpoint = settings.fritzbox
        http = ProbeHttp(endpoint.url, settings.timeout_seconds, endpoint.ca_file)
        fritz = FritzBox(http, endpoint.username, endpoint.password)

        def updated(edge):
            stamp = datetime.fromtimestamp(edge["publication_latest"], timezone.utc).isoformat()
            print(f"New upstream sample observed at {stamp}; "
                  f"second={edge['detected_second_utc']:.3f}; "
                  f"sample age={edge['age_at_detection_seconds']:.3f}s; "
                  f"upstream={edge['upstream_percent']:.2f}%", flush=True)

        print(f"Read-only timing probe: {args.duration:.0f}s, one router read every {args.interval:g}s; "
              "no qBittorrent requests", flush=True)
        result = measure(fritz, http, duration=args.duration, interval=args.interval, on_update=updated)
        if args.output:
            with args.output.open("x", encoding="utf-8") as output:
                json.dump(result, output, indent=2, allow_nan=False)
                output.write("\n")
        print(f"Completed: {len(result['observations'])} reads, {len(result['updates'])} new upstream samples, "
              f"{len(result['errors'])} errors", flush=True)
        return 1 if result["errors"] else 0
    except ControllerError as exc:
        print(str(exc), flush=True)
        return 2
    except OSError:
        print("Cannot write timing report", flush=True)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
