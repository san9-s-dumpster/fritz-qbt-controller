"""AVM SID login and timestamp-aware total upstream segment parsing.

Protocol reference: DOCSight, https://github.com/itsDNNS/docsight.
See CREDITS.md and docs/router-interface.md for source attribution.
"""

import hashlib
import logging
import math
import re
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass

from .errors import AuthenticationError, HttpStatus, LoginBlocked, ProtocolError, SegmentSeriesMismatch
from .http import parse_json
from .docsis import parse_upstream_channels

ZERO_SID = "0000000000000000"
SEGMENT_PATH = "/api/v0/monitor/segment/0"
log = logging.getLogger("fritz_qbt")


def challenge_response(challenge: str, password: str) -> str:
    if challenge.startswith("2$"):
        try:
            version, count1, salt1, count2, salt2 = challenge.split("$")
            rounds = (int(count1), int(count2))
            if any(not 1 <= n <= 10_000_000 for n in rounds):
                raise ValueError
            salts = (bytes.fromhex(salt1), bytes.fromhex(salt2))
            if any(not s or len(s) > 1024 for s in salts):
                raise ValueError
            first = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salts[0], rounds[0])
            second = hashlib.pbkdf2_hmac("sha256", first, salts[1], rounds[1])
        except (ValueError, OverflowError, UnicodeError):
            raise ProtocolError("Invalid AVM PBKDF2 challenge") from None
        return salt2 + "$" + second.hex()
    if not re.fullmatch(r"[0-9a-zA-Z]{8,64}", challenge):
        raise ProtocolError("Invalid AVM legacy challenge")
    # AVM's legacy algorithm replaces password code points above 255 with '.'.
    legacy_password = "".join(c if ord(c) <= 255 else "." for c in password)
    value = (challenge + "-" + legacy_password).encode("utf-16-le")
    return challenge + "-" + hashlib.md5(value, usedforsecurity=False).hexdigest()


def _xml(raw: bytes):
    try:
        root = ET.fromstring(raw)
    except ET.ParseError:
        raise ProtocolError("Invalid AVM login XML") from None
    if root.tag != "SessionInfo":
        raise ProtocolError("Missing AVM SessionInfo")
    return root


def _finite(value, name: str, *, positive=False) -> float:
    if (
        isinstance(value, bool) or not isinstance(value, (int, float))
        or not math.isfinite(value) or (positive and value <= 0)
    ):
        raise ProtocolError(f"Invalid segment field: {name}")
    return float(value)


@dataclass(frozen=True)
class Sample:
    timestamp: float
    upstream_percent: float
    own_upstream_percent: float | None = None
    sample_interval_seconds: float = 60


def _own_at(body, index, length, total):
    """Optional own data must match the total index; never seek another non-null."""
    own = [item for item in body["data"] if isinstance(item, dict) and item.get("type") == "own"]
    if len(own) != 1:
        return None
    values = own[0].get("upstream")
    if not isinstance(values, list) or len(values) != length:
        return None
    value = values[index]
    if (isinstance(value, bool) or not isinstance(value, (int, float))
            or not math.isfinite(value) or not 0 <= value <= total):
        return None
    return float(value)


def parse_segment(body) -> Sample:
    if not isinstance(body, dict) or not isinstance(body.get("data"), list):
        raise ProtocolError("Segment response must contain a data array")
    last = _finite(body.get("lastSampleTime"), "lastSampleTime", positive=True)
    interval = _finite(body.get("sampleInterval"), "sampleInterval", positive=True) / 1000
    totals = [item for item in body["data"] if isinstance(item, dict) and item.get("type") == "total"]
    if len(totals) != 1:
        raise ProtocolError("Segment response must contain one total series")
    upstream = totals[0].get("upstream")
    downstream = totals[0].get("downstream")
    if not isinstance(upstream, list) or not upstream:
        raise ProtocolError("Missing total upstream samples")
    if not isinstance(downstream, list):
        raise ProtocolError("Missing total downstream samples")
    if len(upstream) != len(downstream):
        raise SegmentSeriesMismatch("Segment series lengths do not match")
    for index in range(len(upstream) - 1, -1, -1):
        if upstream[index] is None:
            continue
        value = _finite(upstream[index], "total.upstream")
        if not 0 <= value <= 100:
            raise ProtocolError("Upstream utilization must be between 0 and 100 percent")
        timestamp = last - (len(upstream) - 1 - index) * interval
        if timestamp <= 0:
            raise ProtocolError("Invalid upstream sample timestamp")
        return Sample(timestamp, value, _own_at(body, index, len(upstream), value), interval)
    raise ProtocolError("No usable total upstream sample")


