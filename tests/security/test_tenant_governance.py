"""G3: tenant-scoped governance (policy_model: 2 with security.tenants) through the live authorization paths.

Two tenants share one WebMind: ``default`` (the demo site, shared ``security.roles``) and ``globex`` (its own copy of
the PDFs and of the projects table, and its own role namespace in which ``employee`` means something different).
"""

from __future__ import annotations

import copy
import json
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from tests.conftest import JWT_SECRET, demo_config_dict
from tests.security.test_governance_v2 import HOST_SECRET, STATEMENTS, Host

from webmind.api.app import create_app
from webmind.cli.main import main as cli
from webmind.core.config import config_from_dict
from webmind.core.config_service import ConfigService
from webmind.core.errors import (
    AuthenticationError,
    AuthorizationError,
    ConfigurationError,
    NotFoundError,
    QueryValidationError,
)
from webmind.intelligence.analytics import AggregateQuery, Metric, RecordQuery
from webmind.runtime import WebMindRuntime
from webmind.security.explain import explain_dataset, explain_resource, principal_from_args
from webmind.security.identity import issue_token
from webmind.security.policy_tools import Persona, decisions, default_personas, diff
from webmind.storage.models import Resource

pytestmark = pytest.mark.security

HANDBOOK = "internal/staff-handbook.html"
REPORT = "research-report-q1-2026.pdf"
GLOBEX_URL = "https://globex.example/docs"

GLOBEX_ROLES = {
    # Same name as the default tenant's `employee`, different meaning: documents only, no records, inherits nothing.
    "employee": {"capabilities": ["search", "documents:read", "chat"]},
    "editor": {"inherits": ["employee"], "capabilities": ["records:read", "analytics"]},
    "auditor": {"capabilities": ["records:read", "analytics", "search", "documents:read"]},
}

GLOBEX_STATEMENTS = [
    {
        "id": "globex-auditors-read-reports",
        "effect": "allow",
        "subjects": {"roles": ["auditor"]},
        "resources": {"sources": ["globex_docs"], "paths": ["research-report"]},
    },
    {
        "id": "globex-no-budget-for-plain-editors",
        "effect": "deny",
        "subjects": {"roles": ["editor"], "exact": True},
        "resources": {"datasets": ["globex_projects"], "columns": ["budget"]},
    },
    {
        "id": "globex-auditors-see-finished-work",
        "effect": "allow",
        "subjects": {"roles": ["auditor"]},
        "resources": {"datasets": ["globex_projects"]},
        "rows": {"all": [{"column": "status", "op": "eq", "value": "completed"}]},
    },
]

BASELINE = {
    "id": "suspended-accounts-read-nothing",
    "effect": "deny",
    "scope": "all_tenants",
    "subjects": {"attributes": {"account": ["suspended"]}},
    "resources": {"sources": ["website", "documents", "globex_docs"]},
}


def tenant_dict(demo_dir: Path, *, host=None, baseline: bool = True) -> dict:
    data = demo_config_dict(demo_dir)
    data["policy_model"] = 2
    data["security"]["roles"]["intern"] = {"inherits": ["employee"]}
    docs = copy.deepcopy(next(s for s in data["sources"] if s["id"] == "documents"))
    docs.update(
        id="globex_docs",
        tenant="globex",
        base_url=GLOBEX_URL,
        access={"visibility": "restricted", "roles": ["employee"]},
        path_rules=[{"pattern": "research-report", "access": {"visibility": "restricted", "roles": ["editor"]}}],
    )
    data["sources"].append(docs)
    ds = copy.deepcopy(next(d for d in data["datasets"] if d["id"] == "projects"))
    ds.update(id="globex_projects", tenant="globex", access={"visibility": "restricted", "roles": ["editor"]})
    ds.pop("row_filters", None)
    ds.pop("date_window", None)
    ds["columns"] = [{k: v for k, v in c.items() if k != "access"} for c in ds["columns"]]
    data["datasets"].append(ds)
    data["security"]["policies"] = [copy.deepcopy(BASELINE)] if baseline else []
    data["security"]["tenants"] = {
        "default": {"policies": copy.deepcopy(STATEMENTS[:2])},  # the G2 intern statements, now default-scoped
        "globex": {"roles": copy.deepcopy(GLOBEX_ROLES), "policies": copy.deepcopy(GLOBEX_STATEMENTS)},
    }
    if host is not None:
        data["security"]["host_authorization"] = host
    return data


