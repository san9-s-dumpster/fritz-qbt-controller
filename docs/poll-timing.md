# Upstream publication timing

On 2026-10-09, a read-only 180-second experiment made 180 segment requests,
one per second, using a cached AVM SID. It contacted no qBittorrent endpoints.
There were no errors. The router reported a 60000 ms sample interval.
Mean request duration was 0.119 s; the slowest request, including initial
authentication, took 0.598 s.

| Sample timestamp (UTC) | First response carrying it | Publication bracket relative to minute boundary |
| --- | --- | --- |
| 19:04:00 | 19:04:00.743 | -0.361 s to +0.743 s |
| 19:05:00 | 19:05:00.744 | -0.361 s to +0.744 s |
| 19:06:00 | 19:06:00.753 | -0.361 s to +0.753 s |

Each bracket starts with the preceding request that still returned the older
sample and ends with receipt of the new sample. These observations locate
availability around the minute boundary; they do not prove an exact publication
instant. The selected upstream timestamp matched the minute boundary in these
three samples. Trailing nulls can make the selected sample older than the JSON's
`lastSampleTime` on other polls.

For this router, polling at second 5 is a useful initial setting:

```toml
[control]
poll_seconds = 60
poll_phase_seconds = 5
```

The controller still performs its first poll immediately. Subsequent successful
polls align to Unix-time 60-second boundaries plus 5 seconds. Errors retain the
existing backoff and AVM BlockTime behavior. Omit `poll_phase_seconds` to retain
the original start-to-start cadence. The user's existing config was not edited.

This should read a newly published sample about five seconds after availability
under the measured conditions. It cannot guarantee that latency across firmware
changes, router restarts, clock changes or request delays. A one-minute source
also cannot report every brief spike in utilization. More frequent reads between
publications return the same data. DOCSight's inspected collector uses ordinary
GET polling; no push subscription for this endpoint was found in that code.

Repeat the diagnostic after a router restart or firmware update:

```sh
python -m fritz_qbt.probe --config config.toml --duration 180 --interval 1 --output timing.local.json
```

The probe records numeric timing and utilization only, never raw responses or
credentials. It aborts on the first authentication/data/network error rather
than repeatedly trying credentials. Output must be a new file. A pending HTTP
request can finish after the requested duration. Detailed reports are ignored
by Git through `*.local.json`; the original experiment report is in `/tmp`.
