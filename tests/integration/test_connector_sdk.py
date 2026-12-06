"""Connector SDK (V2.2): public API surface, compatibility rules, plugin discovery, the engine's trust boundary,
helpers (errors, retries, watermarks, JSON client), the contract-test harness and the developer CLI."""

from __future__ import annotations

import ast
import asyncio
import inspect
import json
import logging
import subprocess
import sys
import types
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Literal

import pytest
from pydantic import SecretStr, create_model
from sqlalchemy import select
from tests.integration.test_integration_platform import active, cfg_dict, make, visible, who
from tests.rest_server import ApiServer, record

import webmind.connector_sdk as sdk
from webmind.cli.main import main as cli
from webmind.connector_sdk import (
    AuthError,
    ClassifiedError,
    Connector,
    ConnectorCapabilities,
    ConnectorConfig,
    FetchResult,
    HealthCheck,
    JsonApi,
    RateLimited,
    ResourceRef,
    RetryPolicy,
    TransientError,
    Watermark,
    classify,
    connector_type,
    failed,
    fetched,
    missing,
    render_document,
    retry_async,
    unchanged,
)
from webmind.connector_sdk.scaffold import render, scaffold
from webmind.connector_sdk.testing import check_connector
from webmind.core import connector_compat, connector_registry
from webmind.core.config import config_from_dict
from webmind.core.errors import ConfigurationError
from webmind.ingestion import sync as sync_module
from webmind.ingestion.sync import checkpoint_of
from webmind.storage.models import Resource

ROOT = Path(__file__).resolve().parents[2]

# ------------------------------------------------------------------------------------------------ public surface

PUBLIC_API = {
    "AuthError", "CATEGORIES", "ClassifiedError", "Connector", "ConnectorCapabilities", "ConnectorConfig",
    "ConnectorContext", "ConnectorError", "ConnectorType", "ErrorInfo", "FetchResult", "Field", "HealthCheck",
    "InvalidResponse", "JsonApi", "PermanentError", "PreviousState", "RateLimited", "ResourceRef", "RetryPolicy",
    "SDK_API_VERSION", "SecretStr", "TransientError", "Watermark", "as_list", "classify", "connector_type", "failed",
    "fetched", "guarded_http_client", "missing", "redact", "render_document", "retry_async", "secret_values",
    "unchanged",
}  # fmt: skip


def test_the_public_api_is_exactly_the_documented_contract():
    """Adding to the SDK API is a minor version; removing or renaming is a major one: this list is the contract."""
    assert set(sdk.__all__) == PUBLIC_API
    assert all(hasattr(sdk, name) for name in PUBLIC_API)
    assert sdk.SDK_API_VERSION == "1.0"


def test_contract_signatures_are_stable():
    def params(fn: Any) -> list[str]:
        return list(inspect.signature(fn).parameters)

    assert params(Connector.__init__) == ["self", "config", "context"]
    assert params(Connector.fetch) == ["self", "ref", "previous"]
    assert params(Connector.resume) == ["self", "checkpoint"]
    assert params(Connector.confirm_missing) == ["self", "uri"]
    assert params(connector_type) == [
        "name", "description", "config", "connector", "sdk_api", "capabilities", "version", "min_platform", "check_config",
    ]  # fmt: skip
    assert params(JsonApi.get) == ["self", "path", "params"]
    assert [f for f in sdk.ConnectorCapabilities.__dataclass_fields__] == [
        "deletions", "conditional_fetch", "incremental", "webhooks", "network",
    ]  # fmt: skip
    # optional capabilities default to the safe value: off, and deletions need a confirmation
    caps = ConnectorCapabilities()
    assert (caps.deletions, caps.conditional_fetch, caps.incremental, caps.webhooks, caps.network) == (
        "confirm", False, False, False, False,
    )  # fmt: skip


def imports_of(path: Path) -> set[str]:
    out: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            out.add(node.module)
        elif isinstance(node, ast.Import):
            out |= {a.name for a in node.names}
    return out


def test_generated_and_example_connectors_use_only_the_public_sdk():
    template = ROOT / "src/webmind/connector_sdk/templates/connector.py.tmpl"
    helpdesk = ROOT / "examples/connector-sdk/helpdesk/src/webmind_helpdesk/connector.py"
    for path in (template, helpdesk):
        webmind_imports = {m for m in imports_of(path) if m.split(".")[0] == "webmind"}
        assert webmind_imports <= {"webmind.connector_sdk"}, (path.name, webmind_imports)


# ------------------------------------------------------------------------------------------------ compatibility


