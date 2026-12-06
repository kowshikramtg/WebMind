"""REST API connector (V2.1): transport, authentication, pagination, reliability, network security, credential
redaction, synchronization with checkpoints, tenant isolation, governance and the CLI lifecycle, against a
controlled local HTTP server (``tests/rest_server.py``)."""

from __future__ import annotations

import asyncio
import copy
import json
import logging
import os
import uuid
from pathlib import Path

import pytest
import yaml
from sqlalchemy import select
from tests.integration.test_integration_platform import active, cfg_dict, make, visible, who
from tests.rest_server import ApiServer, record

from webmind.cli.main import main as cli
from webmind.core.config import config_from_dict
from webmind.core.config_service import ConfigService
from webmind.core.errors import ConfigurationError
from webmind.ingestion.connectors.rest import RestConnector, RestSourceConfig
from webmind.ingestion.connectors.rest_transport import RestError
from webmind.ingestion.sync import build_connector, checkpoint_of
from webmind.storage.models import Resource

PAGING = {
    "page": {"type": "page", "size": 3},
    "offset": {"type": "offset", "size": 3},
    "cursor": {"type": "cursor", "next_cursor": "/next", "size": 3},
    "link": {"type": "link"},
    "linkbody": {"type": "link", "source": "body", "next_url": "/links/next"},
    "none": {"type": "none"},
}
TOKEN = "bearer-secret-7c1d9e"


def endpoint(**kw) -> dict:
    ep = {
        "id": "articles",
        "path": "/items",
        "records": "/data",
        "key": "/id",
        "title": "/title",
        "content": ["/body"],
        "fields": {"team": "/team"},
        "labels": {"team": "/team"},
        "updated": "/updated_at",
        "pagination": PAGING["page"],
    }
    ep.update(kw)
    return ep


def source(server: ApiServer, *, sid: str = "api", **kw) -> dict:
    src = {
        "id": sid,
        "type": "rest",
        "base_url": server.url + "/v1",
        "retry": {"max_retries": 2, "backoff_seconds": 0.01, "max_backoff_seconds": 0.02},
        "endpoints": [endpoint()],
    }
    src.update(kw)
    return src


def connector(src: dict, **kw) -> RestConnector:
    return RestConnector(RestSourceConfig.model_validate(src), **kw)


async def listing(conn: RestConnector) -> list:
    try:
        return [ref async for ref in conn.discover()]
    finally:
        await conn.aclose()


class Sleeps:
    def __init__(self) -> None:
        self.calls: list[float] = []

    async def __call__(self, seconds: float) -> None:
        self.calls.append(seconds)


@pytest.fixture
def api():
    with ApiServer() as server:
        yield server


@pytest.fixture
def other():
    with ApiServer() as server:
        yield server


# ------------------------------------------------------------------------------------------------ configuration


def good() -> dict:
    return {
        "id": "x",
        "type": "rest",
        "base_url": "https://api.example.com/v2",
        "endpoints": [endpoint(pagination={"type": "none"})],
    }


@pytest.mark.parametrize(
    ("mutate", "match"),
    [
        (lambda s: s.update(base_url="https://u:pw@api.example.com"), "credentials"),
        (lambda s: s.update(base_url="https://api.example.com/v2?key=1"), "query"),
        (lambda s: s.update(base_url="http://api.example.com"), "plain http"),
        (lambda s: s.update(base_url="ftp://api.example.com"), "http"),
        (lambda s: s.update(headers={"Authorization": "x"}), "not allowed"),
        (lambda s: s.update(headers={"Host": "evil"}), "not allowed"),
        (lambda s: s.update(headers={"X-A": "a\r\nX-B: b"}), "control characters"),
        (lambda s: s["endpoints"][0].update(path="/a/../b"), "plain path"),
        (lambda s: s["endpoints"][0].update(path="https://evil.example/x"), "plain path"),
        (lambda s: s["endpoints"][0].update(path="/items?x=1"), "plain path"),
        (lambda s: s["endpoints"][0].update(params={"api_key": "x"}), "credential"),
        (lambda s: s["endpoints"][0].update(params={"Authorization": "x"}), "credential"),
        (lambda s: s["endpoints"][0].update(method="POST"), "read_only_post"),
        (lambda s: s["endpoints"][0].update(body={"q": 1}), "only for POST"),
        (lambda s: s["endpoints"][0].update(method="DELETE"), "method"),
        (lambda s: s["endpoints"][0].update(key="id"), "pattern|pointer"),
        (lambda s: s["endpoints"][0].update(content=[]), "at least 1"),
        (lambda s: s["endpoints"][0].update(url="javascript:alert(1)"), "http"),
        (lambda s: s["endpoints"][0].update(url="https://x/{nope}"), "placeholder"),
        (lambda s: s["endpoints"][0].update(labels={"Bad Key": "/team"}), "label key"),
        (lambda s: s["endpoints"][0].update(item_path="/items/{id}"), "item_path"),
        (lambda s: s["endpoints"][0].update(since_param="since", updated=None), "updated"),
        (lambda s: s.update(endpoints=[endpoint(), endpoint()]), "unique"),
        (lambda s: s.update(incremental={"enabled": True}), "since_param"),
        (lambda s: s.update(auth={"type": "bearer"}), "token"),
        (
            lambda s: s.update(
                auth={
                    "type": "oauth2_client_credentials",
                    "token_url": "https://evil.example/t",
                    "client_id": "c",
                    "client_secret": "s3cret-client",
                }
            ),
            "token_url host",
        ),
        (lambda s: s.update(auth={"type": "basic", "username": "u"}), "password"),
        (lambda s: s["endpoints"][0].update(pagination={"type": "cursor"}), "next_cursor"),
        (lambda s: s["endpoints"][0].update(pagination={"type": "page", "size": 0}), "size"),
        (lambda s: s.update(timeout_seconds=0), "timeout"),
        (lambda s: s.update(unknown_setting=1), "unknown_setting|Extra"),
    ],
)
def test_invalid_rest_sources_are_rejected(demo_dir, mutate, match):
    src = copy.deepcopy(good())
    mutate(src)
    with pytest.raises(ConfigurationError, match=match):
        config_from_dict(cfg_dict(demo_dir, src), base_dir=demo_dir)


