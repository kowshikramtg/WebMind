"""Website crawler connector (read-only HTTP GET only).

- Discovery via sitemap.xml (and sitemap indexes) plus breadth-first link crawling
  restricted to the configured host.
- Honors robots.txt and ``<meta name="robots" content="noindex">``.
- Conditional requests (ETag / Last-Modified) avoid re-downloading unchanged pages; the
  stored outgoing links of unchanged pages keep discovery complete.
- Response size limits and a per-request delay protect both sides.

Network safety (SSRF): every request goes to the configured host only. Redirects are followed manually
and each hop is validated *before* it is requested (same host, no https-to-http downgrade, at most
``MAX_REDIRECTS``); robots/sitemap URLs pass the same check; configured ``headers`` are attached only to
these validated requests. At connect time, :class:`GuardedNetworkBackend` resolves the host, refuses
non-public addresses unless the source allows private networks, and connects to the validated IP itself
(pinned), so a DNS answer cannot change between the check and the connection.
"""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import re
import socket
import xml.etree.ElementTree as ET  # noqa: S405 - only parses sitemap XML; no entity expansion in stdlib
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import datetime, timezone
from urllib.parse import urldefrag, urljoin, urlparse
from urllib.robotparser import RobotFileParser

import httpcore
import httpx

from webmind.core.config import WebMindConfig, WebsiteSourceConfig
from webmind.ingestion.connectors.base import FetchResult, HealthCheck, PreviousState, ResourceRef, SourceConnector
from webmind.ingestion.parsers import detect_kind, extract_links

_SKIP_EXT = re.compile(
    r"\.(png|jpe?g|gif|webp|svg|ico|css|js|mjs|map|zip|gz|tar|mp4|mp3|wav|avi|mov|woff2?|ttf|eot|exe|dmg|iso)$",
    re.I,
)


def normalize_url(url: str) -> str:
    url, _ = urldefrag(url)
    p = urlparse(url)
    path = p.path or "/"
    netloc = p.netloc.lower()
    if (p.scheme == "http" and netloc.endswith(":80")) or (p.scheme == "https" and netloc.endswith(":443")):
        netloc = netloc.rsplit(":", 1)[0]
    return p._replace(scheme=p.scheme.lower(), netloc=netloc, path=path, params="").geturl()


MAX_REDIRECTS = 5
_REDIRECTS = {301, 302, 303, 307, 308}

Resolver = Callable[[str, int], Awaitable[list[str]]]


class BlockedRequestError(httpx.HTTPError):
    """A request the crawler refused to send (scope, redirect or network-address policy)."""


async def _system_resolver(host: str, port: int) -> list[str]:
    infos = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return list(dict.fromkeys(str(info[4][0]).split("%", 1)[0] for info in infos))


def _ip(value: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address:
    ip = ipaddress.ip_address(value)
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        return ip.ipv4_mapped
    return ip


def private_network_allowed(cfg: WebsiteSourceConfig) -> bool:
    """Explicit ``allow_private_network``, else allowed only when the configured URL itself names
    localhost or a non-public IP literal (an operator's explicit choice of an internal site)."""
    return private_network_allowed_for(cfg.url, cfg.allow_private_network)


def private_network_allowed_for(url: str, explicit: bool | None) -> bool:
    """The same policy for any connector that talks to one configured URL (REST sources use it too)."""
    if explicit is not None:
        return explicit
    host = (urlparse(url).hostname or "").lower().rstrip(".")
    if host == "localhost" or host.endswith(".localhost"):
        return True
    try:
        return not _ip(host).is_global
    except ValueError:
        return False  # a DNS name: it must resolve to public addresses


class AddressPolicy:
    def __init__(self, *, allow_private: bool) -> None:
        self.allow_private = allow_private

    def refusal(self, address: str) -> str | None:
        """Why connecting to ``address`` is refused, or None when it is allowed."""
        try:
            ip = _ip(address)
        except ValueError:
            return "not an IP address"
        if ip.is_unspecified or ip.is_multicast:
            return "unspecified or multicast address"
        if self.allow_private or ip.is_global:
            return None
        return "non-public address"


class GuardedNetworkBackend(httpcore.AsyncNetworkBackend):
    """Resolves, validates and connects to the validated IP (pinned): no second DNS lookup happens."""

    def __init__(
        self, inner: httpcore.AsyncNetworkBackend, policy: AddressPolicy, resolver: Resolver | None = None
    ) -> None:
        self._inner = inner
        self._policy = policy
        self._resolve = resolver or _system_resolver

    async def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):  # noqa: ANN001, ANN201
        try:
            addresses = await self._resolve(host, port)
        except OSError as exc:
            raise httpcore.ConnectError(f"cannot resolve {host}: {exc}") from exc
        if not addresses:
            raise httpcore.ConnectError(f"cannot resolve {host}")
        for address in addresses:
            why = self._policy.refusal(address)
            if why:
                hint = "" if self._policy.allow_private else " (set allow_private_network: true for an intranet site)"
                raise httpcore.ConnectError(f"blocked: {host} resolves to {address}, a {why}{hint}")
        error: Exception | None = None
        for address in addresses:
            try:
                return await self._inner.connect_tcp(
                    address, port, timeout=timeout, local_address=local_address, socket_options=socket_options
                )
            except httpcore.ConnectError as exc:
                error = exc
        assert error is not None
        raise error

    async def connect_unix_socket(self, path, timeout=None, socket_options=None):  # noqa: ANN001, ANN201
        raise httpcore.ConnectError("blocked: unix sockets are not allowed")

    async def sleep(self, seconds: float) -> None:
        await self._inner.sleep(seconds)