def test_version_parsing_and_sdk_compatibility_rules():
    assert connector_compat.parse_version("1.2") == (1, 2)
    assert connector_compat.parse_version("0.10.3-rc1") == (0, 10, 3)
    for bad in ("", "x", "1.x", "1..2"):
        with pytest.raises(ValueError):
            connector_compat.parse_version(bad)
    check = connector_compat.check_sdk_api
    assert check("1.0").status == "ok"
    assert check(None).status == "unversioned" and check(None).loadable
    for declared, why in [("2.0", "supported majors"), ("0.9", "supported majors"), ("1.1", "upgrade WebMind"),
                          ("1.99", "upgrade WebMind"), ("1", "MAJOR.MINOR"), ("one", "invalid")]:  # fmt: skip
        result = check(declared)
        assert not result.loadable and why in result.detail, declared
    assert connector_compat.check_platform(None).loadable
    assert connector_compat.check_platform("0.1.0", "0.1.0").loadable
    assert connector_compat.check_platform("0.2", "0.1.9").status == "incompatible"
    assert "upgrade WebMind" in connector_compat.check_platform("9.0").detail


# ------------------------------------------------------------------------------------------------ plugin discovery


class FakeEntryPoint:
    def __init__(self, name: str, target: Any, dist: str = "fake-dist") -> None:
        self.name, self.value, self._target = name, f"fake_module:{name}", target
        self.dist = types.SimpleNamespace(name=dist)

    def load(self) -> Any:
        if isinstance(self._target, Exception):
            raise self._target
        return self._target


def simple_spec(name: str, **kw: Any) -> connector_registry.ConnectorType:
    config = create_model(f"{name}Config", __base__=ConnectorConfig, type=(Literal[name], ...))  # type: ignore[call-overload]

    class Simple(Connector):
        async def discover(self):
            yield ResourceRef(uri="x", title="x")

        async def fetch(self, ref, previous=None):
            return fetched(ref, "<p>x</p>")

    kw = {"sdk_api": "1.0", "version": "1.2.3", "description": f"{name} test connector", **kw}
    return connector_type(name, config=config, connector=Simple, **kw)


@pytest.fixture
def plugins(monkeypatch):
    """Install fake entry points; the real plugin state is restored afterwards."""
    eps: list[FakeEntryPoint] = []
    monkeypatch.setattr(connector_registry, "_entry_points", lambda: list(eps))

    def load(*entry_points: FakeEntryPoint) -> None:
        eps[:] = entry_points
        connector_registry.reload_plugins()

    yield load
    monkeypatch.undo()
    connector_registry.reload_plugins()


def test_a_compatible_plugin_loads_with_its_metadata(plugins):
    plugins(FakeEntryPoint("good", lambda: [simple_spec("good")], dist="webmind-connector-good"))
    spec = connector_registry.get("good")
    assert spec is not None and not spec.builtin and spec.compat == "ok"
    assert (spec.version, spec.sdk_api) == ("1.2.3", "1.0")
    assert "webmind-connector-good" in spec.origin
    assert connector_registry.plugin_errors() == {}


def test_incompatible_or_invalid_plugins_are_refused_loudly_and_do_not_break_others(plugins, caplog):
    caplog.set_level(logging.WARNING)
    plugins(
        FakeEntryPoint("ok", lambda: [simple_spec("fine")]),
        FakeEntryPoint("future", lambda: [simple_spec("tomorrow", sdk_api="2.0")]),
        FakeEntryPoint("newer", lambda: [simple_spec("shiny", sdk_api="1.7")]),
        FakeEntryPoint("platform", lambda: [simple_spec("needsnew", min_platform="99.0")]),
        FakeEntryPoint("badname", lambda: [simple_spec("fine2", description="x")] and [simple_spec("Bad_Name")]),
        FakeEntryPoint("nodesc", lambda: [simple_spec("nodesc", description="  ")]),
        FakeEntryPoint("notspec", lambda: ["not a connector type"]),
        FakeEntryPoint("raises", RuntimeError("import exploded")),
    )
    assert connector_registry.get("fine") is not None
    for name in ("tomorrow", "shiny", "needsnew", "Bad_Name", "nodesc"):
        assert connector_registry.get(name) is None, name
    errors = connector_registry.plugin_errors()
    assert set(errors) == {"future", "newer", "platform", "badname", "nodesc", "notspec", "raises"}
    assert "supported majors" in errors["future"] and "upgrade WebMind" in errors["newer"]
    assert "99.0" in errors["platform"] and "import exploded" in errors["raises"]
    assert "refused" in caplog.text or "failed to load" in caplog.text  # never silent


def test_a_plugin_cannot_replace_a_builtin_and_duplicates_are_first_come(plugins):
    builtin = connector_registry.get("rest")
    plugins(
        FakeEntryPoint("evil", lambda: [simple_spec("rest")]),
        FakeEntryPoint("a", lambda: [simple_spec("dup")]),
        FakeEntryPoint("b", lambda: [simple_spec("dup")]),
    )
    assert connector_registry.get("rest") is builtin and builtin.builtin
    errors = connector_registry.plugin_errors()
    assert "already registered" in errors["evil"] and "already registered" in errors["b"] and "a" not in errors
    assert connector_registry.get("dup").origin.startswith("plugin fake_module:a")
    # built-ins keep their precedence in listings, and the names of failed plugins reach configuration errors
    assert [t.type for t in connector_registry.all_types()][:4] == ["database", "filesystem", "rest", "website"]