async def make_rt(demo_dir: Path, data: dict, *, sync: bool = True) -> WebMindRuntime:
    rt = WebMindRuntime(config_from_dict(data, base_dir=demo_dir), llm=False, reranker=False)
    await rt.initialize()
    if sync:
        await rt.sync()
    return rt


@pytest.fixture
async def mt(demo_dir):
    rt = await make_rt(demo_dir, tenant_dict(demo_dir))
    yield rt
    await rt.close()


def who(rt, user=None, roles=(), tenant="default", **attrs):
    if user is None:
        return principal_from_args(rt, anonymous=True)
    return principal_from_args(rt, user=user, tenant=tenant, roles=list(roles), attributes=attrs)


def bearer(user, roles, tenant="default", **attrs):
    return {
        "Authorization": f"Bearer {issue_token(JWT_SECRET, user_id=user, roles=roles, attributes=attrs, tenant=tenant)}"
    }


def _rid(rt, source, uri):
    with rt.db.session() as s:
        return s.query(Resource.id).filter(Resource.connector_id == source, Resource.uri == uri).scalar()


def _visible(rt, p) -> set[str]:
    with rt.db.session() as s:
        keys = {r.id: f"{r.connector_id}:{r.uri}" for r in s.query(Resource).all()}
    return {keys[r["id"]] for r in rt.list_resources(p, limit=500)}


# ------------------------------------------------------------------------------------------ configuration contract


def _bad(demo_dir, mutate):
    data = tenant_dict(demo_dir)
    mutate(data)
    return data


@pytest.mark.parametrize(
    "mutate, match",
    [
        (
            lambda d: d["security"]["tenants"]["globex"]["roles"].update(boss={"inherits": ["manager"]}),
            "roles cannot inherit across tenants",
        ),
        (
            lambda d: d["security"]["tenants"]["globex"]["roles"].update(a={"inherits": ["b"]}, b={"inherits": ["a"]}),
            "circular role inheritance in security.tenants.globex",
        ),
        (
            lambda d: d["security"]["tenants"]["globex"]["policies"].append(
                {
                    "id": "x",
                    "effect": "deny",
                    "subjects": {"roles": ["employee"]},
                    "resources": {"sources": ["website"]},
                }
            ),
            "names source 'website' of tenant 'default'",
        ),
        (
            lambda d: d["security"]["tenants"]["default"]["policies"].append(
                {
                    "id": "x",
                    "effect": "deny",
                    "subjects": {"roles": ["employee"]},
                    "resources": {"datasets": ["globex_projects"]},
                }
            ),
            "names dataset 'globex_projects' of tenant 'globex'",
        ),
        (
            lambda d: d["security"]["tenants"]["globex"]["policies"].append(
                {
                    "id": "x",
                    "effect": "deny",
                    "subjects": {"roles": ["manager"]},
                    "resources": {"sources": ["globex_docs"]},
                }
            ),
            "names role 'manager', which is only defined in tenant 'default'",
        ),
        (
            lambda d: d["security"]["tenants"]["default"]["policies"].append(
                {
                    "id": "x",
                    "effect": "deny",
                    "subjects": {"roles": ["intern"]},
                    "except": {"roles": ["auditor"]},
                    "resources": {"sources": ["website"]},
                }
            ),
            "names role 'auditor', which is only defined in tenant 'globex'",
        ),
        (
            lambda d: d["sources"][-1]["access"].update(roles=["manager"]),
            r"sources\[globex_docs\].access \(tenant 'globex'\) names role 'manager'",
        ),
        (
            lambda d: d["datasets"][0]["row_filters"][0].update(unless_roles=["auditor"]),
            "rules cannot reference another tenant's roles",
        ),
        (
            lambda d: d["security"]["policies"].append(dict(copy.deepcopy(STATEMENTS[0]), id="unscoped")),
            "has no scope while security.tenants is configured",
        ),
        (lambda d: d["security"]["policies"].append(dict(BASELINE, id="b2", effect="allow")), "may only deny"),
        (
            lambda d: d["security"]["tenants"]["globex"]["policies"].append(dict(BASELINE, id="b3")),
            "scope is only valid in security.policies",
        ),
        (
            lambda d: d["security"]["tenants"]["globex"]["policies"].append(
                dict(GLOBEX_STATEMENTS[0], id="no-handbook-for-interns")
            ),
            "unique across all scopes",
        ),
        (lambda d: d["security"]["tenants"].update({"bad tenant": {}}), "invalid tenant id"),
        (
            lambda d: d.update(policy_model=1, security={**d["security"], "policies": []}),
            "security.tenants need `policy_model: 2`",
        ),
    ],
)
def test_ambiguous_and_cross_tenant_governance_is_rejected(demo_dir, mutate, match):
    with pytest.raises(ConfigurationError, match=match):
        config_from_dict(_bad(demo_dir, mutate), base_dir=demo_dir)


