"""HTTP transport for REST sources: the only place that sends requests.

Responsibilities (and nothing else): the guarded network client, authentication, bounded retries with backoff,
response size and time limits, redirect rules, and mapping every failure to a category. Endpoint meaning, pagination
and record mapping live in ``rest.py`` / ``rest_pagination.py``.

Security boundaries:

- **One API host.** Every request, redirect and pagination link must stay on the configured host and port (no
  downgrade from https). Anything else is refused as ``blocked`` before a request is sent, so credentials are never
  forwarded to another host. Redirects are followed manually (at most ``max_redirects``) and only for GET.
- **Network policy.** Every connection passes the crawler's ``GuardedNetworkBackend`` (resolve, validate, pin the
  address; no proxies; no unix sockets), so private/link-local/loopback targets and DNS rebinding are refused
  unless the operator allowed a private network.
- **Credentials** are attached per request after the URL passed validation, never kept as client defaults, and
  never appear in errors (messages are built from categories, status codes and host/path without query).
- **Read-only by default.** GET only retries; POST (a declared read-only query) retries only after HTTP 429.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import email.utils
import json
import logging
import random
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import timezone
from typing import Annotated, Any, Literal
from urllib.parse import urlsplit

import httpcore
import httpx
from pydantic import Field, SecretStr, field_validator

from webmind.core.config import ConfigModel
from webmind.core.errors import ConnectorError
from webmind.ingestion.connectors.website import Resolver, guarded_http_client

log = logging.getLogger(__name__)

CATEGORIES = (
    "auth",  # 401/403, or the OAuth token endpoint refused the credentials
    "rate_limited",  # 429 (retries exhausted, or Retry-After beyond the configured cap)
    "server_error",  # 5xx
    "timeout",
    "connection",  # DNS, refused, reset, TLS
    "blocked",  # refused by the security policy (host, redirect, address)
    "invalid_response",  # not JSON, wrong content type, unexpected shape
    "limit_exceeded",  # response size, request budget, page/record limits
    "pagination_loop",
    "not_found",
    "client_error",  # other 4xx
)


class RestError(ConnectorError):
    """A categorized, credential-free failure of a REST source."""

    def __init__(self, category: str, message: str) -> None:
        super().__init__(f"[{category}] {message}")
        self.category = category


# ------------------------------------------------------------------------------------------------ authentication


class NoAuth(ConfigModel):
    type: Literal["none"] = "none"


class ApiKeyAuth(ConfigModel):
    type: Literal["api_key"]
    name: str = Field(pattern=r"^[A-Za-z][A-Za-z0-9_-]{0,63}$", description="Header or query parameter name")
    value: SecretStr
    location: Literal["header", "query"] = "header"


class BearerAuth(ConfigModel):
    type: Literal["bearer"]
    token: SecretStr


class BasicAuth(ConfigModel):
    type: Literal["basic"]
    username: str = Field(min_length=1, max_length=256)
    password: SecretStr


class OAuth2ClientCredentials(ConfigModel):
    """OAuth 2.0 client-credentials grant. Tokens live in memory only (never stored, logged or shown) and are
    requested only from ``token_url``, whose host must be the API host or listed in ``auth_hosts``."""

    type: Literal["oauth2_client_credentials"]
    token_url: str
    client_id: str = Field(min_length=1, max_length=256)
    client_secret: SecretStr
    scope: str | None = Field(default=None, max_length=512)
    client_auth: Literal["body", "basic"] = "body"

    @field_validator("token_url")
    @classmethod
    def _url(cls, v: str) -> str:
        u = urlsplit(v)
        if u.scheme not in ("http", "https") or not u.hostname or u.username or u.password or u.fragment:
            raise ValueError("token_url must be an http(s) URL without credentials or fragment")
        return v


RestAuth = Annotated[
    NoAuth | ApiKeyAuth | BearerAuth | BasicAuth | OAuth2ClientCredentials, Field(discriminator="type")
]


class RetryConfig(ConfigModel):
    max_retries: int = Field(default=3, ge=0, le=10)
    backoff_seconds: float = Field(default=0.5, ge=0.0, le=60.0, description="Base of the exponential backoff")
    max_backoff_seconds: float = Field(default=30.0, ge=0.0, le=300.0)
    max_retry_after_seconds: float = Field(
        default=60.0, ge=0.0, le=3600.0, description="A longer Retry-After fails the request instead of waiting"
    )


# ------------------------------------------------------------------------------------------------ transport

_JSON_TYPE = re.compile(r"^application/(?:[\w.+-]+\+)?json$|^text/json$", re.I)
_RETRYABLE_STATUS = {429, 500, 502, 503, 504}
_REDIRECTS = {301, 302, 303, 307, 308}


@dataclass
class Response:
    status: int
    headers: httpx.Headers
    data: Any
    url: str


@dataclass
class Counters:
    requests: int = 0
    retries: int = 0
    rate_limit_waits: int = 0
    waited_seconds: float = 0.0
    failures: dict[str, int] = field(default_factory=dict)
    last_status: int | None = None

    def snapshot(self) -> dict[str, Any]:
        return {
            "requests": self.requests,
            "retries": self.retries,
            "rate_limit_waits": self.rate_limit_waits,
            "waited_seconds": round(self.waited_seconds, 2),
            "failures": dict(self.failures),
            "last_status": self.last_status,
        }


def parse_retry_after(value: str | None, now: float | None = None) -> float | None:
    """Seconds from a Retry-After header (delta-seconds or HTTP-date); None when absent or invalid."""
    if not value:
        return None
    value = value.strip()
    if re.fullmatch(r"\d{1,9}", value):
        return float(value)
    try:
        when = email.utils.parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return max(0.0, when.timestamp() - (now if now is not None else time.time()))


def safe_url(url: str) -> str:
    """scheme://host/path without query, fragment or userinfo (query strings may carry API keys)."""
    u = urlsplit(url)
    host = u.hostname or "?"
    port = f":{u.port}" if u.port else ""
    return f"{u.scheme}://{host}{port}{u.path}"