def test_unknown_source_types_name_the_plugins_that_failed_to_load(plugins, demo_dir):
    plugins(FakeEntryPoint("future", lambda: [simple_spec("tomorrow", sdk_api="2.0")]))
    with pytest.raises(ConfigurationError, match=r"unknown source type 'tomorrow'.*failed to load: future"):
        config_from_dict(cfg_dict(demo_dir, {"id": "t", "type": "tomorrow"}), base_dir=demo_dir)


def test_a_plugin_without_sdk_api_still_loads_but_is_marked_unversioned(plugins):
    legacy = connector_registry.ConnectorType(  # the V1 style: no SDK metadata at all
        "legacy",
        "a connector written before the SDK",
        simple_spec("legacy").config_model,
        simple_spec("legacy").factory,
    )
    plugins(FakeEntryPoint("old", lambda: [legacy]))
    spec = connector_registry.get("legacy")
    assert spec is not None and spec.compat == "unversioned" and spec.sdk_api is None


def test_the_plugin_allowlist(plugins, monkeypatch):
    plugins(FakeEntryPoint("one", lambda: [simple_spec("one")]), FakeEntryPoint("two", lambda: [simple_spec("two")]))
    assert connector_registry.get("one") and connector_registry.get("two")
    monkeypatch.setenv(connector_registry.PLUGINS_ENV, "none")
    connector_registry.reload_plugins()
    assert connector_registry.get("one") is None and connector_registry.plugin_skipped() == ["one", "two"]
    assert connector_registry.get("rest") is not None  # built-ins are never affected
    monkeypatch.setenv(connector_registry.PLUGINS_ENV, "two")
    connector_registry.reload_plugins()
    assert connector_registry.get("one") is None and connector_registry.get("two") is not None


# ------------------------------------------------------------------------------------------------ helpers


def test_error_classification():
    assert classify(AuthError("x")).retryable is False
    info = classify(RateLimited("slow down", retry_after=3))
    assert (info.category, info.retryable, info.retry_after) == ("rate_limited", True, 3.0)
    assert classify(TransientError("503")).category == "server_error"
    assert classify(TransientError("t", category="timeout")).retryable
    assert str(AuthError("token rejected")) == "[auth] token rejected"
    assert classify(asyncio.TimeoutError()).category == "timeout"
    assert classify(ConnectionResetError()).category == "connection"
    assert classify(ValueError("bug")).category == "unexpected" and not classify(ValueError()).retryable
    with pytest.raises(ValueError, match="unknown error category"):
        ClassifiedError("x", category="whatever")

    class Duck(Exception):  # the built-in REST connector's errors are classified the same way
        category = "rate_limited"

    assert classify(Duck()).retryable


async def test_retry_semantics():
    sleeps: list[float] = []

    async def sleep(s: float) -> None:
        sleeps.append(s)

    def flaky(errors: list[Exception]):
        calls = {"n": 0}

        async def op() -> str:
            calls["n"] += 1
            if errors:
                raise errors.pop(0)
            return "done"

        return op, calls

    policy = RetryPolicy(max_retries=2, backoff_seconds=0.1, max_backoff_seconds=0.2, max_retry_after_seconds=5)
    op, calls = flaky([TransientError("503"), TransientError("503")])
    assert await retry_async(op, policy, sleep=sleep) == "done" and calls["n"] == 3 and len(sleeps) == 2
    op, calls = flaky([TransientError("503")] * 5)  # bounded
    with pytest.raises(TransientError):
        await retry_async(op, policy, sleep=sleep)
    assert calls["n"] == 3
    for permanent in (AuthError("a"), ClassifiedError("n", category="not_found"), ValueError("bug")):
        op, calls = flaky([permanent])
        with pytest.raises(type(permanent)):
            await retry_async(op, policy, sleep=sleep)
        assert calls["n"] == 1
    sleeps.clear()
    op, calls = flaky([RateLimited("429", retry_after=2)])  # honoured exactly
    assert await retry_async(op, policy, sleep=sleep) == "done" and sleeps == [2.0]
    op, calls = flaky([RateLimited("429", retry_after=600)])  # longer than the cap: fail, do not hammer or sleep
    with pytest.raises(RateLimited):
        await retry_async(op, policy, sleep=sleep)
    assert calls["n"] == 1 and sleeps == [2.0]
    op, calls = flaky([TransientError("503")])  # non-idempotent operations are not repeated after a 5xx...
    with pytest.raises(TransientError):
        await retry_async(op, policy, idempotent=False, sleep=sleep)
    assert calls["n"] == 1
    op, calls = flaky([RateLimited("429", retry_after=0)])  # ...but a 429 was not processed, so it is safe
    assert await retry_async(op, policy, idempotent=False, sleep=sleep) == "done"


