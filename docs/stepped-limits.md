# Optional stepped upload control

The user supplied a conservative estimate of **80 Mbit/s for 100% node
utilization**, with a **10 KB/s cap at 80%**. This is an assumption for policy
planning, not a measured DOCSIS capacity. Percent utilization and actual throughput
need not scale perfectly, particularly when the upstream channel configuration
changes. Other households can raise total utilization independently of us.
Neither these tiers nor the emergency trigger can guarantee the node stays below
80%; data arrives once per minute and may represent averaged traffic.

## Initial bands

`KB/s` here means decimal kilobytes, 1000 bytes/s. This resolves the original
ambiguous “Kb/s” suggestions using the user's later explicit “10KB/s”. The
qBittorrent interface displays KiB/s, 1024 bytes/s, and stores whole KiB/s.
We round down, including the emergency cap, rather than exceeding the request.

| Total upstream | Requested cap | Effective cap (B/s) | qBittorrent (KiB/s) | Approx. share of 80 Mbit/s before rounding |
| --- | --- | --- | --- | --- |
| <30% | 2500 KB/s | 2499584 | 2441 | 25% |
| 30–<45% | 1500 KB/s | 1499136 | 1464 | 15% |
| 45–<60% | 1000 KB/s | 999424 | 976 | 10% |
| 60–<70% | 600 KB/s | 599040 | 585 | 6% |
| 70–<80% | 100 KB/s | 99328 | 97 | 1% |
| ≥80% | 10 KB/s | 9216 | 9 | 0.1% |

Only the 80% trigger and 10 KB/s emergency request were specified by the user.
The other boundaries and the reserve are provisional configurable choices.
An actual personal upload connection slower than these caps still imposes its
own bottleneck; the node estimate is not a substitute for measuring that uplink.

## Headroom and oscillation

Blindly raising a cap to 2500 KB/s close to 80% could add as much as 25 percentage
points under the capacity assumption. The initial policy instead budgets the
**full new cap on top of the current measured total**, with a five-point reserve:

```text
budget_bytes_per_second = max(0, 80 - 5 - total_percent) / 100 * 80_000_000 / 8
```

From the selected band and all smaller configured caps, it chooses the largest
cap fitting this budget. If none fits, it chooses the emergency floor. Existing
qBittorrent traffic is already part of the measured total; not subtracting it is
deliberately conservative. The policy may leave bandwidth unused, but avoids
relying on a noisy subtraction of current traffic from a previous minute's total.

For example, at 74% the 100 KB/s tier fits; at 74.1% it no longer fits, so the
policy requests 10 KB/s before reaching 80%. The emergency floor remains positive
even if other traffic already exceeds the budget. It is a qBittorrent upload
setting, not a network-wide traffic shaper, and cannot limit neighbors or every
byte of protocol/other application traffic.

Lowering a cap, including ≥80%, is immediate upon a new fresh sample and successful
API requests. Raising a cap requires the policy to select a larger cap with an
extra five percentage points added to the observed utilization, and then to
observe that same candidate for at least 180 seconds. Losing the release margin,
a changed candidate, changed observed cap, or failed poll restarts that window.
Duplicate samples cannot trigger a release, even after the timer expires.
The first observation after restarting also starts a new release window.

This is a conservative starting policy, not a tuned congestion controller.
Minute readings can still cause slower cycles as our own upload affects the
next reading. A longer dry-run is needed to evaluate that behavior. Future
calibration could compare timestamp-aligned `own`/`total` data with qBittorrent's
actual upload rate; no such subtraction or unverified capacity inference is
implemented here.

## API behavior and activation

[qBittorrent Web API documentation](https://github.com/qbittorrent/qBittorrent/wiki/WebUI-API-%28qBittorrent-5.0%29)
defines GET `transfer/uploadLimit` and POST `transfer/setUploadLimit` in bytes/s;
zero requests unlimited bandwidth. This implementation never sends zero.
[The installed release's transfer controller](https://github.com/qbittorrent/qBittorrent/blob/release-5.2.4/src/webui/api/transfercontroller.cpp)
routes that setter to `setUploadSpeedLimit`.
[Its session implementation](https://github.com/qbittorrent/qBittorrent/blob/release-5.2.4/src/base/bittorrent/sessionimpl.cpp)
edits the currently active normal/alternative profile and stores whole KiB/s.

To avoid silently repurposing the alternative profile, **tier control requires
normal mode and never toggles it automatically**. Both the service and the final
write path check mode. A mode change during verification fails the poll. These
checks cannot eliminate a concurrent switch between the check and the API write;
disable the built-in scheduler and competing controllers before choosing live
control. No scheduler or download settings are edited by this implementation.

Each poll reads the actual mode and upload cap. A matching cap causes no command.
Writes use authenticated sessions, recheck freshness immediately before the
command, and verify the resulting cap and mode. Mutations are not retried within
a failed poll; the next poll reads the cap first. Stale, future, regressing or
malformed samples preserve the current setting, as do connection errors.

The existing user's `config.toml` and qBittorrent settings were not modified.
The original `strategy = "mode"` remains the default. To experiment later:

1. Copy `config.tiers.example.toml` to `config.tiers.local.toml`, retaining the
   existing private endpoints and credential sources. Relative secret paths are
   relative to that new file.
2. Manually choose normal mode in qBittorrent when ready to evaluate this strategy.
3. Validate and observe without writes:

```sh
python -m fritz_qbt --config config.tiers.local.toml --check-config
python -m fritz_qbt --config config.tiers.local.toml --dry-run
```

Only after reviewing the dry-run and confirming live activation, run with
`--apply` or deliberately update the systemd unit's config and mode arguments.
Live tier control edits the normal upload preset, which qBittorrent saves.
Stopping leaves the last cap in place; it does not automatically raise bandwidth
or restore an old preset. Record the previous normal limit before activation and
restore it manually if desired. No service has been activated by this work.

Validation used policy tests and authenticated local fake HTTP servers, including
the emergency trigger, delayed increases, errors and ambiguous applied writes.
A read-only check of the real qBittorrent confirmed `uploadLimit` works; it was in
alternative mode. Real numeric writes remain untested until user-approved
activation.
