"""Pure hysteresis policy with a monotonic minimum alternative-mode hold."""

from dataclasses import dataclass


@dataclass(frozen=True)
class Decision:
    alternative: bool
    reason: str


class Policy:
    def __init__(self, enable_at=60.0, disable_at=45.0, min_hold_seconds=180.0):
        self.enable_at = enable_at
        self.disable_at = disable_at
        self.min_hold_seconds = min_hold_seconds
        self._alternative_since = None

    def observe(self, alternative: bool, now: float):
        if not alternative:
            self._alternative_since = None
        elif self._alternative_since is None:
            # On startup/restart, a pre-existing alternative mode gets a full hold.
            self._alternative_since = now

    def decide(self, percent: float, current: bool, now: float) -> Decision:
        self.observe(current, now)
        if percent >= self.enable_at:
            return Decision(True, "upstream at or above enable threshold")
        if percent <= self.disable_at:
            if current and now - self._alternative_since < self.min_hold_seconds:
                return Decision(True, "minimum alternative-mode hold active")
            return Decision(False, "upstream at or below restore threshold")
        return Decision(current, "within hysteresis band")