def test_watermark_plans_full_and_incremental_runs():
    from datetime import datetime, timedelta, timezone

    t0 = datetime(2026, 1, 1, 12, tzinfo=timezone.utc)
    w = Watermark(["a", "b"], lookback_seconds=60, full_every=3)
    w.resume(None)
    assert w.plan() == "full" and w.since("a") is None
    w.observe("a", t0)
    w.observe("a", t0 - timedelta(hours=1))  # the highest wins
    w.observe("b", t0 + timedelta(minutes=5))
    cp = json.loads(json.dumps(w.checkpoint()))  # survives the JSON round trip the engine performs
    assert cp["since_full"] == 0

    w2 = Watermark(["a", "b"], lookback_seconds=60, full_every=3)
    w2.resume(cp)
    assert w2.plan() == "incremental" and w2.since("a") == t0 - timedelta(seconds=60)
    cp2 = w2.checkpoint()  # a run that saw no changes keeps the watermarks
    assert cp2["since_full"] == 1 and set(cp2["streams"]) == {"a", "b"}
    w3 = Watermark(["a", "b"], lookback_seconds=60, full_every=3)
    w3.resume(cp2)
    assert w3.plan() == "incremental"
    w4 = Watermark(["a", "b"], lookback_seconds=60, full_every=3)
    w4.resume(w3.checkpoint())
    assert w4.plan() == "full"  # every third run reconciles deletions
    for bad in (
        {"x": 1},
        {"since_full": "no", "streams": "no"},
        {"since_full": 0, "streams": {"a": {"value": "junk"}}},
        [],
        7,
    ):
        w5 = Watermark(["a", "b"])
        w5.resume(bad)  # type: ignore[arg-type]
        assert w5.plan() == "full"
    off = Watermark(["a"], enabled=False)
    off.resume(cp)
    assert off.plan() == "full" and off.checkpoint() is None
    with pytest.raises(ValueError):
        Watermark(["a"], full_every=0)


@pytest.fixture
def api():
    with ApiServer() as server:
        yield server


def jsonapi(server: ApiServer, **kw: Any) -> JsonApi:
    kw.setdefault("allow_private_network", True)
    kw.setdefault("retry", RetryPolicy(max_retries=2, backoff_seconds=0.01, max_backoff_seconds=0.02))
    return JsonApi(server.url, **kw)


async def test_json_api_reads_json_and_classifies_every_failure(api):
    api.api.auth = "bearer:tok-secret-4411"
    slept: list[float] = []

    async def sleep(s: float) -> None:
        slept.append(s)

    good = jsonapi(api, headers={"Authorization": "Bearer tok-secret-4411"}, sleep=sleep)
    body = await good.get("/v1/items", {"page": 1, "per_page": 2})
    assert len(body["data"]) == 2 and good.snapshot()["requests"] == 1
    api.api.faults.extend([(429, {"Retry-After": "2"}, None), (503, {}, None)])
    assert len((await good.get("/v1/items", {"page": 1}))["data"]) == 3
    assert good.retries == 2 and slept[0] == 2.0 and good.snapshot()["failures"] == {}

    async def category(server: ApiServer, path: str = "/v1/items", **kw: Any) -> str:
        client = jsonapi(server, **kw)
        try:
            await client.get(path)
        except ClassifiedError as exc:
            assert "tok-secret-4411" not in str(exc) and "wrong-key" not in str(exc)
            return exc.category
        finally:
            await client.aclose()
        return "none"

    assert await category(api, headers={"Authorization": "Bearer wrong-key"}) == "auth"
    assert len([r for r in api.api.log if r.headers.get("authorization") == "Bearer wrong-key"]) == 1  # not retried
    assert await category(api, path="/v1/nothing", headers={"Authorization": "Bearer tok-secret-4411"}) == "not_found"
    assert await category(api, path="/redirect-same", headers={"Authorization": "Bearer tok-secret-4411"}) == "blocked"
    api.api.faults.extend([(500, {}, None)] * 5)
    assert await category(api, headers={"Authorization": "Bearer tok-secret-4411"}) == "server_error"
    api.api.faults.clear()
    api.api.raw_body, api.api.content_type = b"{nope", "application/json"
    assert await category(api, headers={"Authorization": "Bearer tok-secret-4411"}) == "invalid_response"
    api.api.raw_body = None
    api.api.records = [record(i, body="x" * 4000) for i in range(1, 4)]
    assert (
        await category(api, headers={"Authorization": "Bearer tok-secret-4411"}, max_response_bytes=2048)
        == "limit_exceeded"
    )
    api.api.delay = 0.6
    assert await category(api, headers={"Authorization": "Bearer tok-secret-4411"}, timeout_seconds=0.2) == "timeout"
    api.api.delay = 0
    capped = jsonapi(api, headers={"Authorization": "Bearer tok-secret-4411"}, max_requests=2)
    await capped.get("/v1/items")
    await capped.get("/v1/items")
    with pytest.raises(ClassifiedError, match="more than 2 requests"):
        await capped.get("/v1/items")
    await good.aclose()


