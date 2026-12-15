"""Authenticated Web API, session renewal and verified upload-cap changes."""

import re

from .errors import AuthenticationError, HttpStatus, ProtocolError
from .http import parse_json


class QBittorrent:
    def __init__(self, http, username: str, password: str):
        self.http = http
        self.username = username
        self._password = password
        self._authenticated = False
        self._headers = {"Referer": http.base_url + "/"}

    def reset_session(self):
        self._authenticated = False
        self.http.cookies.clear()

    def login(self):
        self.reset_session()
        result = self.http.request(
            "/api/v2/auth/login", method="POST", headers=self._headers,
            form={"username": self.username, "password": self._password},
        )
        # Older Web APIs return Ok./SID; qBittorrent 5.2 uses an empty success
        # response and QBT_SID_<server port>, including behind reverse proxies.
        if result.strip() not in {b"Ok.", b""}:
            raise AuthenticationError("qBittorrent login rejected")
        has_session = any(
            (cookie.name == "SID" or re.fullmatch(r"QBT_SID_[0-9]+", cookie.name))
            and cookie.value and not cookie.is_expired()
            for cookie in self.http.cookies
        )
        if not has_session:
            raise AuthenticationError("qBittorrent login did not return a valid session cookie")
        self._authenticated = True

    def _request(self, path, *, method="GET", form=None):
        if not self._authenticated:
            self.login()
        try:
            return self.http.request(path, method=method, form=form, headers=self._headers)
        except HttpStatus as exc:
            if exc.status in {401, 403}:
                self._authenticated = False
                if method == "GET":
                    self.login()
                    try:
                        return self.http.request(path, headers=self._headers)
                    except HttpStatus as retry:
                        if retry.status in {401, 403}:
                            self._authenticated = False
                            raise AuthenticationError("qBittorrent access denied after login") from None
                        raise
            # A mutation is never retried within a poll, even after session expiry.
            raise

    def get_mode(self) -> bool:
        result = self._request("/api/v2/transfer/speedLimitsMode").strip()
        if result not in {b"0", b"1"}:
            raise ProtocolError("Invalid qBittorrent speed-limits mode")
        return result == b"1"

    def get_upload_limit(self) -> int:
        result = self._request("/api/v2/transfer/uploadLimit").strip()
        if not re.fullmatch(rb"-?[0-9]{1,10}", result):
            raise ProtocolError("Invalid qBittorrent upload limit")
        limit = int(result)
        if not -1 <= limit <= 2_147_483_647:
            raise ProtocolError("Invalid qBittorrent upload limit")
        return max(0, limit)

    def get_uploaded_bytes(self) -> int:
        body = parse_json(self._request("/api/v2/transfer/info"))
        uploaded = body.get("up_info_data") if isinstance(body, dict) else None
        if isinstance(uploaded, bool) or not isinstance(uploaded, int) or uploaded < 0:
            raise ProtocolError("Invalid qBittorrent upload counter")
        return uploaded

    def ensure_upload_limit(self, desired: int, *, before_write=None) -> int:
        """Edit the normal upload profile only; never toggle modes or set unlimited."""
        if isinstance(desired, bool) or not isinstance(desired, int) or not 1024 <= desired <= 2_147_483_647 or desired % 1024:
            raise ProtocolError("Upload cap must be a positive whole KiB/s value")
        current = self.get_upload_limit()
        if current == desired:
            return current
        if self.get_mode():
            raise ProtocolError("Upload control requires normal mode; select it manually before activation")
        if before_write is not None and not before_write(current):
            return current
        self._request("/api/v2/transfer/setUploadLimit", method="POST", form={"limit": desired})
        confirmed = self.get_upload_limit()
        if self.get_mode() or confirmed != desired:
            raise ProtocolError("Upload cap change could not be verified; will re-read next poll")
        return confirmed
