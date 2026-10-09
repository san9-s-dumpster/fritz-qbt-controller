"""Small cookie-preserving HTTP client; no redirects or environment proxies."""

import http.client
import json
import ssl
from http.cookiejar import CookieJar
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import (
    HTTPCookieProcessor, HTTPRedirectHandler, HTTPSHandler, ProxyHandler,
    Request, build_opener,
)

from .errors import ConfigError, HttpStatus, ProtocolError, TransportError

MAX_BODY = 4 * 1024 * 1024


def validate_url(value: object) -> str:
    if not isinstance(value, str):
        raise ConfigError("Endpoint URL must be a string")
    try:
        parts = urlsplit(value)
        port = parts.port
        valid = (
            parts.scheme in {"http", "https"} and parts.hostname
            and parts.username is None and parts.password is None
            and not parts.query and not parts.fragment
            and not any(c.isspace() or ord(c) < 32 for c in value)
            and (port is None or port > 0)
        )
    except ValueError:
        valid = False
    if not valid:
        raise ConfigError("Use an HTTP(S) endpoint URL without credentials, query or fragment")
    return value.rstrip("/")


class NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class HttpClient:
    def __init__(self, base_url: str, timeout: float = 10, ca_file: str | None = None):
        self.base_url = validate_url(base_url)
        self.timeout = timeout
        self.cookies = CookieJar()
        try:
            context = ssl.create_default_context(cafile=ca_file)
        except (OSError, ssl.SSLError):
            raise ConfigError("Unable to load the configured TLS certificate file") from None
        self.opener = build_opener(
            ProxyHandler({}), NoRedirects(), HTTPCookieProcessor(self.cookies),
            HTTPSHandler(context=context),
        )

    def has_cookie(self, name: str) -> bool:
        return any(cookie.name == name and not cookie.is_expired() for cookie in self.cookies)

    def request(self, path: str, *, method: str = "GET", query=None, form=None, headers=None) -> bytes:
        url = self.base_url + path
        if query:
            url += "?" + urlencode(query)
        body = urlencode(form).encode("utf-8") if form is not None else None
        request_headers = {"Accept": "application/json, text/xml, text/plain", **(headers or {})}
        if form is not None:
            request_headers["Content-Type"] = "application/x-www-form-urlencoded"
        req = Request(url, data=body, headers=request_headers, method=method)
        try:
            with self.opener.open(req, timeout=self.timeout) as response:
                data = response.read(MAX_BODY + 1)
        except HTTPError as exc:
            exc.close()
            raise HttpStatus(exc.code) from None
        except (URLError, OSError, http.client.HTTPException):
            # Exceptions can contain URLs, query parameters or server-supplied text.
            raise TransportError("Connection failed, timed out, or TLS verification failed") from None
        if len(data) > MAX_BODY:
            raise ProtocolError("Response exceeded size limit")
        return data


def parse_json(raw: bytes):
    try:
        return json.loads(raw)
    except (ValueError, UnicodeError, RecursionError):
        raise ProtocolError("Invalid JSON response") from None