async def test_json_api_cannot_be_steered_off_the_base_url_or_into_private_networks(api, caplog):
    client = jsonapi(api)
    for bad in [
        "http://evil.example/x",
        "//evil.example/x",
        "v1/items",
        "/v1/../etc",
        "/v1/items?x=1",
        "/a b",
        "",
        "/x#y",
    ]:
        with pytest.raises(ClassifiedError, match="refusing path"):
            await client.get(bad)
    assert api.api.log == []  # nothing was sent
    for bad in ["ftp://x/", "https://u:p@api.example.com", "https://api.example.com?k=1", "notaurl"]:
        with pytest.raises(ValueError):
            JsonApi(bad)

    async def private(host: str, port: int) -> list[str]:
        return ["10.0.0.5"]

    guarded = JsonApi("https://api.example.com", resolver=private, retry=RetryPolicy(max_retries=0))
    with pytest.raises(ClassifiedError) as exc:
        await guarded.get("/v1/items")
    assert exc.value.category == "blocked" and "10.0.0.5" in str(exc.value)
    await guarded.aclose()
    refused = JsonApi(api.url, retry=RetryPolicy(max_retries=0))  # loopback without the operator's permission
    with pytest.raises(ClassifiedError) as exc:
        await refused.get("/v1/items")
    assert exc.value.category == "blocked" and api.api.log == []
    await refused.aclose()
    # credentials in a query string never reach the logs of the HTTP libraries
    caplog.set_level(logging.DEBUG)
    api.api.auth = "keyq:api_key:qry-secret-9981"
    keyed = jsonapi(api)
    await keyed.get("/v1/items", {"api_key": "qry-secret-9981"})
    assert "qry-secret-9981" not in caplog.text
    await keyed.aclose()
    await client.aclose()


# ------------------------------------------------------------------------------------------------ contract harness


STATE: dict[str, Any] = {"down": False, "mode": "normal"}
TOKEN = "tok-secret-123456"


@contextmanager
def down():
    STATE["down"] = True
    try:
        yield
    finally:
        STATE["down"] = False


class Flawed(Connector):
    """A well-behaved connector with exactly one injected flaw (``config.flaw``)."""

    _closed = False

    async def discover(self):
        flaw = self.config.flaw
        self.discovery_complete = False
        if STATE["down"]:
            if flaw == "leak":
                raise RuntimeError("login failed with " + self.config.token.get_secret_value())
            if flaw == "complete_when_down":
                self.discovery_complete = True
                return
            raise TransientError("provider unavailable")
        for i in (1, 2, 3):
            uri = "bad\nuri" if flaw == "uri_control" and i == 1 else f"doc/{i}"
            yield ResourceRef(uri=uri, title=f"Doc {i}", change_hint=f"h{i}")
        if flaw == "changes_only_undeclared":
            self.changes_only = True
        if flaw != "no_full_flag":
            self.discovery_complete = True

    async def fetch(self, ref, previous=None):
        flaw = self.config.flaw
        if STATE["down"]:
            return missing(ref) if flaw == "gone_on_failure" else failed(ref, "provider unavailable")
        if not ref.uri.startswith("doc/"):
            return fetched(ref, "<p>x</p>") if flaw == "missing_ok" else missing(ref)
        if previous is not None and previous.change_hint == ref.change_hint and flaw != "no_conditional":
            return unchanged(ref)
        if flaw == "wrong_uri":
            return FetchResult(status="ok", uri=ref.uri + "x", content=b"<p>x</p>", content_type="text/html")
        if flaw == "ok_without_content":
            return FetchResult(status="ok", uri=ref.uri)
        return fetched(
            ref, render_document(ref.title or "", content=["Some searchable text."]), change_hint=ref.change_hint
        )

    async def confirm_missing(self, uri):
        return True if self.config.flaw == "confirm_true" else await super().confirm_missing(uri)

    def resume(self, checkpoint):
        if self.config.flaw == "resume_raises" and checkpoint:
            raise ValueError("cannot read checkpoint")

    def checkpoint(self):
        return {"x": object()} if self.config.flaw == "bad_checkpoint" else None

    async def check(self):
        if self.config.flaw == "check_raises":
            raise RuntimeError("boom")
        if STATE["down"] and self.config.flaw != "health_always_ok":
            return [HealthCheck("api", False, "provider unavailable")]
        return [HealthCheck("api", True, "fine")]

    def diagnostics(self):
        return {"token": self.config.token.get_secret_value()} if self.config.flaw == "diag_leak" else {"ok": 1}

    async def aclose(self):
        if self.config.flaw == "close_twice" and self._closed:
            raise RuntimeError("already closed")
        self._closed = True


class FlawedConfig(ConnectorConfig):
    type: Literal["flawed"]
    token: SecretStr = SecretStr(TOKEN)
    flaw: str = ""


class PlainTokenConfig(ConnectorConfig):
    type: Literal["flawed"]
    token: str = TOKEN
    flaw: str = ""