class _QuerySecretFilter(logging.Filter):
    """httpx logs every request URL at INFO; strip query strings so API keys in URLs never reach logs."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:
            return True
        if "?" in message:
            record.msg = re.sub(r"\?[^\s\"']*", "?***", message)
            record.args = None
        return True


def _protect_http_logs() -> None:
    for name in ("httpx", "httpcore"):
        lg = logging.getLogger(name)
        if not any(isinstance(f, _QuerySecretFilter) for f in lg.filters):
            lg.addFilter(_QuerySecretFilter())


class RestTransport:
    """Sends requests for one source. Not an HTTP proxy: URLs are built from configuration and validated."""

    def __init__(
        self,
        *,
        base_url: str,
        auth: Any,
        headers: dict[str, str],
        user_agent: str,
        timeout_seconds: float,
        max_response_bytes: int,
        max_requests: int,
        max_redirects: int,
        retry: RetryConfig,
        allow_private: bool,
        token_hosts: set[str],
        request_delay_seconds: float = 0.0,
        resolver: Resolver | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        _protect_http_logs()
        u = urlsplit(base_url)
        self.scheme = u.scheme
        self.host = (u.hostname or "").lower()
        self.port = u.port or (443 if u.scheme == "https" else 80)
        self.auth = auth
        self.static_headers = {"User-Agent": user_agent, "Accept": "application/json", **headers}
        self.timeout = timeout_seconds
        self.max_bytes = max_response_bytes
        self.max_requests = max_requests
        self.max_redirects = max_redirects
        self.retry = retry
        self.token_hosts = {h.lower() for h in token_hosts}  # auth_hosts: any port; the API origin is implicit
        self.delay = request_delay_seconds
        self._sleep = sleep
        self._client = client or guarded_http_client(
            allow_private=allow_private, timeout=timeout_seconds, resolver=resolver
        )
        self._token: str | None = None
        self._token_expires = 0.0
        self._last_request = 0.0
        self.counters = Counters()

    # -- secrets known at runtime (for redaction) -----------------------------------------------------
    def runtime_secrets(self) -> list[str]:
        return [self._token] if self._token else []

    # -- url policy ---------------------------------------------------------------------------------
    def check_url(self, url: str, *, api: bool = True) -> None:
        """Refuse any URL that is not on the API host (or, for the token endpoint, an allowed auth host)."""
        u = urlsplit(url)
        if u.scheme not in ("http", "https") or not u.hostname:
            raise RestError("blocked", f"not an http(s) URL: {safe_url(url)}")
        if u.username or u.password:
            raise RestError("blocked", "URLs with credentials are not allowed")
        host = u.hostname.lower()
        port = u.port or (443 if u.scheme == "https" else 80)
        if api:
            if host != self.host or port != self.port:
                raise RestError("blocked", f"{host}:{port} is not the API host {self.host}:{self.port}")
        elif host not in self.token_hosts and (host, port) != (self.host, self.port):
            raise RestError("blocked", f"token endpoint {host}:{port} is not the API origin or an auth_hosts host")
        if self.scheme == "https" and u.scheme != "https":
            raise RestError("blocked", "downgrade from https to http is not allowed")

    # -- requests -----------------------------------------------------------------------------------
    async def request_json(
        self,
        method: str,
        url: str,
        *,
        params: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
    ) -> Response:
        """One logical request: retries, auth refresh and categorization. Raises :class:`RestError`."""
        self.check_url(url)
        refreshed = False
        attempt = 0
        while True:
            try:
                return await self._attempt(method, url, params, body)
            except RestError as exc:
                self.counters.failures[exc.category] = self.counters.failures.get(exc.category, 0) + 1
                if exc.category == "auth" and not refreshed and isinstance(self.auth, OAuth2ClientCredentials):
                    if getattr(exc, "status", None) == 401 and self._token is not None:
                        refreshed = True  # the token may have been revoked/expired early: one fresh token, once
                        self._token = None
                        continue
                if not self._retryable(exc, method) or attempt >= self.retry.max_retries:
                    raise
                delay = self._delay(exc, attempt)
                if delay is None:
                    raise RestError(
                        exc.category, f"{exc.args[0].split('] ', 1)[-1]}; Retry-After exceeds the configured limit"
                    ) from None
                attempt += 1
                self.counters.retries += 1
                if exc.category == "rate_limited":
                    self.counters.rate_limit_waits += 1
                self.counters.waited_seconds += delay
                await self._sleep(delay)

    @staticmethod
    def _retryable(exc: RestError, method: str) -> bool:
        if exc.category == "rate_limited":
            return True  # the server rejected the request unprocessed: safe for any method
        if method != "GET":
            return False
        return exc.category in ("server_error", "timeout", "connection") and getattr(exc, "retryable", True)

    def _delay(self, exc: RestError, attempt: int) -> float | None:
        retry_after = getattr(exc, "retry_after", None)
        if retry_after is not None:
            return None if retry_after > self.retry.max_retry_after_seconds else retry_after
        base = min(self.retry.max_backoff_seconds, self.retry.backoff_seconds * (2**attempt))
        return base * (0.5 + random.random() / 2)  # noqa: S311 - jitter, not security

    async def _attempt(self, method: str, url: str, params: dict[str, Any] | None, body: dict[str, Any] | None):
        if self.counters.requests >= self.max_requests:
            raise RestError("limit_exceeded", f"more than {self.max_requests} requests in one sync")
        if self.delay:
            wait = self.delay - (time.monotonic() - self._last_request)
            if wait > 0:
                await self._sleep(wait)
        self.counters.requests += 1
        self._last_request = time.monotonic()
        try:
            return await asyncio.wait_for(self._send(method, url, params, body), self.timeout)  # 3.10-compatible
        except asyncio.TimeoutError:
            raise RestError("timeout", f"no complete response within {self.timeout:g}s from {safe_url(url)}") from None

    async def _send(self, method: str, url: str, params: dict[str, Any] | None, body: dict[str, Any] | None):
        current = url
        for hop in range(self.max_redirects + 1):
            self.check_url(current)
            request_url, headers = await self._prepare(current, params if hop == 0 else None)
            try:
                async with self._client.stream(
                    method,
                    request_url,
                    headers=headers,
                    json=body if body is not None and method == "POST" else None,
                    follow_redirects=False,
                ) as r:
                    self.counters.last_status = r.status_code
                    location = r.headers.get("location")
                    if r.status_code in _REDIRECTS and location:
                        if method != "GET":
                            raise RestError("blocked", "redirects are only followed for GET requests")
                        current = str(httpx.URL(current).join(location))
                        continue
                    return await self._read(r, current)
            except (httpx.TimeoutException, httpcore.TimeoutException):
                raise RestError("timeout", f"timed out talking to {safe_url(current)}") from None
            except (httpx.HTTPError, httpcore.ConnectError, OSError) as exc:
                # Built from the exception *type* and, for the network guard, its own message (host and address).
                text = str(exc) if "blocked:" in str(exc) else type(exc).__name__
                category = "blocked" if "blocked:" in text else "connection"
                err = RestError(category, f"{text} ({safe_url(current)})")
                err.retryable = category == "connection"  # type: ignore[attr-defined]
                raise err from None
        raise RestError("blocked", f"more than {self.max_redirects} redirects")

    async def _prepare(self, url: str, params: dict[str, Any] | None) -> tuple[httpx.URL, dict[str, str]]:
        headers = dict(self.static_headers)
        target = httpx.URL(url)
        if params:
            target = target.copy_merge_params({k: str(v) for k, v in params.items()})
        auth = self.auth
        if isinstance(auth, ApiKeyAuth):
            if auth.location == "header":
                headers[auth.name] = auth.value.get_secret_value()
            else:
                target = target.copy_merge_params({auth.name: auth.value.get_secret_value()})
        elif isinstance(auth, BearerAuth):
            headers["Authorization"] = f"Bearer {auth.token.get_secret_value()}"
        elif isinstance(auth, BasicAuth):
            raw = f"{auth.username}:{auth.password.get_secret_value()}".encode()
            headers["Authorization"] = "Basic " + base64.b64encode(raw).decode()
        elif isinstance(auth, OAuth2ClientCredentials):
            headers["Authorization"] = f"Bearer {await self.access_token()}"
        return target, headers

    async def _read(self, r: httpx.Response, url: str) -> Response:
        status = r.status_code
        if status in (401, 403):
            err = RestError("auth", f"the API rejected the credentials (HTTP {status}) at {safe_url(url)}")
            err.status = status  # type: ignore[attr-defined]
            raise err
        if status == 404:
            raise RestError("not_found", f"HTTP 404 at {safe_url(url)}")
        if status in _RETRYABLE_STATUS:
            retry_after = parse_retry_after(r.headers.get("retry-after"))
            category = "rate_limited" if status == 429 else "server_error"
            err = RestError(category, f"HTTP {status} from {safe_url(url)}")
            err.retry_after = retry_after  # type: ignore[attr-defined]
            raise err
        if status >= 500:
            err = RestError("server_error", f"HTTP {status} from {safe_url(url)}")
            err.retryable = False  # type: ignore[attr-defined]
            raise err
        if status >= 400 or status < 200 or status >= 300:
            raise RestError("client_error", f"HTTP {status} from {safe_url(url)}")
        declared = r.headers.get("content-length")
        if declared and declared.isdigit() and int(declared) > self.max_bytes:
            raise RestError("limit_exceeded", f"response larger than {self.max_bytes} bytes")
        ctype = r.headers.get("content-type", "").split(";")[0].strip()
        if not _JSON_TYPE.match(ctype):
            raise RestError("invalid_response", f"expected a JSON response, got '{ctype[:60] or 'no content type'}'")
        chunks: list[bytes] = []
        total = 0
        async for chunk in r.aiter_bytes():
            total += len(chunk)
            if total > self.max_bytes:
                raise RestError("limit_exceeded", f"response larger than {self.max_bytes} bytes")
            chunks.append(chunk)
        try:
            data = json.loads(b"".join(chunks))
        except (ValueError, RecursionError):
            raise RestError("invalid_response", f"the response from {safe_url(url)} is not valid JSON") from None
        return Response(status, r.headers, data, url)

    # -- OAuth2 -------------------------------------------------------------------------------------
    async def access_token(self) -> str:
        auth = self.auth
        assert isinstance(auth, OAuth2ClientCredentials)
        if self._token and time.monotonic() < self._token_expires:
            return self._token
        self.check_url(auth.token_url, api=False)
        form = {"grant_type": "client_credentials"}
        headers = {"Accept": "application/json", "User-Agent": self.static_headers["User-Agent"]}
        if auth.scope:
            form["scope"] = auth.scope
        if auth.client_auth == "basic":
            raw = f"{auth.client_id}:{auth.client_secret.get_secret_value()}".encode()
            headers["Authorization"] = "Basic " + base64.b64encode(raw).decode()
        else:
            form["client_id"] = auth.client_id
            form["client_secret"] = auth.client_secret.get_secret_value()
        self.counters.requests += 1
        try:
            async with self._client.stream("POST", auth.token_url, data=form, headers=headers) as r:
                if r.status_code != 200:
                    raise RestError("auth", f"the token endpoint refused the credentials (HTTP {r.status_code})")
                body = bytearray()
                async for chunk in r.aiter_bytes():
                    body.extend(chunk)
                    if len(body) > 64_000:
                        raise RestError("invalid_response", "token response too large")
        except RestError:
            raise
        except (httpx.TimeoutException, httpcore.TimeoutException):
            raise RestError("timeout", "the token endpoint timed out") from None
        except (httpx.HTTPError, httpcore.ConnectError, OSError) as exc:
            text = str(exc) if "blocked:" in str(exc) else type(exc).__name__
            raise RestError("blocked" if "blocked:" in text else "connection", f"token endpoint: {text}") from None
        try:
            payload = json.loads(bytes(body))
            token = payload["access_token"]
            if not isinstance(token, str) or not token:
                raise ValueError
            kind = str(payload.get("token_type", "bearer")).lower()
            expires = float(payload.get("expires_in", 300))
        except (ValueError, KeyError, TypeError):
            raise RestError("invalid_response", "the token endpoint returned no usable access_token") from None
        if kind != "bearer":
            raise RestError("invalid_response", f"unsupported token type '{kind[:20]}'")
        self._token = token
        self._token_expires = time.monotonic() + max(5.0, min(expires, 3600.0) - 30.0)
        return token

    async def aclose(self) -> None:
        with contextlib.suppress(Exception):
            await self._client.aclose()
