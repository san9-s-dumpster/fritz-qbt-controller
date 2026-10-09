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
degraded_upload_kbps = 300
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
label using this formula. The log states the excluded channel count and labels
the model as SC-QAM only. On a mixed DOCSIS 3.0/3.1 connection this is a partial
estimate. The default 0.80 adjustment is conservative policy, not measured
protocol overhead. Modulation/symbol rate observations do not establish the
denominator used by AVM's segment utilization percentages or all capacity
available to other modems on the node. The model therefore does not promise
exact usable bandwidth or guarantee that node load remains below 80%.

## Recovery and failures

Every changed capacity resets upload-counter history and policy recovery. A
window measured using the previous capacity cannot immediately grant own-upload
credit using the new denominator. This can delay increases when modulation
changes frequently; reductions remain immediate.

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

| Worst observed SC-QAM state | Upload upper bound |
| --- | --- |
| All expected channels ≥16-QAM | Normal utilization policy |
| At least one 8-QAM, all others ≥8-QAM | `[docsis].degraded_upload_kbps`, default 300 decimal KB/s |
| At least one 4-QAM/QPSK or BPSK | `[tiers].emergency_upload_kbps`, default 10 decimal KB/s |
| Missing, incomplete or unknown channel health | Emergency cap |

300 KB/s is a conservative policy choice (2.4 Mbit/s), not a measured capacity
of an 8-QAM channel. The ceiling is combined with utilization/headroom control;
it does not raise a stricter cap or override a total-utilization emergency.
qBittorrent stores whole KiB/s, so 300 KB/s rounds down to 292 KiB/s and 10 KB/s
to 9 KiB/s. Recovery rules apply before increasing an already lower cap. The
controller never changes download limits or switches to the alternative profile.
As with other numeric upload control, qBittorrent must be in normal mode.

The 4-QAM emergency takes priority over utilization and counter windows. Fresh
8-QAM also tightens upload to its ceiling even when segment utilization is
unavailable, stale or repeating. With unavailable utilization this fallback only
reduces the observed cap; the poll still reports failure and uses error backoff.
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

Every improvement in guard level (emergency→8-QAM ceiling or ceiling→healthy)
restarts the normal policy's increase wait. Stepped increases use
`[tiers].release_seconds` (default 180). Adaptive increases use
`[adaptive].recovery_seconds` (default 180), then ramp gradually. Existing valid
counter windows are retained for an 8-QAM ceiling; an emergency, data failure or
changed capacity discards them, so adaptive recovery also needs a new usable
window. Reductions apply immediately at the next poll. There is no second,
modulation-specific hold timer. Renewed degradation or a missing channel reading
clears recovery again. The safeguard concerns DOCSIS
3.0 SC-QAM channels; OFDMA has different profiles and is not checked against
this 16-QAM threshold.
