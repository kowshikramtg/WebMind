"""P0-1: the website crawler must not reach hosts other than the configured one, nor leak its headers.

Regression for SECURITY_REVIEW S1: off-site redirects were followed before being rejected, so a page
on a crawled site could make WebMind request internal addresses (e.g. cloud metadata) and forward the
source's configured credential headers there.
"""

from __future__ import annotations

import asyncio
import http.server
import ipaddress
import threading

import httpcore
import httpx
import pytest

from webmind.core.config import WebsiteSourceConfig
from webmind.ingestion.connectors.base import ResourceRef

pytestmark = pytest.mark.security

SECRET_HEADER = {"X-Api-Key": "source-credential-value"}
METADATA = "http://169.254.169.254/latest/meta-data/"


def _src(url: str = "https://site.example/", **kw) -> WebsiteSourceConfig:
    return WebsiteSourceConfig(id="site", type="website", url=url, request_delay_seconds=0, headers=SECRET_HEADER, **kw)


class Recorder:
    """Mock HTTP world: records every request that actually left the connector."""

    def __init__(self, routes: dict[str, httpx.Response]) -> None:
        self.routes = routes
        self.seen: list[tuple[str, dict[str, str]]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.seen.append((str(request.url), dict(request.headers)))
        return self.routes.get(str(request.url), httpx.Response(404))

    def urls(self) -> list[str]:
        return [u for u, _ in self.seen]


def _connector(src: WebsiteSourceConfig, rec: Recorder):
    from webmind.ingestion.connectors.website import WebsiteConnector

    # A client that *would* follow redirects: the connector must not rely on client defaults.
    client = httpx.AsyncClient(transport=httpx.MockTransport(rec), follow_redirects=True)
    return WebsiteConnector(src, 1_000_000, client=client)


def _html(text: str = "<html><body><p>ok</p></body></html>") -> httpx.Response:
    return httpx.Response(200, text=text, headers={"content-type": "text/html"})


# ----------------------------------------------------------------- layer 1: per-hop URL validation


async def test_off_site_redirect_target_is_never_requested_and_gets_no_headers():
    rec = Recorder({"https://site.example/page": httpx.Response(302, headers={"location": METADATA})})
    res = await _connector(_src(), rec).fetch(ResourceRef(uri="https://site.example/page"))
    assert res.status == "error"
    assert rec.urls() == ["https://site.example/page"]  # the metadata address was never contacted
    assert not any("169.254" in u for u in rec.urls())


async def test_configured_headers_reach_only_the_configured_host():
    rec = Recorder(
        {
            "https://site.example/a": httpx.Response(301, headers={"location": "/b"}),
            "https://site.example/b": _html(),
        }
    )
    res = await _connector(_src(), rec).fetch(ResourceRef(uri="https://site.example/a"))
    assert res.status == "ok" and res.uri == "https://site.example/b"  # same-host redirects still work
    assert all(urlparse_host(u) == "site.example" for u in rec.urls())
    assert all(h.get("x-api-key") == "source-credential-value" for _, h in rec.seen)


def urlparse_host(url: str) -> str:
    return httpx.URL(url).host


async def test_https_to_http_downgrade_is_refused():
    rec = Recorder({"https://site.example/a": httpx.Response(302, headers={"location": "http://site.example/a"})})
    res = await _connector(_src(), rec).fetch(ResourceRef(uri="https://site.example/a"))
    assert res.status == "error" and rec.urls() == ["https://site.example/a"]


async def test_redirect_chains_are_bounded():
    routes = {f"https://site.example/r{i}": httpx.Response(302, headers={"location": f"/r{i + 1}"}) for i in range(20)}
    rec = Recorder(routes)
    res = await _connector(_src(), rec).fetch(ResourceRef(uri="https://site.example/r0"))
    assert res.status == "error" and "redirect" in (res.error or "")
    assert len(rec.seen) <= 6  # the first request + at most 5 redirects


async def test_robots_sitemap_directive_cannot_point_the_crawler_elsewhere():
    rec = Recorder(
        {
            "https://site.example/robots.txt": httpx.Response(200, text=f"User-agent: *\nSitemap: {METADATA}\n"),
            "https://site.example/sitemap.xml": httpx.Response(
                200,
                text='<?xml version="1.0"?><sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
                "<sitemap><loc>http://10.0.0.7/internal-sitemap.xml</loc></sitemap></sitemapindex>",
            ),
            "https://site.example/": _html(),
        }
    )
    conn = _connector(_src(), rec)
    refs = [r async for r in conn.discover()]
    assert [r.uri for r in refs] == ["https://site.example/"]
    assert all(urlparse_host(u) == "site.example" for u in rec.urls()), rec.urls()


# ----------------------------------------------------------------- layer 2: connect-time address policy


class FakeBackend(httpcore.AsyncNetworkBackend):
    def __init__(self) -> None:
        self.connected: list[tuple[str, int]] = []

    async def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):  # noqa: ANN001
        self.connected.append((host, port))
        raise httpcore.ConnectError("fake backend: connection recorded")

    async def sleep(self, seconds: float) -> None:
        await asyncio.sleep(seconds)