def test_valid_variants_and_policy_model_for_acl(demo_dir):
    src = good()
    src["auth"] = {
        "type": "oauth2_client_credentials",
        "token_url": "https://login.example.com/token",
        "client_id": "c",
        "client_secret": "s3cret-client",
    }
    src["auth_hosts"] = ["login.example.com"]
    src["endpoints"][0].update(acl_users="/readers", method="POST", read_only_post=True, body={"q": "all"})
    config_from_dict(cfg_dict(demo_dir, src), base_dir=demo_dir)
    data = cfg_dict(demo_dir, src)
    data["policy_model"] = 1
    with pytest.raises(ConfigurationError, match="policy_model: 2"):
        config_from_dict(data, base_dir=demo_dir)
    # plain http is fine for a local API; an unknown field never echoes secret values in the error
    local = good()
    local["base_url"] = "http://127.0.0.1:8000"
    config_from_dict(cfg_dict(demo_dir, local), base_dir=demo_dir)
    local["auth"] = {"type": "bearer", "token": "do-not-echo-1234", "extra": 1}
    with pytest.raises(ConfigurationError) as exc:
        config_from_dict(cfg_dict(demo_dir, local), base_dir=demo_dir)
    assert "do-not-echo-1234" not in str(exc.value)


# ------------------------------------------------------------------------------------------------ authentication


@pytest.mark.parametrize(
    ("server_auth", "auth"),
    [
        (f"bearer:{TOKEN}", {"type": "bearer", "token": TOKEN}),
        ("key:x-api-key:hdr-key-5521ab", {"type": "api_key", "name": "X-Api-Key", "value": "hdr-key-5521ab"}),
        (
            "keyq:api_key:qry-key-9981cd",
            {"type": "api_key", "name": "api_key", "value": "qry-key-9981cd", "location": "query"},
        ),
        ("basic:svc:basic-pass-3377", {"type": "basic", "username": "svc", "password": "basic-pass-3377"}),
    ],
)
async def test_static_authentication_methods(api, server_auth, auth):
    api.api.auth = server_auth
    refs = await listing(connector(source(api, auth=auth)))
    assert len(refs) == 7
    wrong = copy.deepcopy(auth)
    for k in ("token", "value", "password"):
        if k in wrong:
            wrong[k] = "wrong-credential-0000"
    api.api.log.clear()
    with pytest.raises(RestError, match=r"\[auth\]"):
        await listing(connector(source(api, auth=wrong)))
    assert len(api.api.log) == 1  # authentication failures are not retried


@pytest.mark.parametrize("client_auth", ["body", "basic"])
async def test_oauth2_client_credentials(api, client_auth):
    api.api.auth = "oauth"
    auth = {
        "type": "oauth2_client_credentials",
        "token_url": api.url + "/oauth/token",
        "client_id": "client-1",
        "client_secret": "s3cret-client",
        "client_auth": client_auth,
        "scope": "read",
    }
    conn = connector(source(api, auth=auth))
    assert len(await listing(conn)) == 7
    assert api.api.token_requests == 1  # one token for all pages
    token_req = next(r for r in api.api.log if r.path == "/oauth/token")
    assert b"grant_type=client_credentials" in token_req.body
    # revoked token: a 401 triggers exactly one refresh, then the request succeeds
    conn = connector(source(api, auth=auth))
    gen = conn.discover()
    await gen.__anext__()
    api.api.tokens.clear()
    rest = [r async for r in gen]
    await conn.aclose()
    assert len(rest) == 6 and api.api.token_requests == 3
    # the token endpoint refusing the credentials is an auth failure
    api.api.token_fail = True
    with pytest.raises(RestError, match=r"\[auth\].*token endpoint"):
        await listing(connector(source(api, auth=auth)))


async def test_oauth_credentials_only_go_to_the_token_endpoint_and_api_host(api, other):
    other.api.token_fail = False
    auth = {
        "type": "oauth2_client_credentials",
        "token_url": other.url + "/oauth/token",
        "client_id": "c",
        "client_secret": "s3cret-client",
    }
    with pytest.raises(ValueError, match="token_url host"):  # another origin (here: another port) is refused
        RestSourceConfig.model_validate(source(api, auth=auth))
    # an operator may explicitly allow the identity provider's host
    allowed = {**auth, "token_url": other.url + "/oauth/token"}
    src = source(api, auth=allowed, auth_hosts=["127.0.0.1"])
    api.api.auth = "oauth"
    other.api.tokens = api.api.tokens  # share the token store between the two servers
    assert len(await listing(connector(src))) == 7
    assert other.api.token_requests == 1
    assert all("authorization" not in r.headers or r.path == "/oauth/token" for r in other.api.log)


