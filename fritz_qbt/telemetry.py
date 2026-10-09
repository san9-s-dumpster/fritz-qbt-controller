"""Bounded session-counter history for conservatively measuring a time window."""

from collections import deque
from dataclasses import dataclass
import math


@dataclass(frozen=True)
class CounterReading:
    started_at: float
    finished_at: float
    uploaded_bytes: int


@dataclass(frozen=True)
class UploadWindow:
    bytes_per_second: float
    covered_seconds: float
    duration_seconds: float


class UploadHistory:
    def __init__(self, *, max_gap_seconds=15, retention_seconds=900):
        self.max_gap_seconds = max_gap_seconds
        self.retention_seconds = retention_seconds
        self.readings = deque(maxlen=4096)
        self._last_mono = None

    def reset(self):
        self.readings.clear()
        self._last_mono = None

    def add(self, started_at, finished_at, finished_mono, uploaded_bytes):
        """Reset on counter decreases, long gaps, or host clock corrections."""
        if (not all(math.isfinite(v) for v in (started_at, finished_at, finished_mono))
                or finished_at < started_at or finished_at - started_at > self.max_gap_seconds):
            self.reset()
            return
        if self.readings:
            previous = self.readings[-1]
            wall_delta = finished_at - previous.finished_at
            mono_delta = finished_mono - self._last_mono
            if (started_at < previous.finished_at or mono_delta <= 0
                    or abs(wall_delta - mono_delta) > 1
                    or started_at - previous.finished_at > self.max_gap_seconds
                    or uploaded_bytes < previous.uploaded_bytes):
                self.reset()
        self.readings.append(CounterReading(started_at, finished_at, uploaded_bytes))
        self._last_mono = finished_mono
        while self.readings and self.readings[0].finished_at < finished_at - self.retention_seconds:
            self.readings.popleft()

    def window(self, start, end) -> UploadWindow | None:
        """Count only bytes bracketed by requests wholly inside the given window.

        No interpolation or extrapolation: uncertain boundary bytes earn no
        credit. Require observations on both sides to establish full coverage.
        The caller must still establish the router's averaging-window meaning.
        """
        if not math.isfinite(start) or not math.isfinite(end) or end <= start:
            return None
        rows = list(self.readings)
        before = [row for row in rows if row.finished_at <= start]
        after = [row for row in rows if row.started_at >= end]
        inside = [row for row in rows if row.started_at >= start and row.finished_at <= end]
        if not before or not after or len(inside) < 2:
            return None
        if start - before[-1].finished_at > self.max_gap_seconds or after[0].started_at - end > self.max_gap_seconds:
            return None
        duration = end - start
        covered = inside[-1].started_at - inside[0].finished_at
        if covered < 0.8 * duration:
            return None
        # A session reset/gap/clock correction clears history in add().
        uploaded = inside[-1].uploaded_bytes - inside[0].uploaded_bytes
        return UploadWindow(uploaded / duration, covered, duration)
