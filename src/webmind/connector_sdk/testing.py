"""Contract tests for connectors: run them against your connector and a controlled test provider.

    from webmind.connector_sdk.testing import check_connector, assert_contract

    def test_contract(provider):                               # `provider`: your fake/local test API
        report = check_connector(connector_types()[0], source={"id": "demo", "type": "wiki", ...},
                                 failure=provider.down)       # optional: a context manager that breaks the provider
        assert_contract(report)

``webmind connector test`` runs the same checks from the command line. The checks encode the engine's contract
(see ``webmind.connector_sdk.Connector``): URIs, fetch results, deletion signals, conditional fetches, checkpoints,
failure behaviour (a failing provider must never look like an empty or complete listing), health checks and
credential redaction. A check is an **error** (the connector would misbehave under the engine) or a **warning**
(legal but surprising). Passing is necessary, not sufficient: it does not replace tests of your own mapping logic.
"""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from typing import Any, get_args

from webmind.core.connector_compat import SDK_API_VERSION, check_platform, check_sdk_api
from webmind.core.connector_registry import ConnectorType, metadata_problems
from webmind.ingestion.connectors.base import FetchResult, HealthCheck, PreviousState, ResourceRef, SourceConnector
from webmind.ingestion.connectors.base import _secrets as secret_values
from webmind.ingestion.connectors.boundary import clean_checkpoint, uri_problem, vet_result

MISSING_URI = "webmind-contract/this-resource-does-not-exist"


@dataclass
class Check:
    name: str
    ok: bool
    detail: str = ""
    level: str = "error"  # error | warning (only meaningful when not ok)

    @property
    def label(self) -> str:
        return "PASS" if self.ok else ("FAIL" if self.level == "error" else "WARN")


@dataclass
class ContractReport:
    connector: str
    sdk_api: str = SDK_API_VERSION
    checks: list[Check] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return all(c.ok or c.level != "error" for c in self.checks)

    @property
    def failures(self) -> list[Check]:
        return [c for c in self.checks if not c.ok and c.level == "error"]

    @property
    def warnings(self) -> list[Check]:
        return [c for c in self.checks if not c.ok and c.level == "warning"]

    def format(self) -> str:
        lines = [f"connector '{self.connector}' against SDK API {self.sdk_api}"]
        lines += [f"  {c.label}  {c.name}" + (f": {c.detail}" if c.detail else "") for c in self.checks]
        lines.append(
            f"{'OK' if self.ok else 'FAILED'}: {sum(c.ok for c in self.checks)} passed, "
            f"{len(self.failures)} failed, {len(self.warnings)} warning(s)"
        )
        return "\n".join(lines)

    def as_dict(self) -> dict[str, Any]:
        return {
            "connector": self.connector,
            "sdk_api": self.sdk_api,
            "ok": self.ok,
            "checks": [{"name": c.name, "ok": c.ok, "level": c.level, "detail": c.detail} for c in self.checks],
        }


class _Run:
    def __init__(self, spec: ConnectorType, source: dict[str, Any] | None, **opts: Any) -> None:
        self.spec = spec
        self.raw = source
        self.opts = opts
        self.report = ContractReport(spec.type)
        self.secrets: list[str] = []
        self.texts: list[str] = []  # everything the connector told us in words: scanned for credentials

    def add(self, name: str, ok: bool, detail: str = "", *, level: str = "error", info: str = "") -> bool:
        """Record a check. ``detail`` explains a failure; ``info`` is shown for a pass."""
        self.report.checks.append(Check(name, bool(ok), (info if ok else detail), level))
        return bool(ok)

    def note(self, *texts: object) -> None:
        self.texts += [str(t) for t in texts if t]

    def safe(self, text: str) -> str:
        for secret in sorted(self.secrets, key=len, reverse=True):
            text = text.replace(secret, "***")
        return text[:300]


def _platform(**overrides: Any) -> Any:
    from webmind.core.config import config_from_dict

    return config_from_dict({"sources": [], **overrides})


async def _bounded(coro: Any, seconds: float) -> Any:
    return await asyncio.wait_for(coro, seconds)


async def _list(conn: SourceConnector, limit: int, seconds: float) -> list[ResourceRef]:
    refs: list[ResourceRef] = []

    async def go() -> None:
        async for ref in conn.discover():
            refs.append(ref)
            if len(refs) >= limit:
                raise _Enough

    try:
        await _bounded(go(), seconds)
    except _Enough:
        conn.discovery_complete = False  # we stopped early: not a complete listing
    return refs


class _Enough(Exception):
    pass


