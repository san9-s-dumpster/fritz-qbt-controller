"""SC-QAM capacity estimates from FRITZ!Box channel observations.

DOCSight is the protocol/formula reference; see CREDITS.md. This is a
conservative model, not a measurement of usable or full segment capacity.
"""

from dataclasses import dataclass
import math
import re

from .errors import ProtocolError


@dataclass(frozen=True)
class DocsisSettings:
    dynamic_capacity: bool = False
    capacity_efficiency: float = 0.8
    default_symbol_rate_ksps: float = 5120
    max_sample_age_seconds: float = 90
    modulation_guard: bool = False
    expected_upstream_channels: int = 0
    degraded_target_percent: float = 70
    degraded_ramp_upload_kbps: float = 250
    degraded_ramp_headroom_fraction: float = 0.125
    healthy_hold_seconds: float = 180


@dataclass(frozen=True)
class UpstreamChannel:
    channel_id: int
    qam_order: int | None
    symbol_rate_ksps: float | None
    symbol_rate_assumed: bool = False

    @property
    def gross_mbps(self):
        if self.qam_order is None or self.symbol_rate_ksps is None:
            return None
        return self.symbol_rate_ksps * math.log2(self.qam_order) / 1000

    @property
    def modulation(self):
        return "unknown" if self.qam_order is None else f"{self.qam_order}-QAM"


@dataclass(frozen=True)
class UpstreamChannels:
    channels: tuple[UpstreamChannel, ...]
    ofdma_count: int = 0

    @property
    def gross_mbps(self):
        values = [channel.gross_mbps for channel in self.channels]
        # A partial SC-QAM table must not silently become a full estimate.
        return sum(values) if values and all(value is not None for value in values) else None


@dataclass(frozen=True)
class ModulationDecision:
    emergency: bool
    reason: str


class ModulationGuard:
    """Distinguish 8-QAM degradation from emergencies; require a complete table."""
    def __init__(self, expected_channels=0):
        self.expected_channels = expected_channels

    def observe(self, snapshot):
        if snapshot is None or not snapshot.channels:
            return ModulationDecision(True, "upstream channel data unavailable")
        self.expected_channels = max(self.expected_channels, len(snapshot.channels))
        critical = [ch for ch in snapshot.channels if ch.qam_order is not None and ch.qam_order <= 4]
        if critical:
            return ModulationDecision(True, "low upstream modulation: " +
                                      ", ".join(f"{ch.channel_id}:{ch.modulation}" for ch in critical))
        if len(snapshot.channels) < self.expected_channels:
            return ModulationDecision(True, f"upstream channel table incomplete ({len(snapshot.channels)}/{self.expected_channels}); no recovery")
        if any(ch.qam_order is None for ch in snapshot.channels):
            return ModulationDecision(True, "upstream channel modulation unknown; no recovery")
        degraded = [ch for ch in snapshot.channels if ch.qam_order == 8]
        if degraded:
            return ModulationDecision(False, "degraded upstream modulation: " +
                                      ", ".join(f"{ch.channel_id}:{ch.modulation}" for ch in degraded))
        return None


class ModulationRecovery:
    """Keep the cautious profile until consecutive healthy observations suffice."""
    def __init__(self, healthy_hold_seconds=180, max_gap_seconds=90):
        self.healthy_hold_seconds = healthy_hold_seconds
        self.max_gap_seconds = max_gap_seconds
        self.degraded = False
        self.state = "healthy"
        self._healthy_since = None
        self._last_seen = None

    def reset_health(self):
        self._healthy_since = self._last_seen = None

    def observe(self, observation, now):
        state = "healthy" if observation is None else "emergency" if observation.emergency else "8-QAM"
        changed = state != self.state
        gap = self._last_seen is not None and not 0 <= now - self._last_seen <= self.max_gap_seconds
        if state != "healthy":
            self.degraded = True
            self._healthy_since = None
        elif self.degraded:
            if changed or gap or self._healthy_since is None:
                self._healthy_since = now
            if now - self._healthy_since >= self.healthy_hold_seconds:
                self.degraded = False
                self._healthy_since = None
        self.state, self._last_seen = state, now
        return changed

    def healthy_remaining(self, now):
        if self._healthy_since is None:
            return None
        return max(0, math.ceil(self.healthy_hold_seconds - (now - self._healthy_since)))


def _qam_order(value):
    if not isinstance(value, str) or len(value) > 32:
        return None
    label = re.sub(r"[\s_-]", "", value.upper())
    if label in {"QPSK", "BPSK"}:
        return 4 if label == "QPSK" else 2
    match = re.fullmatch(r"(?:(\d+)QAM|QAM(\d+))", label)
    order = int(match.group(1) or match.group(2)) if match else None
    return order if order in {2, 4, 8, 16, 32, 64} else None


def _symbol_rate(value):
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        return None
    try:
        number = float(value)
    except (ValueError, OverflowError):
        return None
    # This field is ksymbol/s, not Msymbol/s; reject ambiguous/out-of-range data.
    return number if math.isfinite(number) and 160 <= number <= 5120 else None


def parse_upstream_channels(body, default_symbol_rate_ksps=5120):
    data = body.get("data") if isinstance(body, dict) else None
    upstream = data.get("channelUs") if isinstance(data, dict) else None
    if not isinstance(upstream, dict):
        raise ProtocolError("DOCSIS response is missing upstream channel data")
    rows = upstream.get("docsis30")
    ofdma = upstream.get("docsis31", [])
    if not isinstance(rows, list) or not 1 <= len(rows) <= 64 or not isinstance(ofdma, list):
        raise ProtocolError("DOCSIS response has invalid upstream channel tables")
    channels = []
    seen = set()
    for row in rows:
        if not isinstance(row, dict):
            raise ProtocolError("Invalid DOCSIS upstream channel row")
        raw_id = row.get("channelID")
        if (isinstance(raw_id, bool) or not isinstance(raw_id, (str, int))
                or not re.fullmatch(r"[0-9]{1,5}", str(raw_id))):
            raise ProtocolError("Invalid DOCSIS upstream channel ID")
        channel_id = int(raw_id)
        if channel_id in seen:
            raise ProtocolError("Duplicate DOCSIS upstream channel ID")
        seen.add(channel_id)
        raw_rate = row.get("symbolRate")
        assumed = raw_rate in (None, "")
        rate = _symbol_rate(default_symbol_rate_ksps if assumed else raw_rate)
        channels.append(UpstreamChannel(channel_id, _qam_order(row.get("modulation") or row.get("type")),
                                        rate, assumed))
    return UpstreamChannels(tuple(channels), len(ofdma))