class FritzBox:
    def __init__(self, http, username: str, password: str, monotonic=time.monotonic, *, sleep=time.sleep):
        self.http = http
        self.username = username
        self._password = password
        self._sid = None
        self._monotonic = monotonic
        self._sleep = sleep
        self._blocked_until = 0.0

    def reset_session(self):
        """Require a fresh SID on the next read, preserving any AVM BlockTime."""
        self._sid = None
        self.http.cookies.clear()

    def login(self):
        remaining = self._blocked_until - self._monotonic()
        if remaining > 0:
            raise LoginBlocked(math.ceil(remaining))
        root = _xml(self.http.request(
            "/login_sid.lua", query={"version": 2, "username": self.username},
        ))
        try:
            block = int(root.findtext("BlockTime", "0"))
            if block < 0:
                raise ValueError
        except ValueError:
            raise ProtocolError("Invalid AVM BlockTime") from None
        if block:
            self._blocked_until = self._monotonic() + block
            raise LoginBlocked(block)
        response = challenge_response(root.findtext("Challenge", ""), self._password)
        # POST keeps the challenge response out of access-log query strings.
        result = _xml(self.http.request(
            "/login_sid.lua", method="POST", query={"version": 2},
            form={"username": self.username, "response": response},
        ))
        sid = result.findtext("SID", "")
        if not re.fullmatch(r"[0-9a-fA-F]{16}", sid) or sid == ZERO_SID:
            raise AuthenticationError("FRITZ!Box login rejected; check credentials and permissions")
        self._sid = sid

    def read_sample(self) -> Sample:
        if self._sid is None:
            self.login()
        renewed = retried_series = False
        while True:
            try:
                raw = self.http.request(SEGMENT_PATH, headers={"Authorization": "AVM-SID " + self._sid})
            except HttpStatus as exc:
                if exc.status not in {401, 403}:
                    raise
                self._sid = None
                if renewed:
                    raise AuthenticationError("FRITZ!Box segment access denied after login") from None
                self.login()
                renewed = True
                continue
            try:
                return parse_segment(parse_json(raw))
            except SegmentSeriesMismatch:
                if retried_series:
                    raise
                retried_series = True
                log.warning("Segment series lengths do not match; retrying once in 1s")
                self._sleep(1)

    def read_channels(self, default_symbol_rate_ksps=5120):
        """Read docInfo via POST; this queries the UI and changes no router setting."""
        for attempt in range(2):
            if self._sid is None:
                self.login()
            try:
                raw = self.http.request("/data.lua", method="POST", form={
                    "xhr": 1, "sid": self._sid, "lang": "de", "page": "docInfo",
                    "xhrId": "all", "no_sidrenew": "",
                })
            except HttpStatus as exc:
                if exc.status not in {401, 403}:
                    raise
                self._sid = None
                if attempt:
                    raise AuthenticationError("FRITZ!Box channel access denied after login") from None
                continue
            try:
                body = parse_json(raw)
            except ProtocolError:
                # Treat a returned login HTML page like a login JSON response.
                # This POST is a read-only query, so renew/retry it once.
                if raw.lstrip().startswith(b"<") and b"login" in raw.lower():
                    body = {"pid": "login"}
                else:
                    raise
            if isinstance(body, dict) and (body.get("pid") == "login" or body.get("sid") == ZERO_SID):
                self._sid = None
                if attempt:
                    raise AuthenticationError("FRITZ!Box channel access denied after login")
                continue
            return parse_upstream_channels(body, default_symbol_rate_ksps)