# ------------------------------------------------------------------------------------------------ pagination


@pytest.mark.parametrize("mode", ["page", "offset", "cursor", "link", "linkbody", "none"])
async def test_every_pagination_strategy_reads_all_records_once(api, mode):
    api.api.mode = mode
    api.api.page_size = 3
    ep = endpoint(pagination=PAGING[mode])
    conn = connector(source(api, endpoints=[ep]))
    refs = await listing(conn)
    assert [r.uri for r in refs] == [f"articles/{i}" for i in range(1, 8)]
    diag = conn.diagnostics()["endpoints"]["articles"]
    assert diag["records"] == 7 and diag["duplicates"] == 0
    # page/offset end on an empty page (the safe default), so they need one more request than the others
    assert diag["pages"] == {"none": 1, "page": 4, "offset": 4}.get(mode, 3)
    assert conn.discovery_complete is True


@pytest.mark.parametrize(
    ("pagination", "mode", "pages", "stopped"),
    [
        ({"type": "page", "size": 3, "total": "/total"}, "page", 3, "total reached"),
        ({"type": "offset", "size": 3, "total": "/total"}, "offset", 3, "total reached"),
        ({"type": "page", "size": 3, "stop_on_short_page": True}, "page", 3, "short page"),
        ({"type": "page", "size": 3}, "page", 4, "empty page"),  # the safe default: end only on an empty page
    ],
)
async def test_provider_specific_termination(api, pagination, mode, pages, stopped):
    api.api.mode = mode
    conn = connector(source(api, endpoints=[endpoint(pagination=pagination)]))
    assert len(await listing(conn)) == 7
    diag = conn.diagnostics()["endpoints"]["articles"]
    assert (diag["pages"], diag["stopped"]) == (pages, stopped)


async def test_pagination_loops_are_detected(api):
    api.api.mode = "ignore"  # ignores page parameters: the same page forever
    with pytest.raises(RestError, match=r"\[pagination_loop\].*identical"):
        await listing(connector(source(api, endpoints=[endpoint(pagination=PAGING["page"])])))
    api.api.mode = "cursor_loop"  # always returns the same cursor
    conn = connector(source(api, endpoints=[endpoint(pagination=PAGING["cursor"])]))
    with pytest.raises(RestError, match=r"\[pagination_loop\]"):
        await listing(conn)
    assert conn.diagnostics()["failed_at"]["category"] == "pagination_loop"
    assert len(api.api.log) < 10  # stopped quickly, not at max_pages


async def test_page_and_record_limits(api):
    api.api.records = [record(i) for i in range(1, 31)]
    ep = endpoint(max_pages=2)
    with pytest.raises(RestError, match=r"\[limit_exceeded\].*pages"):
        await listing(connector(source(api, endpoints=[ep])))
    ep = endpoint(max_records=5)
    with pytest.raises(RestError, match=r"\[limit_exceeded\].*records"):
        await listing(connector(source(api, endpoints=[ep])))
    conn = connector(source(api, endpoints=[endpoint(max_records=5, on_limit="truncate")]))
    refs = await listing(conn)
    assert len(refs) == 5 and conn.discovery_complete is False and conn.checkpoint() is None
    assert conn.diagnostics()["endpoints"]["articles"]["truncated"] is True
    with pytest.raises(RestError, match=r"\[limit_exceeded\].*requests"):
        await listing(connector(source(api, max_requests=2)))


# ------------------------------------------------------------------------------------------------ reliability


async def test_rate_limits_honor_retry_after_and_cap_it(api):
    sleeps = Sleeps()
    api.api.faults.extend([(429, {"Retry-After": "2"}, None)])
    conn = connector(source(api), sleep=sleeps)
    assert len(await listing(conn)) == 7
    assert sleeps.calls == [2.0]
    snap = conn.diagnostics()
    assert snap["retries"] == 1 and snap["rate_limit_waits"] == 1 and snap["failures"] == {"rate_limited": 1}
    # a Retry-After beyond the cap fails immediately instead of sleeping
    sleeps.calls.clear()
    api.api.faults.append((429, {"Retry-After": "9999"}, None))
    with pytest.raises(RestError, match=r"\[rate_limited\].*Retry-After exceeds"):
        await listing(connector(source(api), sleep=sleeps))
    assert sleeps.calls == []
    # an invalid Retry-After falls back to the bounded backoff; HTTP-date form is understood
    api.api.faults.append((429, {"Retry-After": "soon"}, None))
    assert len(await listing(connector(source(api), sleep=sleeps))) == 7
    assert 0 < sleeps.calls[0] <= 0.02


async def test_retryable_server_errors_use_bounded_backoff(api):
    sleeps = Sleeps()
    api.api.faults.extend([(503, {}, None), (502, {}, None)])
    assert len(await listing(connector(source(api), sleep=sleeps))) == 7
    assert len(sleeps.calls) == 2
    api.api.log.clear()
    api.api.faults.extend([(500, {}, None)] * 10)
    with pytest.raises(RestError, match=r"\[server_error\]"):
        await listing(connector(source(api), sleep=Sleeps()))
    assert len(api.api.log) == 3  # the first try plus max_retries=2: bounded


