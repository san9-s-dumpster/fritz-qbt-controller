"""Human-readable rates using the binary units displayed by qBittorrent."""


def rate(value):
    if value >= 1024 * 1024:
        return f"{value / (1024 * 1024):.2f} MiB/s"
    return f"{value / 1024:.2f} KiB/s"


def cap(value):
    return "unlimited" if value == 0 else rate(value)
