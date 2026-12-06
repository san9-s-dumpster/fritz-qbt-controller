"""Read upstream load and update the upload cap on each fresh router sample."""

import logging
import time
from datetime import datetime

from .adaptive import calculate_limit
from .errors import ControllerError, LoginBlocked, ProtocolError
from .formatting import cap, rate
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
        self.upload_history = UploadHistory(max_gap_seconds=max(15, 2 * settings.stats_poll_seconds))
        self._next_stats_at = 0
        self._stats_failures = 0
        self.last_processed = None
        self.failures = 0
        self.retry_after = 0

    def _check_sample_age(self, sample):
        age = self.wall_clock() - sample.timestamp
        if age > self.settings.max_sample_age_seconds:
            raise ProtocolError(f"Upstream sample is stale ({age:.0f} seconds old)")
        if age < -self.settings.future_tolerance_seconds:
            raise ProtocolError("Upstream sample is in the future")
        if self.last_processed is not None and sample.timestamp < self.last_processed:
            raise ProtocolError("Upstream sample timestamp moved backwards")

    def _check_channel_age(self, read_at):
        if not 0 <= self.monotonic() - read_at <= self.settings.max_channel_age_seconds:
            raise ProtocolError("DOCSIS channel observation is stale")

    def _read_capacity(self):
        snapshot = self.fritzbox.read_channels(self.settings.default_symbol_rate_ksps)
        if len(snapshot.channels) < self.settings.expected_upstream_channels:
            raise ProtocolError("DOCSIS upstream channel table is incomplete")
        capacity = snapshot.gross_mbps
        if capacity is None:
            raise ProtocolError("DOCSIS upstream capacity is unavailable")
        channels = ", ".join(f"{ch.channel_id} {ch.modulation}" for ch in snapshot.channels)
        log.debug("DOCSIS capacity %.2f Mbit/s from %s | OFDMA channels %d",
                  capacity, channels, snapshot.ofdma_count)
        return capacity

    def poll_once(self) -> bool:
        self.retry_after = 0
        try:
            sample = self.fritzbox.read_sample()
            self._check_sample_age(sample)
            if sample.timestamp != self.last_processed:
                self._update_cap(sample)
                self.last_processed = sample.timestamp
            else:
                log.debug("Waiting for a new upstream sample")
                self._sample_upload()
        except ControllerError as exc:
            self.upload_history.reset()
            self.failures += 1
            if isinstance(exc, LoginBlocked):
                self.retry_after = exc.seconds
            log.warning("Poll failed (%d consecutive) | %s", self.failures, exc)
            return False
        if self.failures:
            log.info("Polling recovered after %d failed polls", self.failures)
            self.failures = 0
        return True

    def _update_cap(self, sample):
        channels_read_at = self.monotonic()
        capacity = self._read_capacity()
        self._check_channel_age(channels_read_at)
        if self.qbittorrent.get_mode():
            raise ProtocolError("Upload control requires normal qBittorrent speed mode")
        actual = self.qbittorrent.get_upload_limit()
        self._sample_upload()
        self._check_sample_age(sample)
        self._check_channel_age(channels_read_at)
        end = sample.timestamp
        upload_average = self.upload_history.average(end - sample.sample_interval_seconds, end)
        decision = calculate_limit(sample, upload_average, capacity, self.settings.own_connection_mbps)
        desired = decision.upload_bytes
        if desired == actual:
            action = f"Cap stays at {cap(actual)}"
        elif self.dry_run:
            action = f"Would set cap from {cap(actual)} to {cap(desired)} (dry run)"
        else:
            def before_write(observed):
                self._check_sample_age(sample)
                self._check_channel_age(channels_read_at)
                return observed == actual

            confirmed = self.qbittorrent.ensure_upload_limit(desired, before_write=before_write)
            if confirmed == desired:
                action = f"Cap set from {cap(actual)} to {cap(confirmed)}"
            else:
                action = f"Cap changed externally to {cap(confirmed)} (update deferred)"

        stamp = datetime.fromtimestamp(end).strftime("%H:%M:%S")
        credit = decision.credited_bytes_per_second
        log.info("%s upstream %.1f%% of %.1f Mbit/s | qBittorrent credit %s | %s",
                 stamp, sample.upstream_percent, capacity,
                 "unavailable" if credit is None else rate(credit), action)

    def _retry_delay(self, failures):
        return min(self.settings.poll_seconds * 2 ** min(failures - 1, 16),
                   self.settings.error_backoff_max_seconds)

    def _sample_upload(self):
        if self.monotonic() < self._next_stats_at:
            return
        started = self.wall_clock()
        try:
            uploaded = self.qbittorrent.get_uploaded_bytes()
            self.upload_history.add(started, self.wall_clock(), self.monotonic(), uploaded)
        except ControllerError as exc:
            self.upload_history.reset()
            self._stats_failures += 1
            delay = self._retry_delay(self._stats_failures)
            self._next_stats_at = self.monotonic() + delay
            log.warning("Could not read qBittorrent upload counter (%s) | retry in %.0fs", exc, delay)
            return
        self._stats_failures = 0
        self._next_stats_at = self.monotonic() + self.settings.stats_poll_seconds

    def _wait_with_stats(self, stop, delay):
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
            if self.poll_once():
                period = self.settings.poll_seconds
                phase = self.settings.poll_phase_seconds
                delay = (phase - self.wall_clock()) % period or period
                self._wait_with_stats(stop, max(1, delay))
            else:
                # AVM may ask for a retry delay longer than our backoff maximum.
                stop.wait(max(self._retry_delay(self.failures), self.retry_after))