@pytest.mark.parametrize(
    ("status", "category"), [(400, "client_error"), (404, "not_found"), (403, "auth"), (501, "server_error")]
)
async def test_permanent_errors_are_not_retried(api, status, category):
    api.api.faults.append((status, {}, None))
    with pytest.raises(RestError, match=rf"\[{category}\]"):
        await listing(connector(source(api), sleep=Sleeps()))
    assert len(api.api.log) == 1


async def test_timeouts_connection_failures_and_invalid_responses(api):
    api.api.delay = 0.7
    conn = connector(source(api, timeout_seconds=0.2, retry={"max_retries": 1, "backoff_seconds": 0.01}))
    with pytest.raises(RestError, match=r"\[timeout\]"):
        await listing(conn)
    assert conn.diagnostics()["requests"] == 2 and conn.diagnostics()["retries"] == 1
    api.api.delay = 0

    async def failing_resolver(host, port):
        raise OSError("name resolution failed")

    cfg = {**good(), "base_url": "https://api.example.com"}
    conn = connector(cfg, resolver=failing_resolver, sleep=Sleeps())
    with pytest.raises(RestError, match=r"\[connection\]"):
        await listing(conn)
    assert conn.diagnostics()["retries"] == 3  # connection failures are retried (bounded)
    for raw, ctype, match in [
        (b"{not json", "application/json", r"\[invalid_response\].*not valid JSON"),
        (b"<html>hi</html>", "text/html", r"\[invalid_response\].*expected a JSON"),
        (b'{"data": "nope"}', "application/json", r"\[invalid_response\].*list"),
    ]:
        api.api.raw_body, api.api.content_type = raw, ctype
        api.api.log.clear()
        with pytest.raises(RestError, match=match):
            await listing(connector(source(api), sleep=Sleeps()))
        assert len(api.api.log) == 1  # malformed responses are not retried
    api.api.content_type = "application/json"
    api.api.raw_body = None
    api.api.records = [record(i, body="x" * 5000) for i in range(1, 4)]
    with pytest.raises(RestError, match=r"\[limit_exceeded\].*bytes"):
        await listing(connector(source(api, max_response_bytes=2048)))


async def test_post_queries_are_read_only_and_retried_only_after_429(api):
    ep = endpoint(method="POST", read_only_post=True, body={"q": "all"}, pagination=PAGING["none"])
    api.api.mode = "none"
    api.api.faults.append((500, {}, None))
    with pytest.raises(RestError, match=r"\[server_error\]"):
        await listing(connector(source(api, endpoints=[ep]), sleep=Sleeps()))
    assert [r.method for r in api.api.log] == ["POST"]  # never retried after a 5xx
    api.api.log.clear()
    api.api.faults.append((429, {"Retry-After": "0"}, None))
    assert len(await listing(connector(source(api, endpoints=[ep]), sleep=Sleeps()))) == 7
    assert [r.method for r in api.api.log] == ["POST", "POST"]
    assert json.loads(api.api.log[0].body) == {"q": "all"}


# ------------------------------------------------------------------------------------------------ network security


async def test_redirects_stay_on_the_api_host_and_never_carry_credentials_elsewhere(api, other):
    auth = {"type": "bearer", "token": TOKEN}
    api.api.auth = f"bearer:{TOKEN}"
    api.api.mode = "none"
    api.api.other_server = other.url
    same = source(
        api, base_url=api.url, auth=auth, endpoints=[endpoint(path="/redirect-same", pagination=PAGING["none"])]
    )
    assert len(await listing(connector(same))) == 7
    assert all(r.headers.get("authorization") == f"Bearer {TOKEN}" for r in api.api.log)
    bad = source(
        api, base_url=api.url, auth=auth, endpoints=[endpoint(path="/redirect-other", pagination=PAGING["none"])]
    )
    with pytest.raises(RestError, match=r"\[blocked\].*not the API host"):
        await listing(connector(bad))
    assert other.api.log == []  # nothing was ever sent to the other host
    loop = source(api, base_url=api.url, endpoints=[endpoint(path="/redirect-loop", pagination=PAGING["none"])])
    with pytest.raises(RestError, match=r"\[blocked\].*redirects"):
        await listing(connector(loop))


async def test_pagination_links_to_other_hosts_or_metadata_services_are_refused(api, other):
    api.api.auth = f"bearer:{TOKEN}"
    api.api.other_server = other.url
    for mode in ("link_other", "link_private"):
        api.api.mode = mode
        src = source(api, auth={"type": "bearer", "token": TOKEN}, endpoints=[endpoint(pagination=PAGING["link"])])
        with pytest.raises(RestError, match=r"\[blocked\]"):
            await listing(connector(src))
    assert other.api.log == []


def test_https_downgrade_and_foreign_urls_are_refused(api):
    conn = connector({**good(), "base_url": "https://api.example.com/v2"})
    for url in [
        "http://api.example.com/v2/x",
        "https://evil.example.com/v2/x",
        "https://api.example.com:8443/x",
        "https://user:pw@api.example.com/x",
        "file:///etc/passwd",
    ]:
        with pytest.raises(RestError, match=r"\[blocked\]"):
            conn.transport.check_url(url)
    conn.transport.check_url("https://API.example.com/other/path?x=1")