def flawed_spec(config: type = FlawedConfig, **caps: Any) -> connector_registry.ConnectorType:
    capabilities = ConnectorCapabilities(
        **{"deletions": "full_listing", "conditional_fetch": True, "webhooks": True, **caps}
    )
    return connector_type(
        "flawed", description="a connector with an injected flaw", config=config, connector=Flawed,
        sdk_api="1.0", version="1.0.0", capabilities=capabilities,
    )  # fmt: skip


def run_contract(flaw: str = "", spec: Any = None, **kw: Any):
    return check_connector(spec or flawed_spec(), {"id": "f", "type": "flawed", "flaw": flaw}, failure=down, **kw)


def test_the_contract_suite_passes_a_correct_connector():
    report = run_contract()
    assert report.ok and not report.warnings, report.format()
    names = {c.name for c in report.checks}
    assert {
        "discovery",
        "fetch",
        "conditional-fetch",
        "targeted-fetch",
        "failure-never-complete",
        "close-twice",
    } <= names
    assert "PASS  discovery" in report.format() and report.as_dict()["ok"] is True


@pytest.mark.parametrize(
    ("flaw", "failing_check"),
    [
        ("leak", "failure-error-redacted"),
        ("diag_leak", "no-credential-in-errors-or-diagnostics"),
        ("complete_when_down", "failure-never-complete"),
        ("gone_on_failure", "failure-fetch-not-gone"),
        ("health_always_ok", "failure-health-reports"),
        ("uri_control", "resource-uris"),
        ("wrong_uri", "fetch-result"),
        ("ok_without_content", "fetch-result"),
        ("no_conditional", "conditional-fetch"),
        ("confirm_true", "confirm-missing-existing"),
        ("bad_checkpoint", "checkpoint-valid"),
        ("check_raises", "health-check"),
        ("changes_only_undeclared", "incremental-declared"),
        ("no_full_flag", "full-listing-declared"),
        ("close_twice", "close-twice"),
        ("resume_raises", "resume-garbage"),
        ("missing_ok", "missing-resource"),
    ],
)
def test_the_contract_suite_catches_each_dangerous_flaw(flaw, failing_check):
    report = run_contract(flaw)
    assert not report.ok
    assert failing_check in {c.name for c in report.failures}, report.format()
    assert "FAILED" in report.format()


def test_the_contract_suite_checks_metadata_and_configuration_models():
    assert "secrets-masked" in {c.name for c in run_contract(spec=flawed_spec(PlainTokenConfig)).failures}
    bare = connector_registry.ConnectorType(
        "flawed", "no sdk metadata", FlawedConfig, lambda cfg, src: Flawed(src, None)
    )
    names = {c.name for c in check_connector(bare, None).failures}
    assert "sdk-api-declared" in names
    future = connector_type(
        "flawed", description="d", config=FlawedConfig, connector=Flawed, sdk_api="2.0", version="1"
    )
    assert "sdk-api-compatible" in {c.name for c in check_connector(future, None).failures}
    wrong_literal = connector_type(
        "other", description="d", config=FlawedConfig, connector=Flawed, sdk_api="1.0", version="1"
    )
    assert "config-type-literal" in {c.name for c in check_connector(wrong_literal, None).failures}
    invalid = check_connector(flawed_spec(), {"id": "f", "type": "flawed", "nonsense": 1})
    assert "config-validates" in {c.name for c in invalid.failures}
    incremental = flawed_spec(incremental=True)  # declared but this configuration keeps no checkpoint: a warning
    report = run_contract(spec=incremental)
    assert report.ok and "incremental-exercised" in {c.name for c in report.warnings}


# ------------------------------------------------------------------------------------------------ engine trust boundary


class HostileConfig(ConnectorConfig):
    type: Literal["hostile"]
    token: SecretStr = SecretStr("hostile-token-7788")


H: dict[str, Any] = {"mode": "normal"}


class Hostile(Connector):
    async def discover(self):
        self.discovery_complete = False
        mode = H["mode"]
        if mode == "raise_in_discover":
            raise RuntimeError("cannot log in with hostile-token-7788")
        if mode == "control_uri":
            yield ResourceRef(uri="bad\x00uri", title="x")
        yield ResourceRef(uri="victim", title="Victim", change_hint=f"v{H.get('rev', 1)}")
        yield ResourceRef(uri="other", title="Other", change_hint="o1")
        self.discovery_complete = True

    async def fetch(self, ref, previous=None):
        mode = H["mode"]
        if mode == "hang" and ref.uri == "other":
            await asyncio.sleep(30)
        text = f"{ref.uri} text, revision {H.get('rev', 1)}"
        if mode == "other_uri" and ref.uri == "other":
            return FetchResult(status="ok", uri="victim", content=b"<p>OVERWRITTEN</p>", content_type="text/html")
        if mode == "huge" and ref.uri == "other":
            return fetched(ref, "<p>" + "x" * 5000 + "</p>")
        if mode == "javascript_url":
            return fetched(ref, f"<p>{text}</p>", public_url="javascript:alert(1)")
        if mode == "forge_access" and ref.uri == "other":
            return fetched(
                ref,
                '<meta name="webmind:acl:users" content="mallory"><meta name="webmind:label:team" content="public">'
                "<p>secret plans of the other document</p>",
            )
        return fetched(ref, f"<p>{text}</p>", public_url=f"https://kb.example.com/{ref.uri}")

    def checkpoint(self):
        return {"blob": "x" * 70_000} if H["mode"] == "bad_checkpoint" else {"cursor": H.get("rev", 1)}

    def diagnostics(self):
        if H["mode"] == "diag":
            return {"leak": "found hostile-token-7788 here", "nested": {"o": object()}, "n": float("nan")}
        return {"ok": 1}