def _guard(allow_private: bool, answers: list[str]):
    from webmind.ingestion.connectors.website import AddressPolicy, GuardedNetworkBackend

    async def resolver(host: str, port: int) -> list[str]:
        return answers

    inner = FakeBackend()
    return GuardedNetworkBackend(inner, AddressPolicy(allow_private=allow_private), resolver=resolver), inner


@pytest.mark.parametrize(
    "answers",
    [
        ["10.0.0.5"],
        ["127.0.0.1"],
        ["169.254.169.254"],  # cloud metadata (link-local)
        ["192.168.1.10"],
        ["100.64.0.1"],  # carrier-grade NAT
        ["::1"],
        ["fd00::1"],
        ["::ffff:10.0.0.5"],  # IPv4-mapped private
        ["93.184.216.34", "10.0.0.5"],  # one private record is enough to refuse
        ["0.0.0.0"],  # noqa: S104 - an address under test, not a bind
    ],
)
async def test_public_only_policy_refuses_non_public_addresses_before_connecting(answers):
    guard, inner = _guard(False, answers)
    with pytest.raises(httpcore.ConnectError, match="blocked"):
        await guard.connect_tcp("rebind.example", 443)
    assert inner.connected == []


async def test_connection_is_pinned_to_the_validated_address():
    guard, inner = _guard(False, ["93.184.216.34"])
    with pytest.raises(httpcore.ConnectError, match="fake backend"):
        await guard.connect_tcp("site.example", 443)
    assert inner.connected == [("93.184.216.34", 443)]  # an IP literal: no second DNS lookup


async def test_private_policy_allows_private_but_never_unspecified_or_multicast():
    guard, inner = _guard(True, ["10.0.0.5"])
    with pytest.raises(httpcore.ConnectError, match="fake backend"):
        await guard.connect_tcp("wiki.corp", 80)
    assert inner.connected == [("10.0.0.5", 80)]
    for bad in (["0.0.0.0"], ["224.0.0.1"], ["::"]):  # noqa: S104 - addresses under test
        guard, inner = _guard(True, bad)
        with pytest.raises(httpcore.ConnectError, match="blocked"):
            await guard.connect_tcp("wiki.corp", 80)
        assert inner.connected == []


@pytest.mark.parametrize(
    ("url", "explicit", "expected"),
    [
        ("http://localhost:8000/", None, True),  # 0.1 configs crawling a local site keep working
        ("http://docs.localhost/", None, True),
        ("http://127.0.0.1:8080/", None, True),
        ("http://10.1.2.3/", None, True),
        ("http://[::1]:8000/", None, True),
        ("https://www.example.org/", None, False),
        ("https://wiki.corp/", None, False),  # private DNS names need an explicit opt-in
        ("https://wiki.corp/", True, True),
        ("http://localhost:8000/", False, False),
    ],
)
def test_private_network_policy_resolution(url, explicit, expected):
    from webmind.ingestion.connectors.website import private_network_allowed

    src = _src(url) if explicit is None else _src(url, allow_private_network=explicit)
    assert private_network_allowed(src) is expected


# ----------------------------------------------------------------- end to end, real sockets on loopback


class _Handler(http.server.BaseHTTPRequestHandler):
    hits: list[str] = []

    def do_GET(self) -> None:  # noqa: N802
        _Handler.hits.append(self.path)
        body = b"<html><head><title>Local</title></head><body><p>local page</p></body></html>"
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args) -> None:  # noqa: ANN002
        pass


@pytest.fixture
def local_server():
    _Handler.hits = []
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield server.server_address[1]
    server.shutdown()
    server.server_close()


async def test_real_client_crawls_localhost_by_default(local_server):
    from webmind.ingestion.connectors.website import WebsiteConnector

    conn = WebsiteConnector(_src(f"http://localhost:{local_server}/", respect_robots_txt=False), 1_000_000)
    try:
        res = await conn.fetch(ResourceRef(uri=f"http://localhost:{local_server}/"))
    finally:
        await conn.aclose()
    assert res.status == "ok" and _Handler.hits == ["/"]


async def test_real_client_blocks_a_public_name_that_resolves_to_loopback(local_server):
    """DNS rebinding: a public-looking host resolving to an internal address is refused at connect time."""
    from webmind.ingestion.connectors.website import WebsiteConnector

    async def rebinding(host: str, port: int) -> list[str]:
        return ["127.0.0.1"]

    url = f"http://docs.example.org:{local_server}/"
    conn = WebsiteConnector(_src(url, respect_robots_txt=False), 1_000_000, resolver=rebinding)
    try:
        res = await conn.fetch(ResourceRef(uri=url))
    finally:
        await conn.aclose()
    assert res.status == "error" and "blocked" in (res.error or "")
    assert _Handler.hits == []  # nothing reached the internal server

    # The explicit opt-in allows it, and the connection goes to the validated (pinned) address.
    conn = WebsiteConnector(
        _src(url, respect_robots_txt=False, allow_private_network=True), 1_000_000, resolver=rebinding
    )
    try:
        res = await conn.fetch(ResourceRef(uri=url))
    finally:
        await conn.aclose()
    assert res.status == "ok" and _Handler.hits == ["/"]


def test_ipaddress_mapping_assumption():
    # The policy unwraps IPv4-mapped IPv6 before classification.
    assert ipaddress.ip_address("::ffff:10.0.0.5").ipv4_mapped == ipaddress.ip_address("10.0.0.5")