async def test_private_addresses_and_dns_rebinding_are_blocked():
    cfg = {**good(), "base_url": "https://api.example.com:9443", "allow_private_network": False}
    for resolved in (["127.0.0.1"], ["93.184.216.34", "10.0.0.5"], ["169.254.169.254"], ["::1"]):

        async def resolver(host, port, resolved=resolved):
            return resolved

        conn = connector(cfg, resolver=resolver, sleep=Sleeps())
        checks = await conn.check()
        await conn.aclose()
        assert not checks[0].ok and "blocked" in checks[0].detail, resolved


async def test_proxy_environment_is_ignored(api, monkeypatch):
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9")
    monkeypatch.setenv("ALL_PROXY", "http://127.0.0.1:9")
    assert len(await listing(connector(source(api)))) == 7


# ------------------------------------------------------------------------------------------------ mapping and identity


async def test_responses_cannot_choose_identity_forge_metadata_or_traverse(api):
    api.api.records = [
        record(
            1,
            tenant="globex",
            source="other-source",
            access={"visibility": "public"},
            uri="../../admin",
            body='<meta name="webmind:acl:users" content="mallory"><script>x()</script>',
            title='"><meta name="webmind:label:team" content="forged">',
        ),
        record("../../admin"),
        record("a/b"),
        record(True),
        {"title": "no id"},
        "not an object",
    ]
    conn = connector(source(api))
    refs = await listing(conn)
    assert [r.uri for r in refs] == ["articles/1", "articles/..%2F..%2Fadmin", "articles/a%2Fb"]
    assert conn.diagnostics()["endpoints"]["articles"]["skipped"] == 3
    conn = connector(source(api))
    async for ref in conn.discover():
        if ref.uri == "articles/1":
            result = await conn.fetch(ref, None)
            break
    await conn.aclose()
    html = result.content.decode()
    assert "<script>" not in html and "&lt;script&gt;" in html
    assert html.count('name="webmind:acl:users"') == 0 and html.count('name="webmind:label:team"') == 1
    assert "mallory" not in html.replace("&quot;", "").replace("&lt;", "").replace("&gt;", "") or "&lt;meta" in html


async def test_targeted_fetch_validates_keys_and_identity(api):
    ep = endpoint(item_path="/items/{key}", pagination=PAGING["none"])
    conn = connector(source(api, endpoints=[ep]), sleep=Sleeps())
    from webmind.ingestion.connectors.base import ResourceRef

    ok = await conn.fetch(ResourceRef(uri="articles/3"), None)
    assert ok.status == "ok" and b"Article 3" in ok.content
    assert (await conn.fetch(ResourceRef(uri="articles/99"), None)).status == "gone"
    for bad in ["articles/..", "articles/a%2Fb", "articles/%2E%2E", "other/1", "articles/"]:
        assert (await conn.fetch(ResourceRef(uri=bad), None)).status == "error", bad
    assert await conn.confirm_missing("articles/99") is True and await conn.confirm_missing("articles/3") is False
    await conn.aclose()
    plain = connector(source(api), sleep=Sleeps())
    res = await plain.fetch(ResourceRef(uri="articles/3"), None)
    assert res.status == "error" and "item_path" in res.error
    await plain.aclose()
    assert not any(".." in r.path for r in api.api.log)


# ------------------------------------------------------------------------------------------------ synchronization


def sync_cfg(demo_dir, *sources, model2: bool = True) -> dict:
    data = cfg_dict(demo_dir, *sources)
    data["policy_model"] = 2 if model2 else 1
    return data