def test_validate_reports_tenant_findings(demo_dir):
    data = tenant_dict(demo_dir)
    data["security"]["tenants"]["initech"] = {
        "roles": {"employee": {"capabilities": ["chat"]}},
        "policies": [
            {"id": "orphan", "effect": "deny", "subjects": {"roles": ["employee"]}, "resources": {"paths": ["x"]}}
        ],
    }
    findings = [str(f) for f in ConfigService.check(config_from_dict(data, base_dir=demo_dir))]
    assert any("initech" in f and "cannot apply" in f for f in findings)  # owns nothing
    assert any(
        "role 'employee' is defined by tenants globex, initech with different capabilities" in f for f in findings
    )


# ------------------------------------------------------------------------------------------ identity and tenant context


async def test_identical_role_names_resolve_only_in_their_own_tenant(mt):
    d_emp, g_emp = who(mt, "dee", ["employee"]), who(mt, "gus", ["employee"], tenant="globex")
    assert "records:read" in d_emp.capabilities and "records:read" not in g_emp.capabilities
    assert mt.policy.role_closure(["employee"], "default") == {"employee", "public"}
    assert mt.policy.role_closure(["employee"], "globex") == {"employee"}
    # A globex role name means nothing in default, and default roles mean nothing in globex.
    assert who(mt, "x", ["auditor"]).capabilities == frozenset()
    assert who(mt, "y", ["manager"], tenant="globex").capabilities == frozenset()
    assert (
        explain_resource(mt, who(mt, "y", ["manager"], tenant="globex"), REPORT, source_id="globex_docs").decision
        == "DENY"
    )


async def test_missing_unknown_and_forged_tenant_context_fails_closed(mt):
    with TestClient(create_app(runtime=mt)) as client:

        def me(h):
            return client.get("/v1/me", headers=h)

        no_tenant = {"Authorization": f"Bearer {issue_token(JWT_SECRET, user_id='u', roles=['employee'])}"}
        assert me(no_tenant).status_code == 401 and "tenant context required" in me(no_tenant).text
        assert me(bearer("u", ["employee"], tenant="initech")).status_code == 401  # unknown tenant
        assert me(bearer("u", ["employee"], tenant="Glo bex")).status_code == 401  # malformed
        forged = issue_token("forged-secret-" + "f" * 40, user_id="u", roles=["editor"], tenant="globex")
        assert me({"Authorization": f"Bearer {forged}"}).status_code == 401
        assert me(bearer("u", ["editor"], tenant="globex")).json()["tenant_id"] == "globex"
        # A tenant in the request (query, body) is never trusted: identity alone decides.
        h = bearer("dee", ["admin"])
        r = client.post("/v1/search?tenant=globex", json={"query": "research report quarterly"}, headers=h)
        assert r.status_code == 200 and GLOBEX_URL not in r.text
        r = client.post("/v1/search", json={"query": "research report", "tenant": "globex"}, headers=h)
        assert GLOBEX_URL not in r.text  # an unknown body field is ignored; it never selects a tenant
        assert GLOBEX_URL not in client.get("/v1/resources?tenant=globex", headers=h).text
    with pytest.raises(AuthenticationError, match="tenant context required"):
        principal_from_args(mt, user="u", roles=["employee"])
    with pytest.raises(AuthenticationError, match="unknown tenant"):
        principal_from_args(mt, user="u", tenant="initech", roles=["employee"])
    from webmind.sdk import WebMind

    sdk = WebMind.__new__(WebMind)
    sdk.runtime, sdk.config = mt, mt.cfg
    with pytest.raises(AuthenticationError, match="tenant context required"):
        sdk.principal("u", roles=["employee"])
    assert sdk.principal("u", roles=["editor"], tenant_id="globex").tenant_id == "globex"
    # Anonymous visitors belong to the default tenant, as before.
    assert who(mt).tenant_id == "default"


