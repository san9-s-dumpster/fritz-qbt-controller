# Dynamic DOCSIS upstream capacity

Stepped and adaptive upload control can query FRITZ!Box channel observations at
each main poll (normally every 60 seconds):

```toml
[docsis]
dynamic_capacity = true
capacity_efficiency = 0.80
default_symbol_rate_ksps = 5120
max_sample_age_seconds = 90
modulation_guard = true
degraded_target_percent = 70
degraded_ramp_upload_kbps = 250
degraded_ramp_headroom_fraction = 0.125
healthy_hold_seconds = 180
expected_upstream_channels = 4
```

With this enabled, `[tiers].node_capacity_mbps` becomes a fallback rather than
the normal denominator. `[adaptive].own_connection_mbps` remains the separate
provider/measured ceiling for your connection. Mode switching does not use a
capacity estimate; enabling either DOCSIS feature with `strategy = "mode"` is rejected.

The controller queries `/data.lua` with `page=docInfo` and the AVM SID in the POST
body. This is a read-only web-interface query. The response contains
`data.channelUs.docsis30` and `data.channelUs.docsis31`. DOCSight was the protocol
reference; its SC-QAM capacity calculation uses:

```text
channel gross Mbit/s = symbol rate in ksymbol/s × log2(QAM order) / 1000
model node Mbit/s = sum of all DOCSIS 3.0 channel gross rates × capacity_efficiency
```

At the assumed 5120 ksymbol/s, a channel contributes:

| Modulation | Gross Mbit/s |
| --- | --- |
| 64-QAM | 30.72 |
| 32-QAM | 25.60 |
| 16-QAM | 20.48 |
| 8-QAM | 15.36 |
| 4-QAM / QPSK | 10.24 |

Reported `symbolRate` values take precedence. Missing values use the configured
assumption and are counted explicitly in logs. Invalid reported values are not
replaced silently. All SC-QAM rows must have recognized modulation and valid
symbol rates to produce a capacity. Missing/empty/malformed tables or duplicate
channel IDs are unavailable, not an empty healthy channel set.

An authenticated read-only check on 2026-10-09 observed four channels at
32/32/16/64-QAM, no reported symbol rates, and one OFDMA upstream channel.
The SC-QAM gross estimate for that observation is 102.40 Mbit/s; with the
default 0.80 adjustment, the controller model is 81.92 Mbit/s. Observations will
change; these figures are not a calibration or throughput measurement.

A further read-only check of the new client on 2026-10-10 observed
32/16/16/8-QAM: 81.92 Mbit/s gross and 65.536 Mbit/s adjusted, still with one
excluded OFDMA channel. The modulation safeguard identified the 8-QAM channel.
Verification made no qBittorrent setting changes.

## Limits of the estimate

OFDMA is excluded: its capacity cannot be derived from a single reported QAM
label using this formula. The log shows `OFDMA=0` only when no OFDMA upstream
channel is reported. On a mixed DOCSIS 3.0/3.1 connection this is a partial
estimate. The default 0.80 adjustment is conservative policy, not measured
protocol overhead. Modulation/symbol rate observations do not establish the
denominator used by AVM's segment utilization percentages or all capacity
available to other modems on the node. The model therefore does not promise
exact usable bandwidth or guarantee that node load remains below 80%.

## Recovery and failures

Changed capacity preserves upload-counter history, recent background peaks and
the increase-recovery timer. The new estimate updates the budget immediately;
a lower budget can still reduce the cap without waiting for a new utilization
sample. Stepped control keeps its release wait while the eligible cap stays the
same; its usual target-change and safety rules still apply.

The router supplies no channel-measurement timestamp. On the first valid model
and each capacity change, the controller records the end of the local channel
request. Own-upload credit stays zero until the entire hypothesized utilization
window starts at or after that observation. This includes older windows evaluated
against a newer capacity estimate. Unchanged capacity observations do not move
that boundary. With the default minute window and five-second polling phase,
credit usually returns on the second new minute sample after a change.

During that uncertainty, `qbt_window` still reports real measured traffic and
logs say `own credit withheld (capacity changed)`. Valid own/window data can
still satisfy the recovery and usage checks, with total utilization counted as
background rather than subtracting our own share. Frequent changes therefore
need not prevent increases within this more conservative budget. Missing own or
counter data still blocks increases; changed capacity does not make invalid
traffic measurements usable. Duplicate samples cannot raise the cap or release
a hold; capacity-only updates do not discard otherwise valid safe readings.