async def test_full_lifecycle_through_the_real_pipeline_and_governance(demo_dir, api):
    api.api.records = [record(1), record(2, readers=["alice"]), record(3), record(4)]
    src = source(
        api,
        endpoints=[endpoint(acl_users="/readers", url="https://kb.example.com/a/{key}", item_path="/items/{key}")],
        access={"visibility": "restricted", "roles": ["admin"]},
        path_rules=[{"pattern": "^articles/1$", "access": {"visibility": "public"}}],
    )
    data = sync_cfg(demo_dir, src)
    data["security"]["policies"] = [
        {
            "id": "team-members-read-their-articles",
            "effect": "allow",
            "subjects": {"roles": ["employee"]},
            "conditions": [{"attribute": "department", "op": "eq", "label": "team"}],
            "resources": {"sources": ["api"]},
        }
    ]
    rt = await make(demo_dir, data, sync=False)
    try:
        (r1,) = await rt.sync("api")
        assert (r1.status, r1.new, r1.mode) == ("succeeded", 4, "full"), r1.error_samples
        res = active(rt, "api")
        assert set(res) == {f"articles/{i}" for i in range(1, 5)}
        assert res["articles/2"].native == {"acl": {"users": ["alice"]}, "labels": {"team": "hr"}}
        assert res["articles/1"].public_url == "https://kb.example.com/a/1"
        first_id = res["articles/1"].id
        # governance: path rule (public), G2 label condition, row ACL narrowing, source rule
        assert visible(rt, who(rt, "carol")) == {"api:articles/1"}
        assert visible(rt, who(rt, "e", ["employee"], department="support")) == {"api:articles/1", "api:articles/3"}
        assert visible(rt, who(rt, "alice", ["employee"], department="hr")) == {
            "api:articles/1",
            "api:articles/2",
            "api:articles/4",
        }
        assert visible(rt, who(rt, "bob", ["employee"], department="hr")) == {"api:articles/1", "api:articles/4"}
        hits = await rt.retriever.search(who(rt, "carol"), "Body of article")
        assert {h.title for h in hits} == {"Article 1"}
        # unchanged, then update / insert / delete (the listing is complete)
        (r2,) = await rt.sync("api")
        assert (r2.new, r2.changed, r2.deleted, r2.not_modified) == (0, 0, 0, 4)
        api.api.records[0]["body"] = "Changed text."
        api.api.records.pop(3)
        api.api.records.append(record(9))
        (r3,) = await rt.sync("api")
        assert (r3.new, r3.changed, r3.deleted) == (1, 1, 1)
        assert set(active(rt, "api")) == {"articles/1", "articles/2", "articles/3", "articles/9"}
        assert active(rt, "api")["articles/1"].id == first_id  # stable resource identity
        # targeted (webhook-style) sync through item_path
        api.api.records[2]["body"] = "Webhook change."
        (t,) = await rt.sync("api", uris=["articles/3", "articles/2"])
        assert (t.changed, t.not_modified, t.errors) == (1, 1, 0)
        api.api.records.pop(2)
        (g,) = await rt.sync("api", uris=["articles/3"])
        assert g.deleted == 1
        # status and diagnostics through the existing operational interface
        status = rt.sync_status("default")["sources"][0]
        assert status["health"] == "ok" and status["last_job"]["stats"]["diagnostics"] is not None
        (full,) = await rt.sync("api")
        diag = full.diagnostics
        assert diag["requests"] >= 1 and diag["endpoints"]["articles"]["stopped"] == "empty page"
    finally:
        await rt.close()


async def test_failures_never_delete_and_do_not_advance_checkpoints(demo_dir, api):
    api.api.mode = "page"
    ep = endpoint(since_param="updated_since")
    src = source(api, endpoints=[ep], incremental={"enabled": True, "lookback_seconds": 0, "full_every": 3})
    rt = await make(demo_dir, sync_cfg(demo_dir, src), sync=False)
    try:
        (r1,) = await rt.sync("api")
        assert (r1.mode, r1.new) == ("full", 7)
        before = checkpoint_of(rt.db, rt.cfg.source("api"), "default")
        assert before["endpoints"]["articles"]["value"].startswith("2026-12-01T17:00:00")
        # the API breaks on the second page of the next full listing: nothing is deleted, nothing advances
        api.api.records = api.api.records[:3]  # records 4-7 vanished upstream, but the listing will fail first
        api.api.faults.extend([(500, {}, None)] * 3)
        (bad,) = await rt.sync("api", rebuild=True)
        assert bad.status == "failed" and "[server_error]" in bad.error_samples[0] and bad.deleted == 0
        assert bad.diagnostics["failed_at"]["category"] == "server_error"
        assert len(active(rt, "api")) == 7
        assert checkpoint_of(rt.db, rt.cfg.source("api"), "default") == before
        status = rt.sync_status("default")["sources"][0]
        assert status["health"] == "failing" and "[server_error]" in status["last_job"]["error"]
        # recovery repeats from the previous checkpoint: incremental, no records changed since
        api.api.faults.clear()
        (ok,) = await rt.sync("api")
        assert ok.status == "succeeded" and ok.mode == "incremental" and ok.discovered == 0  # nothing newer than 17:00
        assert len(active(rt, "api")) == 7  # an incremental sync never deletes
        (full,) = await rt.sync("api")  # incremental #2
        (reconcile,) = await rt.sync("api")  # full_every=3 -> full: the vanished records are deleted
        assert (reconcile.mode, reconcile.deleted) == ("full", 4) and full.mode == "incremental"
    finally:
        await rt.close()


async def test_an_empty_listing_does_not_wipe_the_index(demo_dir, api):
    rt = await make(demo_dir, sync_cfg(demo_dir, source(api)), sync=False)
    try:
        await rt.sync("api")
        api.api.records = []  # permissions revoked, a filter bug or an outage that answers 200 with nothing
        (r,) = await rt.sync("api")
        assert r.status == "succeeded" and r.deleted == 0 and len(active(rt, "api")) == 7
        assert r.diagnostics["endpoints"]["articles"]["empty_listing_suppressed"] is True
    finally:
        await rt.close()
    rt = await make(demo_dir, sync_cfg(demo_dir, source(api, endpoints=[endpoint(allow_empty=True)])), sync=False)
    try:
        (r,) = await rt.sync("api")
        assert r.deleted == 7  # an explicit opt-in: an empty API means an empty index
    finally:
        await rt.close()


async def test_duplicates_and_endpoint_scoped_identity(demo_dir, api):
    api.api.records = [record(1), record(2), record(1, title="Duplicate of 1")]
    eps = [endpoint(), endpoint(id="mirror", title="/body")]
    rt = await make(demo_dir, sync_cfg(demo_dir, source(api, endpoints=eps)), sync=False)
    try:
        (r,) = await rt.sync("api")
        assert r.new == 4 and r.diagnostics["endpoints"]["articles"]["duplicates"] == 1
        res = active(rt, "api")
        assert set(res) == {"articles/1", "articles/2", "mirror/1", "mirror/2"}
        assert res["articles/1"].title == "Article 1"  # the first occurrence wins
    finally:
        await rt.close()


