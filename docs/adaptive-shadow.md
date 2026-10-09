# Own-aware adaptive control and shadow comparison

Select `[control].strategy = "adaptive"` in your private `config.toml` to use the
third control strategy. With `--apply`, it sets and verifies qBittorrent's normal
upload cap. `config.adaptive.example.toml` labels all its settings. Increases
are rechecked against fresh router data, the latest cap and a fresh session
counter before the setter is allowed to proceed. A manual cap change, counter
reset or observation failure can defer that increase. Alternative mode must be
disabled manually before starting; adaptive never switches profiles itself.

With `--dry-run`, adaptive sends no setting changes and logs `would set` for a
different cap. Every evaluation still uses real traffic and the real current cap;
unapplied decisions do not create a pretend future load. Restart the controller
after editing `strategy`; running instances do not reload the config.

For comparison alongside stepped control, instead keep `strategy = "tiers"`
and set `[adaptive].shadow_enabled = true`. Only this tier shadow comparison
logs `SHADOW ONLY` proposals that are never applied, including with `--apply`.
`shadow_enabled` is ignored when adaptive is selected, which always reads counters.

## Credit and bandwidth budget

The working estimates are 80 Mbit/s for the shared node and 80 Mbit/s for your own
uplink. These are separate settings, both unverified capacity assumptions.
All KB/s here means 1000 bytes/s; qBittorrent caps round down to whole KiB/s.

Router `total` and `own` come from the same sample index. `total - own` is shown as
`neighbors` in logs. Your router's own share covers its connection, potentially
including other LAN devices. The model credits **all measured qBittorrent upload**
that fits within that own share, without an arbitrary discount for other apps:

```text
credited percentage points = min(own, measured_qbt_bytes_per_second / node_bytes_per_second * 100)
background = total - credited
recent_background = maximum background over the configured history window
budget = max(0, target_percent - recent_background) / 100 * node_bytes_per_second
budget = min(budget, own_uplink_bytes_per_second * uplink_fraction)
```

This keeps uncredited traffic, including other devices and protocol overhead,
in the background estimate. A configured but unused upload cap earns no credit.
Instantaneous qBittorrent speed also earns no credit. Missing or invalid own data,
or an unavailable upload window, earns zero credit and prevents increases.

