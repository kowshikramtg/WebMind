"""A small, safe JSON-over-HTTP client for connectors (read-only GET).

Connectors that talk to an HTTP API should use this instead of hand-rolled ``httpx`` code. It gives every plugin the
same protections as WebMind's own REST connector, without the plugin author having to get them right:

- requests only go to the configured ``base_url`` origin: ``get(path)`` takes a *path*, never a URL, so provider data
  cannot steer a request elsewhere (a pagination "next" link must be turned into a cursor or a validated path);
- connections use the crawler's address guard (private, loopback and link-local addresses are refused unless the
  operator allows them; DNS answers are validated and pinned), proxies are ignored and redirects are **not** followed;
- every HTTP status is mapped to an SDK error category (:mod:`webmind.connector_sdk.errors`), 429/5xx/timeouts are
  retried with bounded backoff and ``Retry-After`` is honoured, authentication failures are never retried;
- responses are size-limited, must be JSON, and a request budget bounds one sync;
- error messages contain the category, the status and ``scheme://host/path`` only: never the query string, headers or
  body, so credentials cannot leak through errors or logs (httpx's own INFO request log is stripped of queries too).

Credentials go in ``headers`` (``{"Authorization": "Bearer ..."}``, ``{"X-Api-Key": ...}``) and are only ever sent to
the base URL's origin.
"""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Awaitable, Callable, Mapping
from typing import Any
from urllib.parse import urlsplit

import httpx

from webmind.connector_sdk.errors import (
    AuthError,
    ClassifiedError,
    InvalidResponse,
    PermanentError,
    RateLimited,
    TransientError,
)
from webmind.connector_sdk.retry import RetryPolicy, retry_async
from webmind.ingestion.connectors.rest_transport import _protect_http_logs, parse_retry_after, safe_url
from webmind.ingestion.connectors.website import Resolver, guarded_http_client
from webmind.version import __version__

_PATH = re.compile(r"^/(?:[A-Za-z0-9._~!$&'()*+,;=:@%-]+(?:/[A-Za-z0-9._~!$&'()*+,;=:@%-]*)*)?$")


class JsonApi:
    def __init__(
        self,
        base_url: str,
        *,
        headers: Mapping[str, str] | None = None,
        allow_private_network: bool = False,
        timeout_seconds: float = 20.0,
        max_response_bytes: int = 5_000_000,
        retry: RetryPolicy | None = None,
        max_requests: int = 10_000,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        resolver: Resolver | None = None,
    ) -> None:
        parts = urlsplit(base_url)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise ValueError("base_url must be an http(s) URL")
        if parts.username or parts.password or parts.query or parts.fragment:
            raise ValueError("base_url must not contain credentials, a query or a fragment")
        _protect_http_logs()
        self.base_url = base_url.rstrip("/")
        self._headers = {
            "Accept": "application/json",
            "User-Agent": f"WebMind-Connector/{__version__}",
            **(headers or {}),
        }
        self._allow_private = allow_private_network
        self._timeout = timeout_seconds
        self._max_bytes = max_response_bytes
        self._retry = retry or RetryPolicy()
        self._max_requests = max_requests
        self._sleep = sleep
        self._resolver = resolver
        self._client: httpx.AsyncClient | None = None
        self.requests = 0
        self.retries = 0
        self.failures: dict[str, int] = {}

    def snapshot(self) -> dict[str, Any]:
        """Credential-free counters for ``Connector.diagnostics()``."""
        return {"requests": self.requests, "retries": self.retries, "failures": dict(self.failures)}

    async def get(self, path: str, params: Mapping[str, Any] | None = None) -> Any:
        """GET ``base_url + path`` and return the decoded JSON. Raises a classified SDK error on any failure."""
        if not _PATH.match(path) or any(seg in ("..", ".") for seg in path.split("/")):
            raise PermanentError(f"refusing path {path[:80]!r}: must be a plain absolute path below the base URL")
        url = self.base_url + path

        def count(_: int, exc: BaseException, __: float) -> None:
            self.retries += 1

        try:
            return await retry_async(lambda: self._once(url, params), self._retry, sleep=self._sleep, on_retry=count)
        except ClassifiedError as exc:
            self.failures[exc.category] = self.failures.get(exc.category, 0) + 1
            raise

    async def _once(self, url: str, params: Mapping[str, Any] | None) -> Any:
        if self.requests >= self._max_requests:
            raise ClassifiedError(f"more than {self._max_requests} requests in one run", category="limit_exceeded")
        self.requests += 1
        try:
            return await asyncio.wait_for(self._request(url, params), self._timeout)
        except asyncio.TimeoutError:
            raise TransientError(
                f"no complete response within {self._timeout:g}s from {safe_url(url)}", category="timeout"
            ) from None

    async def _request(self, url: str, params: Mapping[str, Any] | None) -> Any:
        if self._client is None:
            self._client = guarded_http_client(
                allow_private=self._allow_private, timeout=self._timeout, resolver=self._resolver
            )
        try:
            async with self._client.stream(
                "GET", url, params=params, headers=self._headers, follow_redirects=False
            ) as r:
                status = r.status_code
                where = safe_url(url)
                if status in (401, 403):
                    raise AuthError(f"HTTP {status} from {where}: the credentials were rejected")
                if status == 404:
                    raise ClassifiedError(f"HTTP 404 from {where}", category="not_found")
                if status == 429:
                    raise RateLimited(
                        f"HTTP 429 from {where}", retry_after=parse_retry_after(r.headers.get("retry-after"))
                    )
                if status >= 500:
                    raise TransientError(f"HTTP {status} from {where}")
                if 300 <= status < 400:
                    raise ClassifiedError(
                        f"HTTP {status} redirect from {where} (redirects are not followed)", category="blocked"
                    )
                if status >= 400:
                    raise PermanentError(f"HTTP {status} from {where}")
                body = bytearray()
                async for chunk in r.aiter_bytes():
                    body += chunk
                    if len(body) > self._max_bytes:
                        raise ClassifiedError(
                            f"response from {where} exceeds {self._max_bytes} bytes", category="limit_exceeded"
                        )
        except ClassifiedError:
            raise
        except (httpx.TimeoutException, TimeoutError):
            raise TransientError(f"timed out talking to {safe_url(url)}", category="timeout") from None
        except (httpx.HTTPError, OSError) as exc:
            text = str(exc)
            if "blocked:" in text:  # the address guard's own message: host and address, no credentials
                raise ClassifiedError(f"{text} ({safe_url(url)})", category="blocked") from None
            raise TransientError(f"{type(exc).__name__} ({safe_url(url)})", category="connection") from None
        try:
            return json.loads(bytes(body))
        except ValueError:
            raise InvalidResponse(f"the response from {safe_url(url)} is not valid JSON") from None

    async def aclose(self) -> None:
        client, self._client = self._client, None
        if client is not None:
            await client.aclose()