async def test_incremental_sync_sends_since_and_reconciles(demo_dir, api):
    ep = endpoint(since_param="updated_since")
    src = source(api, endpoints=[ep], incremental={"enabled": True, "lookback_seconds": 3600, "full_every": 2})
    rt = await make(demo_dir, sync_cfg(demo_dir, src), sync=False)
    try:
        await rt.sync("api")
        api.api.log.clear()
        api.api.records[0]["updated_at"] = "2026-12-05T08:00:00Z"
        api.api.records[0]["body"] = "Edited."
        api.api.records.pop(1)
        (inc,) = await rt.sync("api")
        assert inc.mode == "incremental" and inc.changed == 1 and inc.deleted == 0
        since = api.api.log[0].q("updated_since")
        assert since == "2026-12-01T16:00:00Z"  # checkpoint 17:00 minus the one-hour lookback
        assert len(active(rt, "api")) == 7
        (full,) = await rt.sync("api")
        assert full.mode == "full" and full.deleted == 1 and len(active(rt, "api")) == 6
        cp = checkpoint_of(rt.db, rt.cfg.source("api"), "default")
        assert cp["endpoints"]["articles"]["value"].startswith("2026-12-05T08:00:00")
    finally:
        await rt.close()


async def test_tenants_are_isolated_across_rest_sources(demo_dir, api, other):
    other.api.records = [record(1, title="Globex only", body="Globex confidential plan.")]
    ep = endpoint(since_param="updated_since")
    inc = {"enabled": True, "lookback_seconds": 0}
    data = sync_cfg(
        demo_dir,
        source(api, endpoints=[ep], incremental=inc),
        source(other, sid="gx", endpoints=[ep], incremental=inc, tenant="globex"),
    )
    data["security"]["tenants"] = {"default": {}, "globex": {}}
    rt = await make(demo_dir, data)
    try:
        assert visible(rt, who(rt, "u")) == {f"api:articles/{i}" for i in range(1, 8)}
        assert visible(rt, who(rt, "u", tenant="globex")) == {"gx:articles/1"}
        assert checkpoint_of(rt.db, rt.cfg.source("api"), "globex") is None
        assert checkpoint_of(rt.db, rt.cfg.source("gx"), "default") is None
        assert all("Globex" not in (h.title or "") for h in await rt.retriever.search(who(rt, "u"), "Globex plan"))
        assert [s["id"] for s in rt.sync_status("globex")["sources"]] == ["gx"]
        assert await rt.sync_engine.purge_source("globex", "gx") == 1
        assert len(active(rt, "api")) == 7
        with rt.db.session() as s:
            assert s.execute(select(Resource.tenant_id).where(Resource.connector_id == "gx")).scalars().all() == [
                "globex"
            ]
    finally:
        await rt.close()


# ------------------------------------------------------------------------------------------------ credentials


async def test_credentials_never_leak(demo_dir, api, caplog, capsys):
    secrets = {
        "tok": "bearer-secret-7c1d9e",
        "qkey": "qry-key-9981cd",
        "oauth": "s3cret-client",
        "hdr": "hdr-secret-77aa",
    }
    api.api.auth = "oauth"
    oauth = {
        "type": "oauth2_client_credentials",
        "token_url": api.url + "/oauth/token",
        "client_id": "client-1",
        "client_secret": secrets["oauth"],
    }
    srcs = {
        "good": source(api, sid="good", auth=oauth, headers={"X-Trace": secrets["hdr"]}),
        "bearer": source(api, sid="bearer", auth={"type": "bearer", "token": secrets["tok"]}),
        "query": source(
            api, sid="query", auth={"type": "api_key", "name": "key", "value": secrets["qkey"], "location": "query"}
        ),
    }
    api.api.faults.extend([(500, {}, None)] * 9)  # the failing sources fail on every attempt
    caplog.set_level(logging.DEBUG)
    data = sync_cfg(demo_dir, *srcs.values())
    rt = await make(demo_dir, data, sync=False)
    seen_tokens: list[str] = []
    try:
        for sid in srcs:
            if sid == "good":
                api.api.faults.clear()
            await rt.sync(sid)
            seen_tokens += list(api.api.tokens)
        checks = {sid: await rt.check_source(sid) for sid in srcs}
        status = rt.sync_status("default")
        shown = json.dumps(ConfigService.effective(rt.cfg), default=str)
    finally:
        await rt.close()
    path = demo_dir / "webmind.yaml"
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    for action in ("list", "inspect", "test", "status"):
        await asyncio.to_thread(cli, ["connectors", action, "--id", "good", "--json", "--config", str(path)])
        await asyncio.to_thread(cli, ["connectors", action, "--id", "query", "--json", "--config", str(path)])
    out = capsys.readouterr()
    blobs = [shown, json.dumps(checks), json.dumps(status, default=str), caplog.text, out.out, out.err]
    for blob in blobs:
        for name, secret in secrets.items():
            assert secret not in blob, name
        for token in seen_tokens:
            assert token not in blob
    assert "(secret)" in shown
    assert api.api.log  # the requests really happened


# ------------------------------------------------------------------------------------------------ CLI lifecycle