Valid dynamic-capacity changes preserve the measured upload window and recovery
history. Because the router does not timestamp channel observations, windows
starting before the latest capacity change receive zero own-upload credit.
Logs identify this as `own credit withheld (capacity changed)`, while continuing
to show the measured `qbt_window`. With usable own/window data, recovery and
usage checks can proceed against the conservative budget using total utilization
as background. Credit returns after a complete window following the capacity
observation. See [dynamic-capacity.md](dynamic-capacity.md#recovery-and-failures)
for the boundary rule, failed observations and stepped behavior.

At 80 Mbit/s, one percentage point corresponds to an estimated 100 KB/s. Assuming
the full own share is accounted for by qBittorrent, with no higher recent
background reading and before rounding, these are **budgets**, not immediate jumps:

| Total | Own credited | Background | Budget at 75% target |
| --- | --- | --- | --- |
| 70% | 20pp | 50% | 2500 KB/s |
| 70% | 2pp | 68% | 700 KB/s |
| 40% | 20pp | 20% | 5500 KB/s |

The router reports utilization, not a verified linear conversion between airtime
and payload bytes. These calculations are a model to evaluate in shadow mode.

## Window measurements and uncertainty

[DOCSight's collector](https://github.com/itsDNNS/docsight/blob/main/app/collectors/segment_utilization.py)
establishes array pairing and timestamp calculation, but does not establish
averaging-window semantics. Our publication probe establishes when new values
appear; it does not establish what period they average.

For now, the explicit **unverified hypothesis** is a window of `sampleInterval`
seconds ending at `sample.timestamp + window_end_offset_seconds`. The default
offset is zero; a negative offset tests an older window. Positive offsets are
unsupported because the latest window would not yet be observable.

[qBittorrent's transfer API](https://github.com/qbittorrent/qBittorrent/wiki/WebUI-API-%28qBittorrent-5.0%29)
provides uploaded bytes for its session. Every five seconds, adaptive takes a GET
reading of that counter. It counts only byte differences between requests wholly
inside the hypothesized router window and divides by the **full window duration**.
Unknown boundary bytes receive no credit. `coverage=55.0/60.0s`, for example,
means at least 55 seconds are bracketed inside a 60-second window. At least 80%
coverage and observations on both sides are required; no interpolation or
extrapolation fills gaps. Startup and `--once` normally show
`qbt_window=warming up/unavailable`; allow at least two new minute samples after
startup for a full preceding window. Older startup background peaks can delay
a larger budget further until they expire.

Counter decreases, missing reads, long gaps, or host clock corrections invalidate
history. Counter failures have their own bounded retry spacing. They clear credit
and block adaptive increases, while conservative reductions remain possible and
the emergency throttle acts before optional counter reads. Router failures
invalidate window history and recovery. Router polls retain their configured cadence; counter
reads occur between polls and never cause burst catch-up. A slow counter request
can delay the next router poll by up to the configured per-request HTTP timeout.

The necessary next validation is a longer read-only trace across naturally varying
upload demand: compare paired own percentages with same-window byte differences,
test window offsets, and check whether the assumed node capacity fits consistently.
Do not infer a conversion from a configured cap or a single coincidental sample.

### Initial read-only check, 2026-10-09

A three-minute diagnostic collected four paired router readings, including two
usable preceding-minute counter windows with about 55/60 seconds of coverage.
Conservative qBittorrent window rates were 702.150 and 816.865 KB/s; paired own
shares were 4.68336% and 6.75222%. The model credited those full own shares and
kept its proposed cap at the actual 1499.136 KB/s during recovery. The observed
cap remained 1499.136 KB/s and mode remained normal throughout the check.
The diagnostic sent **zero speed-limit commands**. Numeric observations are
stored locally in ignored `own-shadow.local.json`; no credentials or raw API
responses were recorded. This validates data access and window collection,
not averaging-window semantics or the physical capacity estimate.

## Control rules

- At startup, the first eligible fresh decision below the active soft target
  sets `[adaptive].startup_budget_fraction` of the conservative budget (default
  0.5; set 0 to disable). It gives zero own-upload credit even if a counter window
  exists, respects the modeled capacity, personal uplink ceiling and cautious
  8-QAM target, and rounds the result down in the existing cap steps. This initial
  decision can raise or lower an existing cap and replace unlimited upload; it
  bypasses the upload-window, recovery-wait, usage and ramp requirements. With
  the example 6.44 MiB/s budget, the default produces about 3.2 MiB/s.
  The positive emergency floor applies to tiny budgets. It never exceeds the
  calculated budget and never runs on stale data or unavailable dynamic capacity.
- Startup is consumed once per controller run, including when the first valid
  decision is an emergency or soft-target reduction. Missing data before a
  decision can defer it until the first valid observation. Policy/history resets,
  later emergencies and write failures do not rearm it. An externally changed
  cap cancels the pending startup write. Dry-run proposes it once; tier shadow
  only logs it. Restarting the controller creates a new startup opportunity.
- Total at or above 80% overrides credit and proposes 10 KB/s, quantized to 9216 B/s.
- Total at or above 75% immediately proposes a reduction toward the soft target.
- A lower estimated budget reduces the proposal immediately.
- After startup, increases require three minutes of consecutive fresh, safe readings with usable
  own/window data. Missing data, an emergency, unexpected cap changes or observation
  gaps restart recovery. This timer is `[adaptive].recovery_seconds`; it is separate
  from `[tiers].release_seconds` and mode switching's `min_hold_seconds`.
  A changed valid capacity estimate alone does not restart this wait; a newly
  unsafe reading or necessary budget reduction still does.
- An increase also requires measured upload at least 80% of the actual current cap.
  Recovery from the exact configured, quantized emergency cap is exempt from this
  usage check: throttled or idle upload must not lock the controller at its
  emergency floor. Fresh usable own/window data, safe utilization, recovery time,
  estimated headroom and modulation safeguards are still required. The usage
  check applies again after the first bounded increase.
  Each new router sample can propose at most 500 KB/s more, or 25% of remaining
  estimated headroom, whichever is smaller. Proposals use 50 KB/s steps, rounded
  down again to whole KiB/s. Sustained safe conditions allow another small ramp
  next minute without restarting the three-minute wait.
- Adaptive recovery completion allows a one-second timing tolerance: a safe
  fresh decision at 179.991 seconds can satisfy a 180-second wait rather than
  waiting another minute because of request jitter. Time still remaining outside
  that tolerance is rounded upward in logs (for example, 1.01 seconds displays
  as `2s remaining`). All data, utilization, usage and ramp checks still apply;
  duplicate samples cannot authorize an increase. This applies to adaptive and
  its tier shadow comparison; other hold timers retain their existing rules.
  Increases are evaluated at the next fresh router poll, not by a separate timer.
- Adaptive always compares against the real current cap and real uploaded bytes.
  Unapplied proposals do not accumulate into an imaginary upload trajectory.
- With the DOCSIS modulation guard enabled, 8-QAM selects the cautious profile:
  soft target 70%, ramp up to 250 KB/s and 12.5% of remaining headroom. Stable
  8-QAM still permits increases after the normal recovery wait. The normal
  profile returns after all expected channels stay ≥16-QAM for 180 seconds.
  See [dynamic-capacity.md](dynamic-capacity.md) for profile configuration,
  concurrent recovery timers, emergency precedence and data-failure behavior.

With one-minute router data and traffic from neighbors, no controller can guarantee
the segment stays below 80% between reports. The 75% target leaves room to react;
shadow measurements remain available for evaluating the assumptions with tier control.