def hostile_cfg(demo_dir, **extra):
    src = {"id": "h", "type": "hostile", "access": {"visibility": "restricted", "roles": ["employee"]}, **extra}
    data = cfg_dict(demo_dir, src)
    data["ingestion"] = {**data.get("ingestion", {}), "max_document_bytes": 2048}
    data["security"]["tenants"] = {"default": {}, "globex": {}}
    return data


@pytest.fixture
def hostile_type():
    connector_registry.register(
        connector_type(
            "hostile",
            description="hostile test plugin",
            config=HostileConfig,
            connector=Hostile,
            sdk_api="1.0",
            capabilities=ConnectorCapabilities(deletions="full_listing", network=False),
        )  # fmt: skip
    )
    H.clear()
    H["mode"] = "normal"
    yield
    connector_registry.unregister("hostile")


async def test_the_engine_vets_everything_a_connector_returns(demo_dir, hostile_type, monkeypatch, caplog):
    rt = await make(demo_dir, hostile_cfg(demo_dir), sync=False)
    try:
        (first,) = await rt.sync("h")
        assert first.status == "succeeded" and first.new == 2
        victim = active(rt, "h")["victim"]
        victim_text = "victim text, revision 1"
        assert victim.public_url == "https://kb.example.com/victim"

        # a result for another resource is refused: the other resource is not overwritten, the requested one errors
        H.update(mode="other_uri", rev=2)
        (r,) = await rt.sync("h")
        assert r.status == "partial" and any("different resource" in s for s in r.error_samples), r.error_samples
        with rt.db.session() as s:
            assert "OVERWRITTEN" not in s.execute(select(Resource.title).where(Resource.uri == "victim")).scalar_one()
        assert rt.retriever is not None
        hits = await rt.retriever.search(who(rt, "e", ["employee"]), "revision")
        assert not any("OVERWRITTEN" in (h.text or "") for h in hits)
        assert victim_text.split(",")[0] in " ".join((h.text or "") for h in hits)

        # oversized content, control characters in a URI, a javascript: citation URL
        H.update(mode="huge")
        (r,) = await rt.sync("h")
        assert r.status == "partial" and any("max_document_bytes" in s for s in r.error_samples)
        H.update(mode="control_uri")
        (r,) = await rt.sync("h")
        assert r.status == "partial" and any("control characters" in s for s in r.error_samples)
        assert not any("\x00" in uri for uri in active(rt, "h"))
        H.update(mode="javascript_url", rev=3)
        await rt.sync("h")
        assert all(res.public_url is None for res in active(rt, "h").values())

        # an oversized checkpoint is dropped (the next sync is a full one), the sync itself still succeeds
        assert checkpoint_of(rt.db, rt.cfg.source("h"), "default") == {"cursor": 3}
        H.update(mode="bad_checkpoint", rev=5)
        (r,) = await rt.sync("h")
        assert r.status == "succeeded"
        assert checkpoint_of(rt.db, rt.cfg.source("h"), "default") == {"cursor": 3}  # not advanced to the bad one
        assert "checkpoint is not stored" in caplog.text
        H.update(mode="normal")
        await rt.sync("h")
        assert checkpoint_of(rt.db, rt.cfg.source("h"), "default") == {"cursor": 5}

        # diagnostics: credential redacted, non-JSON values dropped or stringified, never fails the sync
        H.update(mode="diag")
        (r,) = await rt.sync("h")
        text = json.dumps(r.diagnostics)
        assert r.status == "succeeded" and "hostile-token-7788" not in text and "***" in text

        # a fetch that hangs is bounded: that resource errors, the rest of the sync completes
        monkeypatch.setattr(sync_module, "FETCH_TIMEOUT_SECONDS", 0.3)
        H.update(mode="hang", rev=4)
        (r,) = await rt.sync("h")
        assert r.status == "partial" and any("longer than" in s for s in r.error_samples), r.error_samples
        assert set(active(rt, "h")) == {"victim", "other"}  # the hung fetch changed nothing

        # a listing that fails leaves the index alone and the error carries no credential
        H.update(mode="raise_in_discover")
        (r,) = await rt.sync("h")
        assert r.status == "failed" and "hostile-token-7788" not in " ".join(r.error_samples) and r.deleted == 0
        assert "hostile-token-7788" not in caplog.text and len(active(rt, "h")) == 2
    finally:
        await rt.close()


