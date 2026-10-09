"""Polling, freshness checks, dry-run simulation and bounded error backoff."""

import logging
import time
from datetime import datetime, timezone

from .errors import ControllerError, LoginBlocked, ProtocolError
from .policy import Policy

log = logging.getLogger("fritz_qbt")


class Controller:
    def __init__(self, settings, fritzbox, qbittorrent, *, dry_run=True,
                 wall_clock=time.time, monotonic=time.monotonic):
        self.settings = settings
        self.fritzbox = fritzbox
        self.qbittorrent = qbittorrent
        self.dry_run = dry_run
        self.wall_clock = wall_clock
        self.monotonic = monotonic
        self.policy = Policy(settings.enable_at, settings.disable_at, settings.min_hold_seconds)
        self.last_processed = None
        self._simulated_mode = None
        self.failures = 0
        self.retry_after = 0

    def _fresh(self, sample):
        age = self.wall_clock() - sample.timestamp
        if age > self.settings.max_sample_age_seconds:
            raise ProtocolError(f"Upstream sample is stale ({age:.0f}s old); preserving mode")
        if age < -self.settings.future_tolerance_seconds:
            raise ProtocolError("Upstream sample is in the future; check router/host clocks")
        if self.last_processed is not None and sample.timestamp < self.last_processed:
            raise ProtocolError("Upstream timestamp moved backwards; preserving mode")
        return age

    def poll_once(self) -> bool:
        self.retry_after = 0
        try:
            sample = self.fritzbox.read_sample()
            age = self._fresh(sample)
            actual = self.qbittorrent.get_mode()
            now = self.monotonic()
            current = actual if not self.dry_run or self._simulated_mode is None else self._simulated_mode
            self.policy.observe(current, now)
            if sample.timestamp == self.last_processed:
                log.info("No new upstream sample; observed qBittorrent mode=%s", _mode(actual))
            else:
                decision = self.policy.decide(sample.upstream_percent, current, now)
                # Re-check age after qBittorrent login/state requests before any write.
                self._fresh(sample)
                stamp = datetime.fromtimestamp(sample.timestamp, timezone.utc).isoformat()
                log.info("Upstream total=%.2f%% sample=%s age=%.0fs mode=%s decision=%s (%s)",
                         sample.upstream_percent, stamp, age, _mode(current),
                         _mode(decision.alternative), decision.reason)
                if current != decision.alternative:
                    if self.dry_run:
                        log.info("DRY-RUN: would set %s limits (actual mode=%s)",
                                 _mode(decision.alternative), _mode(actual))
                        self._simulated_mode = decision.alternative
                        confirmed = decision.alternative
                    else:
                        def before_write(observed):
                            self._fresh(sample)
                            latest = self.policy.decide(sample.upstream_percent, observed, self.monotonic())
                            if latest.alternative != decision.alternative:
                                log.info("Latest observed mode requires a hold; preserving %s", _mode(observed))
                                return False
                            return True

                        confirmed = self.qbittorrent.ensure_mode(
                            decision.alternative, dry_run=False, before_write=before_write,
                        )
                        log.info("Verified qBittorrent mode=%s", _mode(confirmed))
                    self.policy.observe(confirmed, self.monotonic())
                self.last_processed = sample.timestamp
        except ControllerError as exc:
            self.failures += 1
            if isinstance(exc, LoginBlocked):
                self.retry_after = exc.seconds
            log.warning("Poll failed (%d consecutive): %s; no further mode commands this poll",
                        self.failures, exc)
            return False
        if self.failures:
            log.info("Polling recovered after %d failed polls", self.failures)
        self.failures = 0
        return True

    def run(self, stop):
        while not stop.is_set():
            start = self.monotonic()
            ok = self.poll_once()
            delay = self.settings.poll_seconds
            if not ok:
                delay = min(
                    delay * 2 ** min(self.failures - 1, 16),
                    self.settings.error_backoff_max_seconds,
                )
                # Do not shorten an explicit AVM BlockTime to our backoff maximum.
                stop.wait(max(delay, self.retry_after))
            else:
                elapsed = self.monotonic() - start
                # Keep roughly start-to-start cadence, with no burst catch-up.
                if self.settings.poll_phase_seconds is not None:
                    delay = (self.settings.poll_phase_seconds - self.wall_clock()) % delay
                    if delay == 0:
                        delay = self.settings.poll_seconds
                else:
                    delay -= elapsed
                stop.wait(max(1, delay))


def _mode(alternative):
    return "alternative" if alternative else "normal"
