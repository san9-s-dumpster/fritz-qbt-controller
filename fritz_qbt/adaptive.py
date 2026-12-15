"""Calculate an upload cap from one completed upstream interval."""

from dataclasses import dataclass

TARGET_PERCENT = 65


@dataclass(frozen=True)
class AdaptiveDecision:
    upload_bytes: int
    credited_bytes_per_second: float | None


def calculate_limit(sample, upload_average, capacity_mbps, own_connection_mbps):
    capacity = capacity_mbps * 1_000_000 / 8
    total = capacity * (sample.upstream_percent / 100)
    credit = None
    if sample.own_upstream_percent is not None and upload_average is not None:
        own = capacity * (sample.own_upstream_percent / 100)
        credit = min(own, upload_average)
    background = total - (credit or 0)
    headroom = capacity * (TARGET_PERCENT / 100) - background
    personal = own_connection_mbps * 1_000_000 / 8
    # qBittorrent stores whole KiB/s and interprets zero as unlimited.
    upload_bytes = max(1, int(min(headroom, personal, 2_147_483_647) // 1024)) * 1024
    return AdaptiveDecision(upload_bytes, credit)