async def test_unknown_tenant_principal_built_directly_is_denied_everything(mt):
    ghost = mt.policy.build_principal(tenant_id="initech", user_id="g", roles=["employee"], authenticated=True)
    assert mt.list_resources(ghost) == []
    d = mt.governance.document(
        ghost,
        tenant_id="initech",
        source=mt.cfg.sources[0],
        uri=HANDBOOK,
        public_url=None,
        status="active",
        native=None,
    )
    assert not d and "not configured" in d.reason


# ------------------------------------------------------------------------------------------ documents, every path


async def test_tenants_see_only_their_own_documents(mt):
    dee, gus = who(mt, "dee", ["employee"], department="research"), who(mt, "gus", ["editor"], tenant="globex")
    d_vis, g_vis = _visible(mt, dee), _visible(mt, gus)
    assert d_vis and g_vis
    assert all(not v.startswith("globex_docs:") for v in d_vis)
    assert all(v.startswith("globex_docs:") for v in g_vis) and f"globex_docs:{REPORT}" in g_vis
    admin = who(mt, "root", ["admin"])  # even the default tenant's admin
    assert all(not v.startswith("globex_docs:") for v in _visible(mt, admin))
    with pytest.raises(NotFoundError):
        mt.resource_chunks(admin, _rid(mt, "globex_docs", REPORT))
    with pytest.raises(NotFoundError):
        mt.resource_chunks(gus, _rid(mt, "website", HANDBOOK))
    assert mt.resource_chunks(gus, _rid(mt, "globex_docs", REPORT))


async def test_globex_rules_and_statements_use_globex_roles(mt):
    g = lambda u, roles: who(mt, u, roles, tenant="globex")  # noqa: E731
    report = lambda p: explain_resource(mt, p, REPORT, source_id="globex_docs")  # noqa: E731
    assert report(g("e", ["employee"])).decision == "DENY"  # path rule needs editor
    assert report(g("ed", ["editor"])).decision == "ALLOW"
    a = report(g("au", ["auditor"]))  # no rule role, but the globex allow statement
    assert a.decision == "ALLOW" and a.reason == "allowed by statement 'globex-auditors-read-reports'"
    # The default tenant's intern statement never applies in globex, and vice versa.
    tom = explain_resource(mt, who(mt, "tom", ["intern"]), HANDBOOK)
    assert tom.decision == "DENY" and tom.reason == "denied by statement 'no-handbook-for-interns'"
    text = json.dumps(report(g("ed", ["editor"])).to_dict())
    assert "no-handbook-for-interns" not in text and "globex-auditors" in json.dumps(a.to_dict())
    assert "globex" not in json.dumps(tom.to_dict())


async def test_all_tenant_baseline_denies_in_every_tenant(mt):
    sus_d = who(mt, "s", ["admin"], account="suspended")
    sus_g = who(mt, "s", ["editor"], tenant="globex", account="suspended")
    assert _visible(mt, sus_d) == set() and _visible(mt, sus_g) == set()
    e = explain_resource(mt, sus_g, REPORT, source_id="globex_docs")
    assert e.decision == "DENY" and e.reason == "denied by statement 'suspended-accounts-read-nothing'"
    assert "[all tenants]" in e.render()


async def test_every_retrieval_path_is_tenant_isolated(mt):
    q = "research report quarterly findings"
    with TestClient(create_app(runtime=mt)) as client:

        def bodies(h) -> dict[str, str]:
            return {
                "search": client.post("/v1/search", json={"query": q}, headers=h).text,
                "chat": client.post("/v1/chat", json={"message": f"What does the {q} say?"}, headers=h).text,
                "stream": client.post("/v1/chat/stream", json={"message": f"Summarise the {q}"}, headers=h).text,
                "navigate": client.post("/v1/chat", json={"message": "Where is the research report?"}, headers=h).text,
                "resources": client.get("/v1/resources", headers=h).text,
            }

        default = bodies(bearer("dee", ["admin"], department="research"))
        assert all(GLOBEX_URL not in b for b in default.values()), [k for k, b in default.items() if GLOBEX_URL in b]
        assert "localhost:8000" in default["search"]  # positive control: the default tenant does see its own
        globex = bodies(bearer("gus", ["editor"], tenant="globex"))
        assert all("localhost:8000" not in b for b in globex.values()), [
            k for k, b in globex.items() if "localhost:8000" in b
        ]
        assert GLOBEX_URL in globex["search"] and GLOBEX_URL in globex["resources"]