def guarded_client(cfg: WebsiteSourceConfig, resolver: Resolver | None = None) -> httpx.AsyncClient:
    """HTTP client whose every connection passes :class:`GuardedNetworkBackend`.

    Proxy environment variables are ignored (``trust_env=False``): through a proxy the destination
    address could not be validated."""
    return guarded_http_client(
        allow_private=private_network_allowed(cfg), timeout=cfg.timeout_seconds, resolver=resolver
    )


def guarded_http_client(*, allow_private: bool, timeout: float, resolver: Resolver | None = None) -> httpx.AsyncClient:
    """The guarded client for any connector: every connection is resolved, validated against the address policy and
    pinned; redirects are never followed by the client (callers validate every hop); no proxies."""
    transport = httpx.AsyncHTTPTransport(trust_env=False)
    pool = getattr(transport, "_pool", None)
    inner = getattr(pool, "_network_backend", None)
    if not isinstance(inner, httpcore.AsyncNetworkBackend):  # pragma: no cover - httpx internals changed
        raise RuntimeError("cannot enforce the crawler network policy with this httpx version; refusing to crawl")
    pool._network_backend = GuardedNetworkBackend(  # type: ignore[union-attr]
        inner, AddressPolicy(allow_private=allow_private), resolver
    )
    return httpx.AsyncClient(timeout=timeout, follow_redirects=False, trust_env=False, transport=transport)