def test_cli_lifecycle(demo_dir, api, capsys):
    api.api.auth = f"bearer:{TOKEN}"
    data = cfg_dict(demo_dir)
    data["policy_model"] = 2
    path = demo_dir / "webmind.yaml"
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    (demo_dir / "api.yaml").write_text(
        yaml.safe_dump(source(api, auth={"type": "bearer", "token": "${REST_TEST_TOKEN}"})), encoding="utf-8"
    )
    os.environ["REST_TEST_TOKEN"] = TOKEN
    c = ["--config", str(path)]
    try:
        assert cli(["connectors", "types", "--json"]) == 0
        assert "rest" in {t["type"] for t in json.loads(capsys.readouterr().out)}
        assert cli(["connectors", "add", "--from-file", str(demo_dir / "api.yaml"), "--dry-run", *c]) == 0
        assert cli(["connectors", "add", "--from-file", str(demo_dir / "api.yaml"), *c]) == 0
        assert "${REST_TEST_TOKEN}" in path.read_text(encoding="utf-8")  # the reference is stored, not the value
        capsys.readouterr()
        assert cli(["connectors", "validate", *c]) == 0
        assert cli(["connectors", "inspect", "--id", "api", *c]) == 0
        assert TOKEN not in capsys.readouterr().out
        assert cli(["connectors", "test", "--id", "api", *c]) == 0
        assert "HTTP 200, 3 record(s) on page 1" in capsys.readouterr().out
        assert cli(["sync", "--source", "api", *c]) == 0
        capsys.readouterr()
        assert cli(["connectors", "status", "--id", "api", "--json", *c]) == 0
        (st,) = json.loads(capsys.readouterr().out)
        diag = st["last_job"]["stats"]["diagnostics"]
        assert st["health"] == "ok" and st["resources"]["active"] == 7
        assert diag["endpoints"]["articles"]["pages"] == 4 and diag["failures"] == {}
        api.api.auth = "bearer:rotated-token"  # the provider rotated the key: auth failure, categorised and visible
        assert cli(["connectors", "test", "--id", "api", *c]) == 1
        assert "[auth]" in capsys.readouterr().out
        assert cli(["sync", "--source", "api", *c]) == 1
        capsys.readouterr()
        assert cli(["connectors", "status", "--id", "api", *c]) == 1
        text = capsys.readouterr().out
        assert "health=failing" in text and "[auth]" in text and TOKEN not in text
        assert cli(["doctor", *c]) in (0, 1)
        assert "source 'api' (rest)" in capsys.readouterr().out
        assert cli(["connectors", "remove", "--id", "api", "--purge", *c]) == 0
        assert "api" not in [s.id for s in ConfigService(path).load().config.sources]
    finally:
        os.environ.pop("REST_TEST_TOKEN", None)


# ------------------------------------------------------------------------------------------------ PostgreSQL

PG_URL = os.environ.get("WEBMIND_TEST_POSTGRES_URL")


@pytest.mark.postgres
@pytest.mark.skipif(not PG_URL, reason="WEBMIND_TEST_POSTGRES_URL not set")
async def test_rest_sync_with_a_postgresql_index(demo_dir, api):
    from sqlalchemy import create_engine, text

    sid = f"api{uuid.uuid4().hex[:8]}"  # unique: the shared public tables may hold rows of earlier runs
    schema = f"rest_{uuid.uuid4().hex[:10]}"
    admin = create_engine(PG_URL)
    with admin.begin() as c:
        c.execute(text(f'CREATE SCHEMA "{schema}"'))
        c.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
    ep = endpoint(since_param="updated_since", acl_users="/readers", pagination=PAGING["cursor"])
    api.api.mode = "cursor"
    api.api.records[1]["readers"] = ["alice"]
    src = source(api, sid=sid, endpoints=[ep], incremental={"enabled": True, "lookback_seconds": 0, "full_every": 2})
    data = sync_cfg(demo_dir, src)
    sep = "&" if "?" in PG_URL else "?"
    data["database"]["url"] = f"{PG_URL}{sep}options=-csearch_path%3D{schema},public"
    rt = await make(demo_dir, data, sync=False)
    try:
        (r1,) = await rt.sync(sid)
        assert (r1.status, r1.mode, r1.new) == ("succeeded", "full", 7), r1.error_samples
        assert visible(rt, who(rt, "bob")) == {f"{sid}:articles/{i}" for i in range(1, 8) if i != 2}
        api.api.records[0]["updated_at"] = "2026-12-06T00:00:00Z"
        api.api.records[0]["body"] = "Edited on PG."
        (r2,) = await rt.sync(sid)
        assert (r2.mode, r2.changed) == ("incremental", 1)
        api.api.records.pop()
        (r3,) = await rt.sync(sid)
        assert (r3.mode, r3.deleted) == ("full", 1)
    finally:
        await rt.sync_engine.purge_source("default", sid)
        await rt.close()
        with admin.begin() as c:
            c.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        admin.dispose()


def test_registry_builds_rest_connectors(demo_dir, api):
    cfg = config_from_dict(cfg_dict(demo_dir, source(api)), base_dir=demo_dir)
    conn = build_connector(cfg, cfg.sources[0])
    assert isinstance(conn, RestConnector) and conn.type == "rest"
    assert isinstance(Path(demo_dir), Path)
