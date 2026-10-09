"""Polling, freshness checks, dry-run simulation and bounded error backoff."""

import logging
import time
from datetime import datetime, timezone

from .errors import ControllerError, LoginBlocked, ProtocolError
from .policy import Policy
from .tiers import TierPolicy
from .adaptive import AdaptivePolicy
from .telemetry import UploadHistory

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
        self.tier_policy = TierPolicy(settings.tiers)
        self.adaptive_policy = AdaptivePolicy(settings.adaptive, settings.tiers)
        self.upload_history = UploadHistory(
            max_gap_seconds=max(15, 2 * settings.adaptive.stats_poll_seconds),
        )
        self._next_stats_at = 0
        self._stats_failures = 0
        self.last_processed = None
        self._simulated_mode = None
        self._simulated_limit = None
        self.failures = 0
        self.retry_after = 0

    def _fresh(self, sample):
        age = self.wall_clock() - sample.timestamp
        if age > self.settings.max_sample_age_seconds:
            raise ProtocolError(f"Upstream sample is stale ({age:.0f}s old); preserving setting")
        if age < -self.settings.future_tolerance_seconds:
            raise ProtocolError("Upstream sample is in the future; check router/host clocks")
        if self.last_processed is not None and sample.timestamp < self.last_processed:
            raise ProtocolError("Upstream timestamp moved backwards; preserving setting")
        return age

    def poll_once(self) -> bool:
        self.retry_after = 0
        try:
            sample = self.fritzbox.read_sample()
            age = self._fresh(sample)
            if self.settings.strategy == "tiers":
                self._poll_tiers(sample, age)
            else:
                self._poll_mode(sample, age)
            self.last_processed = sample.timestamp
        except ControllerError as exc:
            self.tier_policy.reset_release()
            self.adaptive_policy.reset()
            self.upload_history.reset()
            self.failures += 1
            if isinstance(exc, LoginBlocked):
                self.retry_after = exc.seconds
            log.warning("Poll failed (%d consecutive): %s; no further control commands this poll",
                        self.failures, exc)
            return False
        if self.failures:
            log.info("Polling recovered after %d failed polls", self.failures)
        self.failures = 0
        if self.settings.adaptive.shadow_enabled:
            self._sample_upload()
        return True

    def _poll_mode(self, sample, age):
        actual = self.qbittorrent.get_mode()
        now = self.monotonic()
        current = actual if not self.dry_run or self._simulated_mode is None else self._simulated_mode
        self.policy.observe(current, now)
        if sample.timestamp == self.last_processed:
            log.info("No new upstream sample; observed qBittorrent mode=%s", _mode(actual))
            return
        decision = self.policy.decide(sample.upstream_percent, current, now)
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

    def _poll_tiers(self, sample, age):
        if self.qbittorrent.get_mode():
            raise ProtocolError("Tier control requires normal mode; select it manually before activation")
        actual = self.qbittorrent.get_upload_limit()
        current = actual if not self.dry_run or self._simulated_limit is None else self._simulated_limit
        if sample.timestamp == self.last_processed:
            log.info("No new upstream sample; observed upload cap=%d B/s", actual)
            return
        decision = self.tier_policy.decide(sample.upstream_percent, current, self.monotonic())
        self._fresh(sample)
        stamp = datetime.fromtimestamp(sample.timestamp, timezone.utc).isoformat()
        log.info("Upstream total=%.2f%% sample=%s age=%.0fs upload=%d B/s decision=%d B/s (%s)",
                 sample.upstream_percent, stamp, age, current, decision.upload_bytes, decision.reason)
        if self.settings.adaptive.shadow_enabled:
            self._log_shadow(sample, actual)
        if current == decision.upload_bytes:
            return
        if self.dry_run:
            log.info("DRY-RUN: would set upload cap=%d B/s (%.3f KB/s; actual=%d B/s)",
                     decision.upload_bytes, decision.upload_bytes / 1000, actual)
            self._simulated_limit = decision.upload_bytes
        else:
            def before_write(observed):
                self._fresh(sample)
                latest = self.tier_policy.decide(sample.upstream_percent, observed, self.monotonic())
                return latest.upload_bytes == decision.upload_bytes

            confirmed = self.qbittorrent.ensure_upload_limit(
                decision.upload_bytes, dry_run=False, before_write=before_write,
            )
            log.info("Verified qBittorrent upload cap=%d B/s", confirmed)

    def _log_shadow(self, sample, actual):
        """Compare against real observations, never a pretend dry-run upload."""
        end = sample.timestamp + self.settings.adaptive.window_end_offset_seconds
        window = self.upload_history.window(end - sample.sample_interval_seconds, end)
        decision = self.adaptive_policy.decide(sample, actual, window, self.monotonic())
        own = sample.own_upstream_percent
        log.info(
            "SHADOW ONLY (window unverified): total=%.2f%% own=%s neighbors=%s "
            "credited=%.2fpp background_max=%.2f%% qbt_window=%s coverage=%s "
            "actual_cap=%.3f KB/s budget=%.3f KB/s proposed=%.3f KB/s (%s)",
            sample.upstream_percent,
            "unavailable" if own is None else f"{own:.2f}%",
            "unavailable" if own is None else f"{sample.upstream_percent - own:.2f}%",
            decision.credited_percent, decision.background_percent,
            "warming up/unavailable" if window is None else f"{window.bytes_per_second / 1000:.3f} KB/s",
            "unavailable" if window is None else f"{window.covered_seconds:.1f}/{window.duration_seconds:.1f}s",
            actual / 1000, decision.budget_bytes / 1000, decision.upload_bytes / 1000,
            decision.reason,
        )

    def _sample_upload(self):
        if self.monotonic() < self._next_stats_at:
            return
        started = self.wall_clock()
        try:
            stats = self.qbittorrent.get_transfer_stats()
            self.upload_history.add(started, self.wall_clock(), self.monotonic(), stats.uploaded_bytes)
        except ControllerError as exc:
            self.upload_history.reset()
            self.adaptive_policy.reset()
            self._stats_failures += 1
            delay = min(self.settings.poll_seconds * 2 ** min(self._stats_failures - 1, 16),
                        self.settings.error_backoff_max_seconds)
            self._next_stats_at = self.monotonic() + delay
            log.warning("SHADOW upload observation failed: %s; retry in %.0fs; no credit", exc, delay)
            return
        self._stats_failures = 0
        self._next_stats_at = self.monotonic() + self.settings.adaptive.stats_poll_seconds

    def _wait_with_stats(self, stop, delay):
        if not self.settings.adaptive.shadow_enabled:
            stop.wait(delay)
            return
        deadline = self.monotonic() + delay
        while not stop.is_set():
            remaining = deadline - self.monotonic()
            if remaining <= 0:
                return
            stop.wait(min(remaining, max(0, self._next_stats_at - self.monotonic())))
            if not stop.is_set() and self.monotonic() < deadline:
                self._sample_upload()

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
                self._wait_with_stats(stop, max(1, delay))


def _mode(alternative):
    return "alternative" if alternative else "normal"