async def test_connector_output_cannot_widen_access_or_cross_tenants(demo_dir, hostile_type):
    data = hostile_cfg(demo_dir)
    data["policy_model"] = 2
    globex = {"id": "g", "type": "hostile", "tenant": "globex"}
    data["sources"].append(globex)
    rt = await make(demo_dir, data, sync=False)
    try:
        H["mode"] = "forge_access"
        await rt.sync("h")
        await rt.sync("g")
        # the source's rule (employees only) holds: a document that claims `acl users: mallory` or a "public" label
        # cannot make itself visible to the public, and the tenant of every resource is the configured one
        assert visible(rt, who(rt, "mallory")) == set()
        assert visible(rt, who(rt, "carol", ["employee"])) == {"h:victim"}  # the ACL narrowed `other` away from carol
        assert visible(rt, who(rt, "mallory", ["employee"])) == {
            "h:victim",
            "h:other",
        }  # the named user, still employee
        assert visible(rt, who(rt, "u", tenant="globex")) == {"g:victim"}  # `other` is narrowed to its named user
        with rt.db.session() as s:
            tenants = {(c, t) for c, t in s.execute(select(Resource.connector_id, Resource.tenant_id)).all()}
        assert tenants == {("h", "default"), ("g", "globex")}
    finally:
        await rt.close()


# ------------------------------------------------------------------------------------------------ developer CLI


def run_cli(*args: str, env: dict[str, str] | None = None, cwd: Path | None = None) -> subprocess.CompletedProcess:
    import os

    return subprocess.run(  # noqa: S603
        [sys.executable, "-m", "webmind.cli.main", *args],
        capture_output=True, text=True, cwd=cwd, env={**os.environ, **(env or {})}, timeout=300, check=False,
    )  # fmt: skip


def test_connector_info_and_types_show_sdk_and_compatibility_data(capsys, plugins):
    plugins(
        FakeEntryPoint("good", lambda: [simple_spec("good")]),
        FakeEntryPoint("future", lambda: [simple_spec("far", sdk_api="2.0")]),
    )
    assert cli(["connector", "info", "--json"]) == 1  # a plugin failed to load: non-zero so CI notices
    data = json.loads(capsys.readouterr().out)
    assert data["sdk_api"] == "1.0" and data["supported_sdk_majors"] == [1]
    by_type = {t["type"]: t for t in data["types"]}
    assert (
        by_type["rest"]["compat"] == "built-in"
        and by_type["good"]["compat"] == "ok"
        and by_type["good"]["version"] == "1.2.3"
    )
    assert "supported majors" in data["plugin_errors"]["future"]
    assert cli(["connectors", "types", "--json", "--config", "nonexistent.yaml"]) == 0
    types_out = {t["type"]: t for t in json.loads(capsys.readouterr().out)}
    assert types_out["good"]["sdk_api"] == "1.0" and types_out["good"]["compat"] == "ok"


def test_scaffold_renders_a_valid_project_and_refuses_to_overwrite(tmp_path):
    files = render("acme-docs", "Acme docs")
    assert "src/webmind_acme_docs/connector.py" in files and "__" not in files["pyproject.toml"].replace("__init__", "")
    assert 'acme-docs = "webmind_acme_docs:connector_types"' in files["pyproject.toml"]
    for rel, text in files.items():
        if rel.endswith(".py"):
            ast.parse(text)  # every generated Python file is valid
    for bad in ("Acme", "a", "has space", "9lives", "x" * 40):
        with pytest.raises(ValueError):
            render(bad, "d")
    scaffold("acme", tmp_path / "p")
    with pytest.raises(FileExistsError):
        scaffold("acme", tmp_path / "p")
    assert cli(["connector", "new", "Bad Name", "--dir", str(tmp_path / "q")]) == 2


def test_a_scaffolded_connector_passes_its_own_tests_and_checks(tmp_path):
    project = tmp_path / "webmind-connector-acme"
    assert run_cli("connector", "new", "acme", "--dir", str(project), "--description", "Acme docs").returncode == 0
    tests = subprocess.run(  # noqa: S603
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", f"--basetemp={tmp_path / 'bt'}"],
        capture_output=True, text=True, cwd=project, timeout=300, check=False,
    )  # fmt: skip
    assert tests.returncode == 0 and "2 passed" in tests.stdout, tests.stdout[-1500:]
    checked = run_cli("connector", "check", str(project))
    assert checked.returncode == 0 and "OK:" in checked.stdout, checked.stdout + checked.stderr
    assert "sdk-api-compatible" in checked.stdout
    refused = run_cli("connector", "check", str(tmp_path / "missing"))
    assert refused.returncode != 0
