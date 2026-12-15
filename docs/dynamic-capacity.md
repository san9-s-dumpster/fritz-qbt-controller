# Dynamic DOCSIS upstream capacity

The controller reads the FRITZ!Box upstream channel table through the authenticated `page=docInfo` request to
`/data.lua`. It sums the gross rates of the DOCSIS 3.0 SC-QAM channels using the
formula from DOCSight.

```text
channel Mbit/s = symbol rate (ksymbol/s) × log2(QAM order) / 1000
```

At 5120 ksymbol/s per channel the contributions are as follows.

| Modulation | Mbit/s per channel |
| --- | ---: |
| 64-QAM | 30.72 |
| 32-QAM | 25.60 |
| 16-QAM | 20.48 |
| 8-QAM | 15.36 |
| 4-QAM / QPSK | 10.24 |

The reported symbol rate takes precedence over
`[docsis].default_symbol_rate_ksps`, which defaults to 5120 and is used when the
router omits the field. Set `expected_upstream_channels` to the known minimum
channel count to detect an incomplete table. With `0`, any nonempty table with
valid rates can supply the estimate. Unknown modulation or invalid symbol rates
in a channel make the estimate unavailable. OFDMA capacity is excluded because
the SC-QAM formula does not describe OFDMA profiles.

The controller uses the sum as the total capacity estimate and budgets up to
65% of it. Lower QAM reduces the sum automatically. If channel data is invalid,
unavailable or too old, the controller keeps the existing cap and follows its
normal retry schedule.

These rates are estimates from the current channel configuration. On a mixed
DOCSIS 3.0/3.1 connection, they describe the SC-QAM part of the upstream. The
router supplies neither the exact throughput corresponding to its segment
percentages nor a timestamp for its channel table.

## Upload calculation

Each new FRITZ!Box sample supplies the total upstream utilization and, when
available, the matching `own` share for this household. The controller assumes
the router sample covers the interval ending at its timestamp. It uses
qBittorrent session counters within that interval to estimate qBittorrent's
contribution. The credited rate is limited to the router's `own` share so
traffic from other devices on the connection still counts as background.

```text
capacity = estimated total upstream rate
observed traffic = capacity × router total utilization
qBittorrent credit = min(measured qBittorrent upload, capacity × router own utilization)
background traffic = observed traffic − qBittorrent credit
upload cap = min(own uplink speed, 0.65 × capacity − background traffic)
```

For an 80 Mbit/s estimate, 60% total utilization means about 48 Mbit/s of
observed traffic. If qBittorrent accounted for 8 Mbit/s, estimated background
traffic is 40 Mbit/s. Subtracting that from the 52 Mbit/s target leaves a
12 Mbit/s qBittorrent cap before rounding. Caps are rounded down to whole KiB/s.
If headroom is exhausted, the cap bottoms out at 1 KiB/s because qBittorrent
reads zero as unlimited.

At startup or when paired data is missing, qBittorrent earns zero credit and
all observed upload counts toward background. Counter snapshots are normally
taken every five seconds. Only bytes bracketing the interior of the router
interval count toward credit, and the full interval is used for the average.
The calculation uses the capacity estimate observed at the poll.

Two successive samples can lead straight to two different caps. The controller
checks freshness again before a live write and defers the update if the cap
changed since it was read. Dry-run proposals use the actual observed cap and
counter traffic. `--once` generally has too little counter history for credit.