# ------------------------------------------------------------------------------------------ datasets, rows, fields


async def test_datasets_rows_and_fields_never_cross_tenants(mt):
    root, gus = who(mt, "root", ["admin"]), who(mt, "gus", ["editor"], tenant="globex")
    # Another tenant's dataset is "unknown", exactly like one that does not exist (audit S14).
    with pytest.raises(QueryValidationError, match="unknown dataset 'globex_projects'"):
        await mt.datasets.query_records(root, RecordQuery(dataset="globex_projects", columns=["name"]))
    with pytest.raises(QueryValidationError, match="unknown dataset 'projects'"):
        await mt.datasets.query_records(gus, RecordQuery(dataset="projects", columns=["department"]))
    with pytest.raises(AuthorizationError, match="tenant mismatch"):  # defence in depth below the lookup
        mt.datasets.authorize(root, mt.cfg.dataset("globex_projects"), "records:read")
    assert {d.id for d in mt.datasets.accessible(gus)} == {"globex_projects"}
    assert "globex_projects" not in {d.id for d in mt.datasets.accessible(root)}
    gp = mt.cfg.dataset("globex_projects")
    assert not mt.datasets.column_decision(root, gp, "name")  # never answers for another tenant's field
    from sqlalchemy import false

    conds, _ = mt.governance.row_scope(root, gp, mt.datasets._table(gp), None)
    assert len(conds) == 1 and str(conds[0]) == str(false())
    with TestClient(create_app(runtime=mt)) as client:

        def ask(dataset):
            return client.post(
                "/v1/analytics/query",
                headers=bearer("root", ["admin"]),
                json={"kind": "aggregate", "query": {"dataset": dataset, "metrics": [{"fn": "count"}]}},
            )

        other, missing = ask("globex_projects"), ask("no_such_dataset")
        assert other.status_code == missing.status_code == 422
        assert other.json()["detail"].replace("globex_projects", "X") == missing.json()["detail"].replace(
            "no_such_dataset", "X"
        )


async def test_tenant_row_and_field_statements_apply_only_in_their_tenant(mt):
    editor = who(mt, "ed", ["editor"], tenant="globex")
    auditor = who(mt, "au", ["auditor"], tenant="globex")
    gp = mt.cfg.dataset("globex_projects")
    with pytest.raises(AuthorizationError, match="budget"):
        await mt.datasets.query_records(editor, RecordQuery(dataset="globex_projects", columns=["budget"]))
    rows = (
        await mt.datasets.query_records(auditor, RecordQuery(dataset="globex_projects", columns=["status", "budget"]))
    ).rows
    assert rows and {r["status"] for r in rows} == {"completed"}  # the auditor's statement scopes the rows
    full = (await mt.datasets.query_records(editor, RecordQuery(dataset="globex_projects", columns=["status"]))).rows
    assert {r["status"] for r in full} > {"completed"}
    total, _ = await mt.datasets.aggregate(
        auditor, AggregateQuery(dataset="globex_projects", metrics=[Metric(fn="count")])
    )
    assert total.rows[0]["count_records"] == len(rows)
    # The same role name in the default tenant is untouched by globex statements: employee reads default budgets.
    emp = who(mt, "dee", ["employee"], department="research")
    rows = (await mt.datasets.query_records(emp, RecordQuery(dataset="projects", columns=["budget"]))).rows
    assert rows
    e = explain_dataset(mt, editor, "globex_projects", column="budget")
    assert e.decision == "DENY" and "globex-no-budget-for-plain-editors" in e.reason
    assert mt.governance.column(editor, gp, "budget", None).denies == ["globex-no-budget-for-plain-editors"]


# ------------------------------------------------------------------------------------------ host callback


