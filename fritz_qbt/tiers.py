"""Stepped upload caps with a conservative shared-node headroom estimate."""

from dataclasses import dataclass


def cap_bytes(kbps):
    """Decimal KB/s, rounded down to qBittorrent's whole KiB/s storage."""
    return int(kbps * 1000 / 1024) * 1024


@dataclass(frozen=True)
class Band:
    at: float
    upload_kbps: float


@dataclass(frozen=True)
class TierSettings:
    node_capacity_mbps: float = 80
    emergency_at: float = 80
    emergency_upload_kbps: float = 10
    reserve_percent: float = 5
    hysteresis_percent: float = 5
    release_seconds: float = 180
    bands: tuple[Band, ...] = (Band(0, 2500), Band(30, 1500), Band(45, 1000),
                              Band(60, 600), Band(70, 100))


@dataclass(frozen=True)
class LimitDecision:
    upload_bytes: int
    reason: str


class TierPolicy:
    def __init__(self, settings):
        self.settings = settings
        self._release_since = None
        self._release_target = None
        self._observed_limit = None

    def reset_release(self):
        self._release_since = self._release_target = None

    def target(self, percent, node_capacity_mbps=None, upload_ceiling=None):
        s = self.settings
        emergency = cap_bytes(s.emergency_upload_kbps)
        if percent >= s.emergency_at:
            return LimitDecision(emergency, "emergency utilization threshold")
        band_limit = cap_bytes(next(b.upload_kbps for b in reversed(s.bands) if percent >= b.at))
        # Do not subtract our existing traffic: deliberately budget the full new cap
        # on top of the measured total. Shared-node traffic cannot be predicted.
        capacity = s.node_capacity_mbps if node_capacity_mbps is None else node_capacity_mbps
        budget = max(0, s.emergency_at - s.reserve_percent - percent) / 100 * capacity * 1_000_000 / 8
        eligible = [cap_bytes(b.upload_kbps) for b in s.bands
                    if emergency <= cap_bytes(b.upload_kbps) <= min(band_limit, budget)]
        selected = max(eligible, default=emergency)
        if upload_ceiling is not None and selected > upload_ceiling:
            return LimitDecision(upload_ceiling, "8-QAM upload ceiling")
        return LimitDecision(selected, "conservative headroom cap" if selected < band_limit else "utilization band")

    def decide(self, percent, current, now, node_capacity_mbps=None, upload_ceiling=None):
        if current != self._observed_limit:
            self.reset_release()
            self._observed_limit = current
        raw = self.target(percent, node_capacity_mbps, upload_ceiling)
        # The API represents unlimited with zero; never request zero ourselves.
        if current == 0 or raw.upload_bytes < current:
            self.reset_release()
            return raw
        if raw.upload_bytes == current:
            self.reset_release()
            return raw
        # Require extra utilization margin before relaxing, including headroom.
        relaxed = self.target(min(100, percent + self.settings.hysteresis_percent), node_capacity_mbps, upload_ceiling)
        if relaxed.upload_bytes <= current:
            self.reset_release()
            return LimitDecision(current, "release hysteresis margin not met")
        if self._release_target != relaxed.upload_bytes:
            self._release_target = relaxed.upload_bytes
            self._release_since = now
        if now - self._release_since < self.settings.release_seconds:
            return LimitDecision(current, "waiting for sustained lower utilization")
        return LimitDecision(relaxed.upload_bytes, "release margin and delay satisfied")