class WebsiteConnector(SourceConnector):
    type = "website"

    def __init__(
        self,
        cfg: WebsiteSourceConfig,
        max_bytes: int,
        client: httpx.AsyncClient | None = None,
        *,
        resolver: Resolver | None = None,
    ) -> None:
        super().__init__(cfg.id)
        self.cfg = cfg
        self.max_bytes = max_bytes
        self.start = normalize_url(cfg.url)
        self.host = urlparse(self.start).netloc
        self.scheme = urlparse(self.start).scheme
        # Source headers (often credentials) are never client defaults: they are attached per request,
        # only after the request's URL has been validated (see ``_open``).
        self._client = client or guarded_client(cfg, resolver)
        self._include = [re.compile(p) for p in cfg.include]
        self._exclude = [re.compile(p) for p in cfg.exclude]
        self._robots: RobotFileParser | None = None
        self._results: dict[str, FetchResult] = {}
        self._last_request = 0.0

    @classmethod
    def from_config(cls, cfg: WebMindConfig, source: WebsiteSourceConfig) -> WebsiteConnector:
        return cls(source, cfg.ingestion.max_document_bytes)

    async def check(self) -> list[HealthCheck]:
        """Fetch robots.txt and the start page through the same guarded client and rules as a crawl."""
        checks: list[HealthCheck] = []
        try:
            status, _ = await self._read(urljoin(self.start, "/robots.txt"))
            checks.append(HealthCheck("robots.txt", True, f"HTTP {status}"))
            await self._load_robots()
            if self._robots is not None and not self._robots.can_fetch(self.cfg.user_agent, self.start):
                checks.append(HealthCheck("start page", False, "robots.txt disallows the start URL"))
                return checks
            result = await self._get(self.start, None)
            ok = result.status == "ok"
            checks.append(HealthCheck("start page", ok, "reachable" if ok else (result.error or result.status)))
        except Exception as exc:  # blocked address, DNS, TLS, timeout
            checks.append(HealthCheck("connection", False, f"{type(exc).__name__}: {exc}"))
        return checks

    # -- helpers ---------------------------------------------------------------
    def _in_scope(self, url: str) -> bool:
        p = urlparse(url)
        if p.scheme not in ("http", "https") or p.netloc != self.host:
            return False
        if _SKIP_EXT.search(p.path):
            return False
        if self._include and not any(r.search(url) for r in self._include):
            return False
        if any(r.search(url) for r in self._exclude):
            return False
        return not (self._robots is not None and not self._robots.can_fetch(self.cfg.user_agent, url))

    async def _throttle(self) -> None:
        if self.cfg.request_delay_seconds <= 0:
            return
        loop = asyncio.get_running_loop()
        wait = self._last_request + self.cfg.request_delay_seconds - loop.time()
        if wait > 0:
            await asyncio.sleep(wait)
        self._last_request = loop.time()

    def _check_target(self, url: str) -> None:
        p = urlparse(url)
        if p.scheme not in ("http", "https"):
            raise BlockedRequestError(f"blocked: scheme '{p.scheme}' is not allowed")
        if urlparse(normalize_url(url)).netloc != self.host:
            raise BlockedRequestError(f"blocked: {p.netloc or url} is not the configured host")
        if self.scheme == "https" and p.scheme != "https":
            raise BlockedRequestError("blocked: https to http downgrade")

    @contextlib.asynccontextmanager
    async def _open(self, url: str, headers: dict[str, str] | None = None) -> AsyncIterator[httpx.Response]:
        """GET ``url`` following at most MAX_REDIRECTS redirects; every hop is validated before it is sent."""
        current = url
        for _ in range(MAX_REDIRECTS + 1):
            self._check_target(current)
            request_headers = {"User-Agent": self.cfg.user_agent, **self.cfg.headers, **(headers or {})}
            async with self._client.stream("GET", current, headers=request_headers, follow_redirects=False) as r:
                location = r.headers.get("location")
                if r.status_code in _REDIRECTS and location:
                    current = urljoin(current, location)
                    continue
                yield r
                return
        raise BlockedRequestError(f"blocked: more than {MAX_REDIRECTS} redirects")

    async def _read(self, url: str) -> tuple[int, bytes]:
        """Small validated GET (robots.txt, sitemaps), bounded by ``max_bytes``."""
        async with self._open(url) as r:
            body = bytearray()
            async for part in r.aiter_bytes():
                body.extend(part)
                if len(body) > self.max_bytes:
                    return r.status_code, b""
            return r.status_code, bytes(body)

    async def _load_robots(self) -> None:
        if not self.cfg.respect_robots_txt:
            return
        rp = RobotFileParser()
        try:
            status, body = await self._read(urljoin(self.start, "/robots.txt"))
            rp.parse(body.decode("utf-8", "replace").splitlines() if status == 200 else [])
        except httpx.HTTPError:
            rp.parse([])
        self._robots = rp

    async def _sitemap_urls(self) -> list[str]:
        candidates = [urljoin(self.start, "/sitemap.xml")]
        if self._robots is not None:
            candidates.extend(self._robots.site_maps() or [])
        seen: set[str] = set()
        urls: list[str] = []
        queue = deque((u, 0) for u in candidates)
        while queue and len(urls) < self.cfg.max_pages * 2:
            sm, depth = queue.popleft()
            if sm in seen or depth > 2:
                continue
            seen.add(sm)
            try:
                await self._throttle()
                status, content = await self._read(sm)  # off-host sitemap URLs are refused here
                if status != 200 or not content:
                    continue
                if b"<!DOCTYPE" in content[:512] or b"<!ENTITY" in content:
                    continue  # refuse DTDs/entities outright
                root = ET.fromstring(content)  # noqa: S314
            except (httpx.HTTPError, ET.ParseError):
                continue
            tag = root.tag.split("}")[-1]
            locs = [el.text.strip() for el in root.iter() if el.tag.split("}")[-1] == "loc" and el.text]
            if tag == "sitemapindex":
                queue.extend((u, depth + 1) for u in locs)
            else:
                urls.extend(locs)
        return urls

    async def _get(self, url: str, previous: PreviousState | None) -> FetchResult:
        headers: dict[str, str] = {}
        if previous:
            if previous.etag:
                headers["If-None-Match"] = previous.etag
            if previous.last_modified:
                headers["If-Modified-Since"] = previous.last_modified
        now = datetime.now(timezone.utc)
        await self._throttle()
        try:
            async with self._open(url, headers) as r:
                final = normalize_url(str(r.url))
                if urlparse(final).netloc != self.host:
                    return FetchResult(status="error", uri=url, error="redirected off-site", fetched_at=now)
                if r.status_code == 304:
                    return FetchResult(
                        status="not_modified",
                        uri=url,
                        etag=previous.etag if previous else None,
                        last_modified=previous.last_modified if previous else None,
                        fetched_at=now,
                    )
                if r.status_code in (404, 410):
                    return FetchResult(status="gone", uri=url, fetched_at=now)
                if r.status_code >= 400:
                    return FetchResult(status="error", uri=url, error=f"HTTP {r.status_code}", fetched_at=now)
                body = bytearray()
                async for part in r.aiter_bytes():
                    body.extend(part)
                    if len(body) > self.max_bytes:
                        return FetchResult(status="error", uri=url, error="response too large", fetched_at=now)
                return FetchResult(
                    status="ok",
                    uri=final,
                    content=bytes(body),
                    content_type=r.headers.get("content-type"),
                    etag=r.headers.get("etag"),
                    last_modified=r.headers.get("last-modified"),
                    public_url=final,
                    fetched_at=now,
                )
        except httpx.HTTPError as exc:
            return FetchResult(status="error", uri=url, error=str(exc) or type(exc).__name__, fetched_at=now)

    # -- contract ----------------------------------------------------------------
    async def discover(self) -> AsyncIterator[ResourceRef]:
        self.discovery_complete = False
        self._results.clear()
        await self._load_robots()
        seeds = [self.start]
        if self.cfg.use_sitemap:
            seeds.extend(normalize_url(u) for u in await self._sitemap_urls())
        queue: deque[tuple[str, int]] = deque()
        queued: set[str] = set()
        for s in seeds:
            if s not in queued and self._in_scope(s):
                queued.add(s)
                queue.append((s, 0))
        yielded: set[str] = set()
        truncated = False
        while queue:
            if len(yielded) >= self.cfg.max_pages:
                truncated = True
                break
            url, depth = queue.popleft()
            prev = self.previous.get(url)
            result = await self._get(url, prev)
            uri = result.uri
            self._results[uri] = result
            links: list[str] = []
            if result.status == "ok" and result.content is not None:
                kind = detect_kind(result.content_type, uri)
                if kind is None:
                    continue
                if kind == "html":
                    links = extract_links(result.content)
            elif result.status == "not_modified" and prev is not None:
                links = prev.links
            elif result.status == "error":
                truncated = True  # we can't be sure what is missing
                if prev is None:
                    continue
            else:
                continue
            if uri not in yielded:
                yielded.add(uri)
                yield ResourceRef(uri=uri, etag=result.etag, last_modified=result.last_modified)
            if self.cfg.crawl and depth < self.cfg.max_depth:
                for href in links:
                    nxt = normalize_url(urljoin(uri, href))
                    if nxt not in queued and self._in_scope(nxt):
                        queued.add(nxt)
                        queue.append((nxt, depth + 1))
        self.discovery_complete = not truncated

    async def fetch(self, ref: ResourceRef, previous: PreviousState | None = None) -> FetchResult:
        cached = self._results.pop(ref.uri, None)
        if cached is not None:
            return cached
        url = normalize_url(ref.uri)
        if urlparse(url).netloc != self.host:
            return FetchResult(status="error", uri=ref.uri, error="out of scope")
        return await self._get(url, previous)

    async def confirm_missing(self, uri: str) -> bool:
        result = await self._get(normalize_url(uri), None)
        return result.status == "gone"

    async def aclose(self) -> None:
        await self._client.aclose()