async def _run(r: _Run) -> ContractReport:
    spec = r.spec
    limit = int(r.opts.get("max_resources", 200))
    sample = int(r.opts.get("fetch_sample", 20))
    seconds = float(r.opts.get("timeout_seconds", 60))
    caps = spec.capabilities

    # ------------------------------------------------------------------ metadata
    problems = metadata_problems(spec)
    r.add("metadata", not problems, "; ".join(problems))
    r.add(
        "sdk-api-declared",
        spec.sdk_api is not None,
        "declare sdk_api (the SDK API version you built against) in connector_type(...)",
    )
    compat = check_sdk_api(spec.sdk_api) if spec.sdk_api else None
    if compat is not None:
        r.add("sdk-api-compatible", compat.loadable, compat.detail)
    plat = check_platform(spec.min_platform)
    r.add("platform-compatible", plat.loadable, plat.detail)
    r.add("version-declared", bool(spec.version), "set version= to your package version", level="warning")

    try:
        model = spec.model()
    except Exception as exc:
        r.add("config-model", False, f"cannot import the configuration model: {type(exc).__name__}: {exc}")
        return r.report
    from webmind.core.config import SourceBase

    r.add("config-model", isinstance(model, type) and issubclass(model, SourceBase), "must extend ConnectorConfig")
    type_field = model.model_fields.get("type")
    literal = [a for a in get_args(type_field.annotation) if isinstance(a, str)] if type_field else []
    r.add("config-type-literal", literal == [spec.type], f"`type` must be Literal[{spec.type!r}], found {literal}")
    r.add("config-forbids-unknown-fields", model.model_config.get("extra") == "forbid", "inherit ConnectorConfig")

    if r.raw is None:
        r.add("source", False, "no source configuration given: lifecycle checks skipped", level="warning")
        return r.report

    # ------------------------------------------------------------------ configuration
    platform = _platform(**(r.opts.get("platform") or {}))
    try:
        source = model.model_validate(r.raw)
    except Exception as exc:
        r.add("config-validates", False, f"the example source is invalid: {str(exc)[:300]}")
        return r.report
    r.add("config-validates", True)
    r.secrets = secret_values(source)
    try:
        model.model_validate({**r.raw, "__unknown_setting__": 1})
        r.add("config-rejects-unknown-fields", False, "an unknown setting was accepted")
    except Exception:
        r.add("config-rejects-unknown-fields", True)
    try:
        spec.validate_in(platform, source)
        r.add("config-checks", True)
    except ValueError as exc:
        r.add("config-checks", False, f"check_config rejected the example source: {exc}")
    shown = " ".join([source.model_dump_json(), repr(source), str(source), json.dumps(source.model_dump(mode="json"))])
    leaked = [s for s in r.secrets if s in shown]
    r.add(
        "secrets-masked",
        not leaked,
        "secret values appear in model output: declare credentials as SecretStr" if leaked else "",
    )
    if not r.secrets:
        r.add(
            "secrets-declared", False, "no credential fields found (SecretStr): fine for open sources", level="warning"
        )

    def build() -> SourceConnector:
        return spec.build(platform, source)

    try:
        conn = build()
    except Exception as exc:
        r.add("factory", False, f"{type(exc).__name__}: {r.safe(str(exc))}")
        return r.report
    r.add("factory", isinstance(conn, SourceConnector), "the factory must return a Connector")
    r.add("connector-type", conn.type == spec.type, f"connector.type is {conn.type!r}, expected {spec.type!r}")
    r.add("source-identity", conn.source_id == source.id, "the connector must serve the configured source id")

    refs: list[ResourceRef] = []
    results: dict[str, FetchResult] = {}
    try:
        # -------------------------------------------------------------- discovery
        try:
            refs = await _list(conn, limit, seconds)
            r.add("discovery", True, info=f"{len(refs)} resource(s)")
        except Exception as exc:
            r.note(exc)
            r.add("discovery", False, f"{type(exc).__name__}: {r.safe(str(exc))}")
            return _finish(r)
        bad = [(x.uri, p) for x in refs if (p := uri_problem(x.uri))]
        r.add("resource-uris", not bad, f"{bad[:3]}")
        dups = len(refs) - len({x.uri for x in refs})
        r.add("resource-uris-unique", dups == 0, f"{dups} duplicate URI(s) in one listing", level="warning")
        r.add("discovery-flags", isinstance(conn.discovery_complete, bool) and isinstance(conn.changes_only, bool))
        if len(refs) == 0:
            r.add("resources-found", False, "the test provider returned nothing: seed it with a few resources")
        complete = conn.discovery_complete and not conn.changes_only
        if caps.deletions == "full_listing":
            r.add(
                "full-listing-declared",
                complete or conn.changes_only or len(refs) >= limit,
                "deletions='full_listing' but discovery_complete is False after a complete listing",
            )
        if conn.changes_only:
            r.add("incremental-declared", caps.incremental, "changes_only=True requires capabilities.incremental=True")

        # -------------------------------------------------------------- fetch
        for ref in refs[:sample]:
            try:
                res = await _bounded(conn.fetch(ref, None), seconds)
            except Exception as exc:
                r.note(exc)
                r.add("fetch", False, f"{ref.uri}: {type(exc).__name__}: {r.safe(str(exc))}")
                break
            vetted = vet_result(ref, res, max_bytes=platform.ingestion.max_document_bytes)
            if vetted.status == "error" and res.status != "error":
                r.add("fetch-result", False, f"{ref.uri}: {vetted.error}")
                break
            if res.status != "ok":
                r.note(res.error)
                r.add("fetch", False, f"{ref.uri}: status {res.status}: {r.safe(res.error or '')}")
                break
            results[ref.uri] = res
        else:
            r.add("fetch", True, info=f"{len(results)} resource(s) fetched")
            r.add("fetch-result", True)
        from webmind.ingestion.parsers import parse_document

        unparsable = [
            u
            for u, res in results.items()
            if parse_document(res.content or b"", content_type=res.content_type, uri=u) is None
        ]
        r.add("content-ingestible", not unparsable, f"the parsers cannot read: {unparsable[:3]}")
        if results:
            weird = [u for u, res in results.items() if res.public_url and not re.match(r"^https?://", res.public_url)]
            r.add("public-url", not weird, f"public_url must be http(s): {weird[:3]}", level="warning")

        # -------------------------------------------------------------- conditional fetch / missing / webhooks
        if caps.conditional_fetch and results:
            ref = next(x for x in refs if x.uri in results)
            res = results[ref.uri]
            prev = PreviousState(
                etag=res.etag or ref.etag,
                last_modified=res.last_modified or ref.last_modified,
                change_hint=res.change_hint or ref.change_hint,
            )
            again = await _bounded(conn.fetch(ref, prev), seconds)
            r.add(
                "conditional-fetch",
                again.status == "not_modified",
                f"conditional_fetch is declared but an unchanged resource returned {again.status!r}",
            )
        missing = await _safe_fetch(conn, ResourceRef(uri=MISSING_URI), seconds)
        r.add(
            "missing-resource",
            missing is None or missing.status in ("gone", "error"),
            "a missing resource must be gone/error",
        )
        if results:
            known = next(iter(results))
            try:
                exists = await _bounded(conn.confirm_missing(known), seconds)
                r.add(
                    "confirm-missing-existing",
                    exists is False,
                    "confirm_missing() returned True for a resource that exists",
                )
            except Exception as exc:
                r.add("confirm-missing-existing", False, f"{type(exc).__name__}: {r.safe(str(exc))}")
            if caps.deletions == "none":
                gone = await _safe_confirm(conn, MISSING_URI, seconds)
                r.add("deletions-none", gone is not True, "deletions='none' but confirm_missing() reports deletions")
        if caps.webhooks and results:
            fresh = build()
            try:
                res = await _bounded(fresh.fetch(ResourceRef(uri=next(iter(results))), None), seconds)
                r.add(
                    "targeted-fetch",
                    res.status == "ok",
                    f"webhooks declared, but fetch without discover() gave {res.status!r}",
                )
            except Exception as exc:
                r.add("targeted-fetch", False, f"{type(exc).__name__}: {r.safe(str(exc))}")
            finally:
                await fresh.aclose()

        # -------------------------------------------------------------- checkpoints
        cp, why = clean_checkpoint(conn.checkpoint())
        r.add("checkpoint-valid", why is None, why or "")
        for attempt, state in (
            ("none", None),
            ("garbage", {"streams": "x", "since_full": "y", "z": [1]}),
            ("empty", {}),
        ):
            other = build()
            try:
                other.resume(state)
                await _list(other, limit, seconds)
                ok = True if attempt != "none" else not other.changes_only
                r.add(f"resume-{attempt}", ok, "resume(None) must run a full listing" if not ok else "")
            except Exception as exc:
                r.add(f"resume-{attempt}", False, f"{type(exc).__name__}: {r.safe(str(exc))}")
            finally:
                await other.aclose()
        if caps.incremental and cp is None:
            r.add(
                "incremental-exercised",
                False,
                "incremental is declared but this source configuration keeps no checkpoint (incremental is off): "
                "run the contract again with incremental enabled to check the checkpoint round trip",
                level="warning",
            )
        elif caps.incremental:
            inc = build()
            try:
                inc.resume(cp)
                await _list(inc, limit, seconds)
                cp2, why2 = clean_checkpoint(inc.checkpoint())
                r.add("incremental-roundtrip", why2 is None and cp2 is not None, why2 or "no checkpoint after resuming")
            except Exception as exc:
                r.add("incremental-roundtrip", False, f"{type(exc).__name__}: {r.safe(str(exc))}")
            finally:
                await inc.aclose()
        elif cp is not None:
            r.add(
                "checkpoint-undeclared",
                False,
                "checkpoint() returned state but incremental is not declared",
                level="warning",
            )

        # -------------------------------------------------------------- diagnostics and health
        diag = conn.diagnostics()
        try:
            text = json.dumps(diag, default=str)
            r.note(text)
            r.add("diagnostics", diag is None or isinstance(diag, dict), "diagnostics() must return a dict or None")
        except Exception as exc:
            r.add("diagnostics", False, f"not JSON-serializable: {exc}")
        try:
            health = await _bounded(conn.check(), seconds)
            good = isinstance(health, list) and all(isinstance(h, HealthCheck) for h in health) and health
            r.add("health-check", bool(good), "check() must return a non-empty list of HealthCheck")
            r.add(
                "health-check-healthy",
                all(h.ok for h in health) if good else False,
                "; ".join(h.detail for h in health if not h.ok),
            )
            r.note(*[h.detail for h in health])
        except Exception as exc:
            r.add("health-check", False, f"check() raised {type(exc).__name__}; it must report, not raise")

        # -------------------------------------------------------------- failure behaviour
        failure: Callable[[], AbstractContextManager[Any]] | None = r.opts.get("failure")
        if failure is None:
            r.add("failure-behavior", False, "no `failure=` given: failure checks skipped", level="warning")
        else:
            await _failure_checks(r, build, refs, failure, seconds, limit)
    finally:
        await conn.aclose()
        try:
            await conn.aclose()
            r.add("close-twice", True)
        except Exception as exc:
            r.add("close-twice", False, f"aclose() must be safe to call twice: {type(exc).__name__}")
    return _finish(r)


