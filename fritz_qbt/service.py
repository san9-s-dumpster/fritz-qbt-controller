"""Polling, freshness checks, dry-run simulation and bounded error backoff."""

import logging
import time
from copy import deepcopy
from datetime import datetime, timezone

from .errors import ControllerError, LoginBlocked, ProtocolError
from .policy import Policy
from .tiers import TierPolicy, LimitDecision, cap_bytes
from .docsis import ModulationGuard, ModulationRecovery
from .adaptive import AdaptivePolicy, AdaptiveProfile
from .telemetry import UploadHistory
from .formatting import cap, rate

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
        # Process-scoped: policy/history resets must never rearm startup.
        self._startup_pending = settings.adaptive.startup_budget_fraction > 0
        self.failures = 0
        self.retry_after = 0
        self._channels = None
        self._channels_at = None
        self._node_capacity = settings.tiers.node_capacity_mbps
        self._capacity_available = True
        self._capacity_changed = False
        self._capacity_credit_after = None
        self._modulation_changed = False
        self.modulation_guard = ModulationGuard(settings.docsis.expected_upstream_channels)
        self.modulation_recovery = ModulationRecovery(settings.docsis.healthy_hold_seconds,
                                                     1.5 * settings.poll_seconds)

    def _fresh(self, sample):
        age = self.wall_clock() - sample.timestamp
        if age > self.settings.max_sample_age_seconds:
            raise ProtocolError(f"Upstream sample is stale ({age:.0f}s old); preserving setting")
        if age < -self.settings.future_tolerance_seconds:
            raise ProtocolError("Upstream sample is in the future; check router/host clocks")
        if self.last_processed is not None and sample.timestamp < self.last_processed:
            raise ProtocolError("Upstream timestamp moved backwards; preserving setting")
        return age

    def _observing_upload(self):
        return self.settings.strategy == "adaptive" or self.settings.adaptive.shadow_enabled

    def _reset_upload_recovery(self):
        self.tier_policy.reset_release()
        self.adaptive_policy.reset()
        self.upload_history.reset()

    def _read_docsis(self):
        previous_available = self._capacity_available
        self._channels = None
        self._channels_at = self.monotonic()
        try:
            self._channels = self.fritzbox.read_channels(self.settings.docsis.default_symbol_rate_ksps)
            self._fresh_channels()
        except ControllerError as exc:
            self._channels = None
            log.warning("DOCSIS channels unavailable: %s; no capacity-based increases", exc)
        gross = self._channels.gross_mbps if self._channels is not None else None
        capacity = self._node_capacity
        if self.settings.docsis.dynamic_capacity:
            self._capacity_available = gross is not None
            capacity = (gross * self.settings.docsis.capacity_efficiency if gross is not None
                        else min(self._node_capacity, self.settings.tiers.node_capacity_mbps))
            self._capacity_changed = capacity != self._node_capacity
            self._node_capacity = capacity
            if self._capacity_available and (self._capacity_changed or not previous_available
                                             or self._capacity_credit_after is None):
                # The router supplies no channel timestamp. Only a complete
                # window after this observation may earn credit at this capacity.
                # Raw byte measurements and sustained safe readings remain valid.
                self._capacity_credit_after = self.wall_clock()
            if not self._capacity_available or not previous_available:
                self._reset_upload_recovery()
        if self._channels is not None:
            details = ", ".join(
                f"{ch.channel_id}:{ch.modulation}=" +
                ("unavailable" if ch.gross_mbps is None else f"{ch.gross_mbps:.2f} Mbit/s")
                for ch in self._channels.channels
            )
            log.info("DOCSIS: SC-QAM [%s] gross=%s model=%.2f Mbit/s efficiency=%.2f "
                     "assumed_symbol_rates=%d%s%s",
                     details, "unavailable" if gross is None else f"{gross:.2f} Mbit/s",
                     capacity, self.settings.docsis.capacity_efficiency,
                     sum(ch.symbol_rate_assumed for ch in self._channels.channels),
                     " OFDMA=0" if self._channels.ofdma_count == 0 else "",
                     " (capacity unavailable; no increases)" if not self._capacity_available else "")

    def _fresh_channels(self):
        if self._channels_at is None or not 0 <= self.monotonic() - self._channels_at <= self.settings.docsis.max_sample_age_seconds:
            raise ProtocolError("DOCSIS channel observation is stale; preserving setting")

    def _fresh_inputs(self, sample):
        self._fresh(sample)
        if (self.settings.docsis.dynamic_capacity and self._capacity_available
                or self.settings.docsis.modulation_guard):
            self._fresh_channels()

    def _increase_allowed(self, sample, current, desired):
        return (current == 0 or desired <= current or
                (self._capacity_available and sample.timestamp != self.last_processed))

    def _poll_modulation_emergency(self, reason):
        """Reduce immediately for critical or unavailable channel observations."""
        self._reset_upload_recovery()
        if self.qbittorrent.get_mode():
            raise ProtocolError("Modulation upload control requires normal mode; select it manually before activation")
        actual = self.qbittorrent.get_upload_limit()
        ceiling = cap_bytes(self.settings.tiers.emergency_upload_kbps)
        self._startup_pending = False
        desired = ceiling if actual == 0 else min(actual, ceiling)
        log.warning("MODULATION EMERGENCY: %s; actual upload cap=%s decision=%s",
                    reason, cap(actual), cap(desired))
        if self._channels is not None:
            self._fresh_channels()
        if self.dry_run:
            if self.settings.strategy == "tiers":
                self._simulated_limit = desired
            if desired != actual:
                log.info("DRY-RUN: would set modulation emergency upload cap=%s", cap(desired))
            return

        def before_write(observed):
            if self._channels is not None:
                self._fresh_channels()
            # Never raise a user-imposed lower cap in the fallback path.
            return (ceiling if observed == 0 else min(observed, ceiling)) == desired

        confirmed = self.qbittorrent.ensure_upload_limit(desired, dry_run=False, before_write=before_write)
        log.info("Observed qBittorrent modulation emergency upload cap=%s%s", cap(confirmed),
                 " (verified)" if confirmed == desired else " (change deferred)")

    def _observe_modulation(self):
        observation = self.modulation_guard.observe(self._channels)
        previous_degraded = self.modulation_recovery.degraded
        changed = self.modulation_recovery.observe(observation, self.monotonic())
        self._modulation_changed = changed or previous_degraded != self.modulation_recovery.degraded
        if changed:
            # Level transitions restart recovery; repeated 8-QAM does not.
            # Finishing the healthy hold does not add another recovery wait.
            self.tier_policy.reset_release()
            self.adaptive_policy.reset_recovery()
        if self._observing_upload() and self.modulation_recovery.degraded:
            profile = self._adaptive_profile()
            remaining = self.modulation_recovery.healthy_remaining(self.monotonic())
            log.info("MODULATION PROFILE: cautious; observed=%s target=%.1f%% ramp<=%s "
                     "headroom_fraction=%.3f healthy_wait=%s",
                     self.modulation_recovery.state, profile.target_percent,
                     rate(profile.ramp_upload_kbps * 1000), profile.ramp_headroom_fraction,
                     "awaiting all channels >=16-QAM" if remaining is None else f"{remaining}s remaining")
        elif self._observing_upload() and previous_degraded:
            log.info("Modulation healthy hold satisfied; normal adaptive profile restored")
        return observation

    def _adaptive_profile(self):
        s, d = self.settings.adaptive, self.settings.docsis
        if d.modulation_guard and self.modulation_recovery.degraded:
            return AdaptiveProfile(min(s.target_percent, d.degraded_target_percent),
                                   min(s.ramp_upload_kbps, d.degraded_ramp_upload_kbps),
                                   min(s.ramp_headroom_fraction, d.degraded_ramp_headroom_fraction))
        return AdaptiveProfile(s.target_percent, s.ramp_upload_kbps, s.ramp_headroom_fraction)

    def _poll_success(self):
        if self.failures:
            log.info("Polling recovered after %d failed polls", self.failures)
        self.failures = 0
        if self._observing_upload():
            self._sample_upload()
        return True

    def poll_once(self) -> bool:
        self.retry_after = 0
        self._modulation_changed = False
        try:
            if self.settings.docsis.dynamic_capacity or self.settings.docsis.modulation_guard:
                self._read_docsis()
            if self.settings.docsis.modulation_guard:
                observation = self._observe_modulation()
                if observation is not None and observation.emergency:
                    # Fresh channel degradation must not wait for a utilization
                    # sample or upload-counter window, even if those are stale.
                    self._poll_modulation_emergency(observation.reason)
                    return self._poll_success()
            sample = self.fritzbox.read_sample()
            age = self._fresh(sample)
            if self.settings.strategy == "adaptive":
                self._poll_adaptive(sample, age)
            elif self.settings.strategy == "tiers":
                self._poll_tiers(sample, age)
            else:
                self._poll_mode(sample, age)
            self.last_processed = sample.timestamp
        except ControllerError as exc:
            self.modulation_recovery.reset_health()
            self.tier_policy.reset_release()
            self.adaptive_policy.reset()
            self.upload_history.reset()
            self.failures += 1
            if isinstance(exc, LoginBlocked):
                self.retry_after = exc.seconds
            log.warning("Poll failed (%d consecutive): %s; no further control commands this poll",
                        self.failures, exc)
            return False
        return self._poll_success()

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
        if (sample.timestamp == self.last_processed and not self._capacity_changed
                and not self._modulation_changed):
            log.info("No new upstream sample; observed upload cap=%s", cap(actual))
            return
        decision = self.tier_policy.decide(sample.upstream_percent, current, self.monotonic(),
                                           self._node_capacity)
        if not self._increase_allowed(sample, current, decision.upload_bytes):
            decision = LimitDecision(current, "DOCSIS capacity unavailable or duplicate utilization; no increase")
        self._fresh_inputs(sample)
        stamp = datetime.fromtimestamp(sample.timestamp, timezone.utc).isoformat()
        log.info("Upstream total=%.2f%% sample=%s age=%.0fs upload=%s decision=%s (%s)",
                 sample.upstream_percent, stamp, age, cap(current), cap(decision.upload_bytes), decision.reason)
        if self.settings.adaptive.shadow_enabled:
            self._log_shadow(sample, actual)
        if current == decision.upload_bytes:
            return
        if self.dry_run:
            log.info("DRY-RUN: would set upload cap=%s (actual=%s)",
                     cap(decision.upload_bytes), cap(actual))
            self._simulated_limit = decision.upload_bytes
        else:
            def before_write(observed):
                self._fresh_inputs(sample)
                latest = self.tier_policy.decide(sample.upstream_percent, observed, self.monotonic(),
                                                 self._node_capacity)
                return (latest.upload_bytes == decision.upload_bytes and
                        self._increase_allowed(sample, observed, latest.upload_bytes))

            confirmed = self.qbittorrent.ensure_upload_limit(
                decision.upload_bytes, dry_run=False, before_write=before_write,
            )
            log.info("Verified qBittorrent upload cap=%s", cap(confirmed))

    def _log_shadow(self, sample, actual):
        """Compare against real observations, never a pretend dry-run upload."""
        window = self._upload_window(sample)
        startup = self._startup_pending and self._capacity_available and sample.timestamp != self.last_processed
        decision = self.adaptive_policy.decide(sample, actual, window, self.monotonic(),
                                               self._node_capacity, self._adaptive_profile(), startup=startup,
                                               credit_allowed=self._own_credit_allowed(sample))
        if startup:
            self._startup_pending = False
        self._log_adaptive("SHADOW ONLY", sample, actual, window, decision)

    def _upload_window(self, sample):
        if not self._capacity_available:
            return None
        end = sample.timestamp + self.settings.adaptive.window_end_offset_seconds
        return self.upload_history.window(end - sample.sample_interval_seconds, end)

    def _own_credit_allowed(self, sample):
        if not self.settings.docsis.dynamic_capacity:
            return True
        start = (sample.timestamp + self.settings.adaptive.window_end_offset_seconds
                 - sample.sample_interval_seconds)
        return (self._capacity_available and self._capacity_credit_after is not None
                and start >= self._capacity_credit_after)

    def _log_adaptive(self, label, sample, actual, window, decision):
        own = sample.own_upstream_percent
        stamp = datetime.fromtimestamp(sample.timestamp, timezone.utc).isoformat()
        log.info(
            "%s (window unverified): profile=%s target=%.1f%% sample=%s age=%.0fs total=%.2f%% own=%s neighbors=%s "
            "credited=%.2fpp background_max=%.2f%% qbt_window=%s coverage=%s "
            "actual_cap=%s budget=%s %s=%s (%s)",
            label, "cautious" if self.settings.docsis.modulation_guard and self.modulation_recovery.degraded else "normal",
            self._adaptive_profile().target_percent, stamp, self.wall_clock() - sample.timestamp, sample.upstream_percent,
            "unavailable" if own is None else f"{own:.2f}%",
            "unavailable" if own is None else f"{sample.upstream_percent - own:.2f}%",
            decision.credited_percent, decision.background_percent,
            "warming up/unavailable" if window is None else rate(window.bytes_per_second),
            "unavailable" if window is None else f"{window.covered_seconds:.1f}/{window.duration_seconds:.1f}s",
            cap(actual), cap(decision.budget_bytes),
            "proposed" if label == "SHADOW ONLY" else "decision", cap(decision.upload_bytes),
            decision.reason,
        )

    def _poll_adaptive(self, sample, age):
        if self.qbittorrent.get_mode():
            raise ProtocolError("Adaptive control requires normal mode; select it manually before activation")
        actual = self.qbittorrent.get_upload_limit()
        if (sample.timestamp == self.last_processed and not self._capacity_changed
                and not self._modulation_changed):
            log.info("No new upstream sample; observed upload cap=%s", cap(actual))
            return
        startup = self._startup_pending and self._capacity_available and sample.timestamp != self.last_processed
        # Startup and emergencies act without extra counter reads. Later samples
        # refresh due observations; failure clears credit but permits reductions.
        if not startup and sample.upstream_percent < self.settings.tiers.emergency_at:
            self._sample_upload()
        self._fresh_inputs(sample)
        previous = deepcopy(self.adaptive_policy)
        window = self._upload_window(sample)
        decision = self.adaptive_policy.decide(sample, actual, window, self.monotonic(),
                                               self._node_capacity, self._adaptive_profile(), startup=startup,
                                               credit_allowed=self._own_credit_allowed(sample))
        if startup:
            self._startup_pending = False
        self._log_adaptive("ADAPTIVE", sample, actual, window, decision)
        if decision.upload_bytes == actual:
            return
        if self.dry_run:
            # Own credit must continue to use real traffic; do not invent the
            # future load that would follow an unapplied cap change.
            log.info("DRY-RUN: would set adaptive upload cap=%s (actual=%s)",
                     cap(decision.upload_bytes), cap(actual))
            return

        def before_write(observed):
            self._fresh_inputs(sample)
            if startup and observed != actual:
                log.info("Startup write deferred: upload cap changed externally; observed=%s", cap(observed))
                return False
            if not startup and observed > 0 and decision.upload_bytes > observed:
                # Detect a session-counter reset or stats failure immediately
                # before an increase, not only on the next five-second tick.
                self._sample_upload(force=True)
                self._fresh_inputs(sample)
            checked = deepcopy(previous)
            latest = checked.decide(sample, observed, self._upload_window(sample), self.monotonic(),
                                    self._node_capacity, self._adaptive_profile(), startup=startup,
                                    credit_allowed=self._own_credit_allowed(sample))
            self.adaptive_policy = checked
            if (latest.upload_bytes != decision.upload_bytes or
                    not self._increase_allowed(sample, observed, latest.upload_bytes)):
                log.info("Adaptive write deferred after recheck: %s; observed cap=%s",
                         latest.reason, cap(observed))
                return False
            return True

        confirmed = self.qbittorrent.ensure_upload_limit(
            decision.upload_bytes, dry_run=False, before_write=before_write,
        )
        log.info("Observed qBittorrent adaptive upload cap=%s%s", cap(confirmed),
                 " (verified change)" if confirmed == decision.upload_bytes else " (change deferred)")

    def _sample_upload(self, *, force=False):
        if self.monotonic() < self._next_stats_at and (not force or self._stats_failures):
            return
        started = self.wall_clock()
        try:
            stats = self.qbittorrent.get_transfer_stats()
            self.upload_history.add(started, self.wall_clock(), self.monotonic(), stats.uploaded_bytes)
        except ControllerError as exc:
            self.upload_history.reset()
            self.adaptive_policy.reset()
            self.modulation_recovery.reset_health()
            self._stats_failures += 1
            delay = min(self.settings.poll_seconds * 2 ** min(self._stats_failures - 1, 16),
                        self.settings.error_backoff_max_seconds)
            self._next_stats_at = self.monotonic() + delay
            label = "ADAPTIVE" if self.settings.strategy == "adaptive" else "SHADOW"
            log.warning("%s upload observation failed: %s; retry in %.0fs; no credit", label, exc, delay)
            return
        self._stats_failures = 0
        self._next_stats_at = self.monotonic() + self.settings.adaptive.stats_poll_seconds

    def _wait_with_stats(self, stop, delay):
        if not self._observing_upload():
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
