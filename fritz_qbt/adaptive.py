"""Own-aware upload policy, shared by adaptive control and tier shadow comparisons."""

from collections import deque
from dataclasses import dataclass
import math

from .tiers import cap_bytes

RECOVERY_TOLERANCE_SECONDS = 1.0


@dataclass(frozen=True)
class AdaptiveSettings:
    shadow_enabled: bool = False
    own_connection_mbps: float = 80
    uplink_fraction: float = 0.9
    target_percent: float = 75
    recovery_seconds: float = 180
    background_window_seconds: float = 180
    ramp_upload_kbps: float = 500
    ramp_headroom_fraction: float = 0.25
    cap_step_kbps: float = 50
    saturation_fraction: float = 0.8
    stats_poll_seconds: float = 5
    window_end_offset_seconds: float = 0
    startup_budget_fraction: float = 0.5


@dataclass(frozen=True)
class AdaptiveProfile:
    target_percent: float
    ramp_upload_kbps: float
    ramp_headroom_fraction: float


@dataclass(frozen=True)
class AdaptiveDecision:
    upload_bytes: int
    credited_percent: float
    background_percent: float
    budget_bytes: int
    reason: str


class AdaptivePolicy:
    def __init__(self, settings, tiers):
        self.settings = settings
        self.tiers = tiers
        self.reset()

    def reset(self):
        self._background = deque(maxlen=4096)
        self._safe_since = None
        self._last_timestamp = None
        self._last_now = None
        self._last_current = None
        self._last_proposed = None

    def _quantize(self, value):
        # Decimal KB/s step, then qBittorrent's whole KiB/s conversion, downward.
        step = self.settings.cap_step_kbps * 1000
        rounded = int(value / step) * step
        return max(cap_bytes(self.tiers.emergency_upload_kbps), cap_bytes(rounded / 1000))

    def reset_recovery(self):
        self._safe_since = None

    def _budget(self, background, node_bytes, target):
        available = max(0, target - background) / 100 * node_bytes
        personal = self.settings.own_connection_mbps * 1_000_000 / 8 * self.settings.uplink_fraction
        return self._quantize(min(available, personal, 2_147_483_647))

    def decide(self, sample, current, window, now, node_capacity_mbps=None, profile=None, *,
               startup=False, credit_allowed=True):
        target = min(self.settings.target_percent, profile.target_percent) if profile else self.settings.target_percent
        ramp_kbps = min(self.settings.ramp_upload_kbps, profile.ramp_upload_kbps) if profile else self.settings.ramp_upload_kbps
        ramp_fraction = min(self.settings.ramp_headroom_fraction, profile.ramp_headroom_fraction) if profile else self.settings.ramp_headroom_fraction
        capacity = self.tiers.node_capacity_mbps if node_capacity_mbps is None else node_capacity_mbps
        node_bytes = capacity * 1_000_000 / 8
        own = sample.own_upstream_percent
        usable = own is not None and window is not None
        bootstrap = startup and self.settings.startup_budget_fraction > 0
        credit = min(own, window.bytes_per_second / node_bytes * 100) if usable and credit_allowed and not bootstrap else 0
        credit_note = "; own credit withheld (capacity changed)" if usable and not credit_allowed and not bootstrap else ""
        background = sample.upstream_percent - credit

        if self._last_timestamp is not None and sample.timestamp <= self._last_timestamp:
            background = max([background] + [value for _, value in self._background])
            budget = self._budget(background, node_bytes, target)
            if sample.upstream_percent >= self.tiers.emergency_at:
                self._safe_since = None
                emergency = cap_bytes(self.tiers.emergency_upload_kbps)
                proposed = emergency if current == 0 else min(current, emergency)
                self._last_proposed = proposed
                return AdaptiveDecision(proposed, credit, background, emergency, "emergency total utilization" + credit_note)
            proposed = budget if current == 0 else min(current, budget)
            if sample.upstream_percent >= target and current > 0:
                proposed = min(proposed, self._quantize(current * target / sample.upstream_percent))
            if sample.upstream_percent >= target or not usable or current == 0 or proposed < current:
                self._safe_since = None
            # A capacity-only update may reduce, but cannot release a hold or
            # erase safe readings. Gaps are checked at the next fresh sample.
            self._last_proposed = proposed
            return AdaptiveDecision(proposed, credit, background, budget,
                                    ("no new sample; reduction for updated profile/capacity" if proposed != current else "no new sample")
                                    + credit_note)
        if self._last_timestamp is not None:
            if (sample.timestamp - self._last_timestamp > 1.5 * sample.sample_interval_seconds
                    or now <= self._last_now or now - self._last_now > 1.5 * sample.sample_interval_seconds):
                self.reset()
        if self._last_current is not None and current != self._last_current and current != self._last_proposed:
            self._safe_since = None
        self._last_timestamp = sample.timestamp
        self._last_now = now
        self._last_current = current
        self._background.append((sample.timestamp, background))
        while self._background and self._background[0][0] < sample.timestamp - self.settings.background_window_seconds:
            self._background.popleft()
        background = max(value for _, value in self._background)
        budget = self._budget(background, node_bytes, target)

        if sample.upstream_percent >= self.tiers.emergency_at:
            self._safe_since = None
            emergency = cap_bytes(self.tiers.emergency_upload_kbps)
            proposed = emergency if current == 0 else min(current, emergency)
            reason = "emergency total utilization"
        elif sample.upstream_percent >= target:
            self._safe_since = None
            proposed = budget if current == 0 else min(current, budget, self._quantize(
                current * target / sample.upstream_percent))
            reason = "above soft target; reduce immediately"
        elif bootstrap:
            self._safe_since = None
            proposed = min(budget, self._quantize(budget * self.settings.startup_budget_fraction))
            reason = f"startup: {self.settings.startup_budget_fraction:.0%} of conservative budget; zero own credit"
        elif current == 0 or budget < current:
            self._safe_since = None
            proposed = budget
            reason = "limit to estimated headroom"
        elif not usable:
            self._safe_since = None
            proposed = current
            reason = "own/window unavailable; no increase"
        else:
            if self._safe_since is None:
                self._safe_since = now
            proposed = current
            remaining = self.settings.recovery_seconds - (now - self._safe_since)
            if budget <= current:
                reason = "at estimated budget"
            elif remaining > RECOVERY_TOLERANCE_SECONDS:
                reason = f"waiting for sustained lower utilization ({math.ceil(remaining)}s remaining)"
            elif (current != cap_bytes(self.tiers.emergency_upload_kbps)
                  and window.bytes_per_second < current * self.settings.saturation_fraction):
                reason = "current cap not substantially used; no increase"
            else:
                ramp = min(ramp_kbps * 1000, (budget - current) * ramp_fraction)
                proposed = min(budget, max(current, self._quantize(current + ramp)))
                if proposed > current:
                    reason = ("bounded ramp (emergency recovery; usage check waived)"
                              if current == cap_bytes(self.tiers.emergency_upload_kbps) else "bounded ramp")
                else:
                    reason = "headroom smaller than cap step"
        self._last_proposed = proposed
        return AdaptiveDecision(proposed, credit, background, budget, reason + credit_note)