async def _safe_fetch(conn: SourceConnector, ref: ResourceRef, seconds: float) -> FetchResult | None:
    try:
        return await _bounded(conn.fetch(ref, None), seconds)
    except Exception:
        return None  # an exception is recorded by the engine as an error for this resource: acceptable


async def _safe_confirm(conn: SourceConnector, uri: str, seconds: float) -> bool | None:
    try:
        return await _bounded(conn.confirm_missing(uri), seconds)
    except Exception:
        return None


async def _failure_checks(
    r: _Run, build: Callable[[], SourceConnector], refs: list[ResourceRef], failure: Any, seconds: float, limit: int
) -> None:
    conn = build()
    try:
        with failure():
            complete = False
            try:
                await _list(conn, limit, seconds)
                complete = conn.discovery_complete and not conn.changes_only
            except Exception as exc:  # the expected outcome: the listing fails loudly
                r.note(exc)
                r.add(
                    "failure-error-redacted",
                    not any(s in str(exc) for s in r.secrets),
                    "an error message contains a credential",
                )
            r.add(
                "failure-never-complete",
                not complete,
                "the provider was down but discover() ended as a complete listing (that would delete everything)",
            )
            if refs:
                res = await _safe_fetch(conn, refs[0], seconds)
                r.add(
                    "failure-fetch-not-gone",
                    res is None or res.status in ("error",),
                    "a failing provider must give error, never gone/ok",
                )
            try:
                health = await _bounded(conn.check(), seconds)
                r.add(
                    "failure-health-reports",
                    any(not h.ok for h in health),
                    "check() must report unhealthy while the provider is down",
                )
                r.note(*[h.detail for h in health])
            except Exception:
                r.add("failure-health-reports", False, "check() must report, not raise")
    finally:
        await conn.aclose()


def _finish(r: _Run) -> ContractReport:
    leaked = [s for s in r.secrets if any(s in t for t in r.texts)]
    r.add(
        "no-credential-in-errors-or-diagnostics",
        not leaked,
        "a credential appears in an error, diagnostic or health detail",
    )
    return r.report


async def check_connector_async(
    spec: ConnectorType, source: dict[str, Any] | None = None, **opts: Any
) -> ContractReport:
    """Run the contract checks. ``source``: an example source configuration (a dict, as in YAML) pointing at your test
    provider. Options: ``failure`` (a callable returning a context manager that makes the provider fail),
    ``platform`` (extra platform configuration, e.g. ``{"policy_model": 2}``), ``max_resources``, ``fetch_sample``,
    ``timeout_seconds``."""
    return await _run(_Run(spec, source, **opts))


def check_connector(spec: ConnectorType, source: dict[str, Any] | None = None, **opts: Any) -> ContractReport:
    """Synchronous form of :func:`check_connector_async` (pytest without async plugins)."""
    return asyncio.run(check_connector_async(spec, source, **opts))


def assert_contract(report: ContractReport) -> None:
    """Fail (``AssertionError`` with the whole report) if any error-level check failed."""
    assert report.ok, "\n" + report.format()