async def test_host_callback_is_tenant_isolated_and_still_only_narrows(demo_dir):
    host_cfg = {
        "url": "https://host.example/authz",
        "secret": HOST_SECRET,
        "timeout_ms": 200,
        "sources": ["globex_docs"],
        "datasets": ["globex_projects"],
    }
    rt = await make_rt(demo_dir, tenant_dict(demo_dir, host=host_cfg))
    try:
        host = Host(decide=lambda r: r["id"] != REPORT)
        rt.host_authz._transport = httpx.MockTransport(host)
        _visible(rt, who(rt, "root", ["admin"]))
        assert host.requests == []  # default-tenant requests never reach the host (and never carry globex data)
        gus = who(rt, "gus", ["editor"], tenant="globex")
        vis = _visible(rt, gus)
        assert f"globex_docs:{REPORT}" not in vis and vis  # narrowed by the host
        assert {b["subject"]["tenant"] for _, b in host.requests} == {"globex"}
        assert {e["resource"]["source"] for _, b in host.requests for e in b["evaluations"]} == {"globex_docs"}
        yes = Host(decide=lambda r: True)
        rt.host_authz._transport = httpx.MockTransport(yes)
        plain = who(rt, "e", ["employee"], tenant="globex")
        assert f"globex_docs:{REPORT}" not in _visible(rt, plain)  # a yes cannot grant what the path rule denies
        assert REPORT not in {e["resource"]["id"] for _, b in yes.requests for e in b["evaluations"]}
    finally:
        await rt.close()


# ------------------------------------------------------------------------------------------ tooling agrees with live


@pytest.mark.parametrize(
    "tenant, roles, attrs",
    [
        ("default", ["employee"], {"department": "research"}),
        ("default", ["intern"], {}),
        ("default", ["admin"], {"account": "suspended"}),
        ("globex", ["employee"], {}),
        ("globex", ["editor"], {}),
        ("globex", ["auditor"], {}),
        ("globex", ["manager"], {}),
    ],
)
async def test_simulate_and_explain_agree_with_live_decisions(mt, tenant, roles, attrs):
    p = who(mt, "p", roles, tenant=tenant, **attrs)
    sim = decisions(mt, p)
    live = _visible(mt, p)
    docs = {k.removeprefix("document "): v[0] for k, v in sim.items() if k.startswith("document ")}
    assert docs and all(
        k.split(":", 1)[0] in {s.id for s in mt.cfg.sources if mt.cfg.tenant_of(s) == tenant} for k in docs
    )
    if p.has_capability("documents:read"):
        assert {k for k, ok in docs.items() if ok} == live
    for key, ok in docs.items():
        source, uri = key.split(":", 1)
        assert (explain_resource(mt, p, uri, source_id=source).decision == "ALLOW") == ok
    for key, (ok, _) in sim.items():
        if key.startswith("dataset "):
            ds = key.split()[1]
            action = key.split("[")[1].rstrip("]")
            assert (explain_dataset(mt, p, ds, action=action).decision == "ALLOW") == ok


async def test_default_personas_and_diff_are_per_tenant(mt):
    personas = default_personas(mt.cfg)
    assert {p.name for p in personas if p.tenant == "globex"} == {f"globex:role:{r}" for r in GLOBEX_ROLES}
    assert all(p.roles[0] in mt.cfg.security.roles_for(p.tenant) for p in personas if p.user)
    assert diff(mt, mt, personas) == []


# ------------------------------------------------------------------------------------------ migration from G2


async def test_adopting_tenant_scopes_keeps_g2_decisions_and_rolls_back(demo_dir):
    from tests.security.test_governance_v2 import v2_dict

    g2_data = v2_dict(demo_dir, policies=STATEMENTS[:2])  # an existing G2 deployment
    g2 = await make_rt(demo_dir, g2_data)
    # Adopt: move the same statements under the default tenant, no other change. Same database, no re-index.
    adopted_data = copy.deepcopy(g2_data)
    adopted_data["security"]["tenants"] = {"default": {"policies": adopted_data["security"].pop("policies")}}
    adopted = await make_rt(demo_dir, adopted_data, sync=False)
    try:
        assert adopted.cfg.tenant_mode and not g2.cfg.tenant_mode
        personas = [
            Persona(p.name, p.user, p.roles, {"department": "research"}, "default" if p.user else None)
            for p in default_personas(g2.cfg)
        ]
        assert diff(g2, adopted, personas) == []  # identical decisions, documents, datasets, fields and row scopes
        with g2.db.session() as s:
            assert s.query(Resource).count() > 0
    finally:
        await adopted.close()
        await g2.close()
    # Not adopted deliberately: the G2 statements left global are rejected, never silently scoped.
    ambiguous = copy.deepcopy(g2_data)
    ambiguous["security"]["tenants"] = {"globex": {}}
    with pytest.raises(ConfigurationError, match="has no scope while security.tenants is configured"):
        config_from_dict(ambiguous, base_dir=demo_dir)
    # Roll back: remove security.tenants and put the statements back. The original G2 config still loads and runs.
    back = await make_rt(demo_dir, g2_data, sync=False)
    try:
        tom = principal_from_args(back, user="tom", roles=["intern"])  # no tenant needed outside tenant mode
        assert explain_resource(back, tom, HANDBOOK).decision == "DENY"
    finally:
        await back.close()