If the channel query/model is unavailable, the controller uses the smaller of
the last model and the configured fallback for conservative reductions, blocks
increases, and discards credit/recovery history. Valid total-utilization emergency
readings still reduce the cap. It does not silently revert to the fallback and
raise upload speed. Before writes, channel observation age is checked against
`max_sample_age_seconds`, measured from the start of the local request; the
router does not supply a channel-measurement timestamp. No cached channel data
is reused across failed reads. Duplicate utilization readings cannot authorize
increases, but a newly observed capacity loss can cause a reduction.

Both live and dry-run use this model. Dry-run never applies a speed-limit change.
Restart your manually launched controller after changing its code/config.

## Low-modulation upload safeguard

`modulation_guard = true` works with stepped or adaptive upload control,
independently of `dynamic_capacity`:

| Worst observed SC-QAM state | Upload behavior |
| --- | --- |
| All expected channels ≥16-QAM | Normal adaptive profile after the healthy hold |
| At least one 8-QAM, all others ≥8-QAM | Cautious adaptive profile; budget based on capacity and background traffic |
| At least one 4-QAM/QPSK or BPSK | `[tiers].emergency_upload_kbps`, default 10 decimal KB/s |
| Missing, incomplete or unknown channel health | Emergency cap |

Cautious adaptive control (including tier shadow comparisons) uses a 70% soft
utilization target, a maximum increase of 250 decimal KB/s per fresh sample, and
at most 12.5% of remaining estimated headroom per increase. The actual settings
are the smaller of these `[docsis]` values and the normal `[adaptive]` values,
so stricter custom normal settings remain stricter. The capacity estimate already
includes each channel's modulation loss; there is no fixed 8-QAM upload ceiling.
For example, a 64 Mbit/s model with 20% estimated background traffic gives a
4.0 MB/s budget at a 70% target, before recovery/ramp checks and rounding.
Ordinary stepped control retains its bands and capacity-based headroom calculation;
the cautious profile settings only affect adaptive control and shadow proposals.
The one-time adaptive startup decision uses half its zero-credit budget by
default, calculated with the cautious target when 8-QAM is present. It does not
wait for an upload window or use the per-sample ramp bound. Subsequent increases
use the normal cautious recovery and ramp checks.
Total utilization at or above `[tiers].emergency_at` still overrides the profile.
qBittorrent stores whole KiB/s, so 10 KB/s rounds down to 9 KiB/s. The
controller never changes download limits or switches to the alternative profile.
As with other numeric upload control, qBittorrent must be in normal mode.

The 4-QAM emergency takes priority over utilization and counter windows.
8-QAM uses the utilization policy: reductions apply immediately when fresh data
requires them, while unavailable/stale utilization preserves the current cap
and uses error backoff. Duplicate utilization cannot authorize increases; a new
cautious profile or capacity loss may still authorize a reduction.
The final write rechecks observation age and the
current qBittorrent cap; it cannot raise an externally lowered cap. Applied caps
are verified and already correct limits are not sent again.

Missing/unparseable/unknown channel data also requires the emergency cap: an
unknown state cannot establish that every channel has recovered. The configured
`expected_upstream_channels` is a minimum SC-QAM count; use 4 for the observed
FRITZ!Box 6660 setup. A value of 0 learns the largest count seen in this process.
Once a larger count has been observed, a disappearing channel cannot establish
recovery, even when the remaining rows all say 64-QAM. The learned count resets
on process restart; a configured count avoids incomplete startup tables being
mistaken for complete ones. Legitimate changes to the bonded channel count may
require adjusting the configuration or restarting.

Transitions between emergency, 8-QAM and healthy observations restart the policy's
increase wait. Repeated stable 8-QAM observations do not restart it: upload can
increase within the cautious profile after `[adaptive].recovery_seconds` (default
180). The usual usage check applies, with the existing emergency-cap recovery
exemption. Stepped increases retain `[tiers].release_seconds` (default 180).

After degradation, the cautious adaptive profile remains until every expected
SC-QAM channel has been at least 16-QAM for `[docsis].healthy_hold_seconds`
(default 180). Renewed degradation, observation gaps or failed data reads restart
the healthy hold. This hold runs alongside upload recovery; restoring the normal
profile does not restart the upload-recovery timer again. Existing valid windows
are retained when only the profile or valid capacity changes. A modulation
emergency or data failure discards them, so adaptive recovery may need extra
time to collect a new usable window. `healthy_hold_seconds = 0` removes the
modulation stabilization hold but does not remove the adaptive recovery checks.

The former `degraded_upload_kbps` key has been removed. Older configs must delete
it and use the new profile keys above; config validation gives a migration error
instead of silently applying different behavior. The safeguard concerns DOCSIS
3.0 SC-QAM channels; OFDMA has different profiles and is not checked against
this 16-QAM threshold.
