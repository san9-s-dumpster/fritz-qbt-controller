# Router interface inspection

DOCSight is credited in [CREDITS.md](../CREDITS.md) as the implementation reference
for this interface. The controller uses a separate client; no upstream files are bundled.

Inspected DOCSight **main** on 2026-10-09, directly from these source files:

- [app/fritzbox.py](https://github.com/itsDNNS/docsight/blob/main/app/fritzbox.py)
- [app/collectors/segment_utilization.py](https://github.com/itsDNNS/docsight/blob/main/app/collectors/segment_utilization.py)

The initial inspection was source-level confirmation. A subsequent authenticated
read-only check on the local router confirmed login and fresh segment data.
Links track main; no specific commit or installed DOCSight version is claimed.

DOCSight requests `login_sid.lua?version=2&username=…`, handles a `2$` challenge
with two rounds of PBKDF2-HMAC-SHA256, and falls back to MD5 over UTF-16LE.
It submits a challenge response and rejects the all-zero SID. Its collector
logs in on each 300-second poll, then requests `/api/v0/monitor/segment/0`
with `Authorization: AVM-SID <sid>`.

The collector reads `data` entries with `type` equal to `own` and `total`.
Their `upstream` and `downstream` arrays contain percentages or nulls.
Arrays run oldest to newest. `lastSampleTime` is interpreted as Unix seconds;
`sampleInterval` is milliseconds (DOCSight defaults it to 60000). For index i
in an N-element array, it derives:

```text
timestamp_seconds = lastSampleTime - (N - 1 - i) * sampleInterval / 1000
```

Timing fields are required; the last non-null total upstream sample retains its
own derived timestamp. The optional `own.upstream` reading is selected at that
**same index**, never independently by its latest non-null value. Missing,
ambiguous, mismatched, non-finite or out-of-range own data is unavailable, while
a valid total reading remains usable for the upload calculation.

If the total upstream and downstream arrays have different lengths, the client
waits one second and retries the segment GET once with a fresh response. It logs
`Segment series lengths do not match; retrying once in 1s`. Both responses must
pass the same validation; persistent mismatch follows the normal failed-poll
backoff and preserves the cap. A successful retry stays within the current poll
and preserves upload history. Other invalid data and connection
errors do not receive this extra retry, and SID renewal remains limited to once
per read. No qBittorrent setting commands are retried.

Neither this collector nor the observed publication timing establishes the
router's averaging-window boundaries. A timestamp at a minute boundary does
not prove that it represents the preceding minute's average. Treat any such
interpretation as an explicit hypothesis pending measurement.

## Independent authentication reference

[AVM's Session-ID technical note](https://fritz.support/resources/HTTP_Session-ID_DE.pdf)
documents POST login, `BlockTime` in seconds, invalid zero SIDs, session reuse,
and the legacy replacement of password characters above Unicode 255 with `.`.
This controller follows those rules, submits the response in a POST body,
caches its SID, and renews once on a 401/403. It never logs SIDs, challenge
responses, passwords, raw XML/JSON, cookies, or full HTTP errors.

The endpoint belongs to the web interface. AVM gives no compatibility guarantee
for that interface. Firmware/provider variants still need a local dry-run check.

## Synthetic shape example

This example is constructed from the collector's expected schema, **not captured
from a router**. The timestamps are fixed for reproducible tests; this data is stale
when replayed outside its example time.

```json
{
  "lastSampleTime": 1791547200,
  "sampleInterval": 60000,
  "data": [
    {"type": "own", "downstream": [2, 2, 2], "upstream": [1, 1, 1]},
    {"type": "total", "downstream": [20, 20, 20], "upstream": [61, 62, null]}
  ]
}
```

Selected utilization: 62%; selected timestamp: 1791547140, **60 seconds before**
`lastSampleTime`. A low or high value is usable only if that selected timestamp
passes freshness checks. There is no rescaling from 0–1 or 0–255.

## qBittorrent interface

The controller reads `up_info_data` from GET `/api/v2/transfer/info`. It uses
counter differences from requests inside the router sample interval to estimate
qBittorrent's contribution. Counter decreases, long observation gaps, failed
reads and host clock corrections invalidate the history.

The Web API uses POST `/api/v2/auth/login` with a matching Referer and a session
cookie. The local qBittorrent 5.2.4 returned an empty success body with
`QBT_SID_8080`. Older `Ok.` responses with `SID` cookies are also supported.
A successful login requires a non-empty, unexpired cookie.
[qBittorrent Web API documentation](https://github.com/qbittorrent/qBittorrent/wiki/WebUI-API-%28qBittorrent-5.0%29)

GET `/api/v2/transfer/speedLimitsMode` checks that the normal profile is active.
GET `/api/v2/transfer/uploadLimit` reads its current cap. The only settings
write is POST `/api/v2/transfer/setUploadLimit` with a whole KiB/s rate expressed
in bytes per second. The controller reads the cap and mode back to verify the
write and waits for the next poll if the HTTP outcome is uncertain.