async def test_tenant_mode_is_off_without_security_tenants(demo_dir):
    from tests.security.test_governance_v2 import v2_dict

    rt = await make_rt(demo_dir, v2_dict(demo_dir), sync=False)
    try:
        assert rt.identity.tenants is None and not rt.cfg.tenant_mode
        p = principal_from_args(rt, user="u", roles=["employee"])  # defaults to the default tenant, as in G2
        assert p.tenant_id == "default"
        assert rt.governance.statements_for("anything") == rt.governance.statements  # every G2 statement applies
    finally:
        await rt.close()


# ------------------------------------------------------------------------------------------ CLI


def test_policy_cli_with_tenant_context(demo_dir, monkeypatch, capsys):
    import yaml

    monkeypatch.setenv("WEBMIND_JWT_SECRET", JWT_SECRET)
    data = tenant_dict(demo_dir)
    raw = yaml.safe_load((demo_dir / "webmind.yaml").read_text(encoding="utf-8"))
    data["security"]["authentication"]["jwt"]["secret"] = raw["security"]["authentication"]["jwt"]["secret"]
    data["llm"] = raw.get("llm", data["llm"])
    path = demo_dir / "webmind-tenants.yaml"
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    c = ["-c", str(path)]
    assert cli(["index", *c]) == 0  # index both tenants' sources into the file's database
    capsys.readouterr()

    assert cli(["policy", "show", *c, "--tenant", "globex", "--json"]) == 0
    shown = json.loads(capsys.readouterr().out)
    assert shown["tenant"] == "globex" and shown["role_namespace"] == "security.tenants.globex.roles"
    assert set(shown["roles"]) == set(GLOBEX_ROLES)
    assert {s["id"] for s in shown["statements"]} == {s["id"] for s in GLOBEX_STATEMENTS} | {BASELINE["id"]}
    assert {r.get("source") or r.get("dataset") for r in shown["rules"]} == {"globex_docs", "globex_projects"}
    assert cli(["policy", "show", *c, "--json"]) == 0
    assert set(json.loads(capsys.readouterr().out)["tenants"]) == {"default", "globex"}
    assert cli(["policy", "show", *c, "--tenant", "initech"]) == 2
    capsys.readouterr()

    assert cli(["policy", "validate", *c, "--tenant", "globex"]) == 0
    out = capsys.readouterr().out
    assert "tenant 'globex': 4 statement(s) (3 tenant, 1 all-tenants baseline), 3 role(s)" in out

    assert cli(["policy", "simulate", *c, "--user", "au", "--role", "auditor", "--tenant", "globex", "--json"]) == 0
    sim = {d["target"]: d["decision"] for d in json.loads(capsys.readouterr().out)}
    assert sim[f"document globex_docs:{REPORT}"] == "ALLOW" and not any("website" in k for k in sim)
    assert cli(["policy", "simulate", *c, "--user", "au", "--role", "auditor"]) == 2  # no tenant: fails closed
    assert "tenant context required" in capsys.readouterr().err

    assert (
        cli(
            [
                "policy",
                "explain",
                *c,
                "--user",
                "au",
                "--role",
                "auditor",
                "--tenant",
                "globex",
                "--resource",
                REPORT,
                "--source",
                "globex_docs",
            ]
        )
        == 0
    )
    assert "globex-auditors-read-reports" in capsys.readouterr().out

    assert cli(["policy", "diff", *c, "--against", str(path), "--tenant", "globex"]) == 0
    assert "no decision changes" in capsys.readouterr().out
