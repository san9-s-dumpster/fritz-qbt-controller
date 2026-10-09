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
a valid total reading remains usable by the existing control strategies.

If the total upstream and downstream arrays have different lengths, the client
waits one second and retries the segment GET once with a fresh response. It logs
`Segment series lengths do not match; retrying once in 1s`. Both responses must
pass the same validation; persistent mismatch follows the normal failed-poll
backoff and preserves the cap. A successful retry stays within the current poll
and does not clear upload history or recovery. Other invalid data and connection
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

The official documentation also describes GET `/api/v2/transfer/info`:
`up_info_data` is uploaded bytes in the current session and `up_info_speed` is
instantaneous bytes per second. The controller can collect the session counter
without changing settings. Window measurements count only differences between
requests wholly inside the selected window, divide by its full duration, and
exclude uncertain boundary bytes. Counter decreases, long observation gaps,
failed reads and host clock corrections invalidate the history. Instantaneous
speed and a configured upload cap are not credited as uploaded bytes.

[Official Web API documentation](https://github.com/qbittorrent/qBittorrent/wiki/WebUI-API-%28qBittorrent-5.0%29)
specifies POST `/api/v2/auth/login`, the SID session cookie, a matching Referer,
GET `/api/v2/transfer/speedLimitsMode` (0/1), and POST
`/api/v2/transfer/toggleSpeedLimitsMode`.
[Current authentication source](https://github.com/qbittorrent/qBittorrent/blob/master/src/webui/webapplication.cpp)
uses cookies named `QBT_SID_<server port>`. On the local qBittorrent 5.2.4
(Web API 2.15.1), successful login returned an empty body and `QBT_SID_8080`;
an authenticated mode read then succeeded. The controller supports both this
format and older `Ok.`/`SID` responses, while requiring a non-empty, unexpired
session cookie. Empty responses alone do not count as authentication success.
[Current source](https://github.com/qbittorrent/qBittorrent/blob/master/src/webui/api/transfercontroller.cpp)
also implements POST `setSpeedLimitsMode` with `mode=0` or `mode=1`. The controller
tries that explicit setter; on 404/405 it re-reads and uses the older toggle.
Both paths read the resulting mode for verification. Network errors do not cause
an immediate mutation retry. The next poll first reads the current mode.

Regression tests cover both login formats using simulated servers, including
empty 200/204 responses, cookie reuse, and expired or missing cookies. An
authenticated dry-run on the local router and qBittorrent also succeeded.
Actual mode changes have only been tested against simulated servers; no local
qBittorrent preferences or speed modes were changed during these checks.
