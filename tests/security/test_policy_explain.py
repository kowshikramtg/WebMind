"""G0: ``webmind policy explain`` must state exactly the decision the live API makes, and never leak
another tenant's resources or rules.

The oracle is the live API (TestClient against the demo deployment) with signed tokens for every persona
of ``examples/basic-website/verify_access_matrix.py``.
"""

from __future__ import annotations

import importlib.util
import json
import time

import jwt
import pytest
from fastapi.testclient import TestClient
from tests.conftest import DEMO, JWT_SECRET, demo_config_dict, token

from webmind.api.app import create_app
from webmind.cli.main import main as cli
from webmind.core.config import config_from_dict
from webmind.core.errors import AuthenticationError, NotFoundError, QueryValidationError
from webmind.runtime import WebMindRuntime
from webmind.security.explain import explain_dataset, explain_resource, principal_from_args
from webmind.security.identity import issue_token
from webmind.storage.models import Resource

pytestmark = pytest.mark.security


def _matrix_personas() -> dict:
    spec = importlib.util.spec_from_file_location("verify_access_matrix", DEMO / "verify_access_matrix.py")
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod.PERSONAS


PERSONAS = _matrix_personas()
assert set(PERSONAS) == {"anonymous", "evan", "dana", "alice", "ada", "sam"}  # the matrix's personas

# (dataset, field, live call kind) — every dataset of the demo, its public and protected fields, raw and aggregate.
DATASET_CASES = [
    ("projects", None, "records"),
    ("projects", "department", "records"),
    ("projects", "status", "records"),
    ("projects", "name", "records"),
    ("projects", "id", "records"),
    ("projects", "budget", "records"),
    ("projects", "department", "aggregate"),
    ("projects", "status", "aggregate"),
    ("projects", "budget", "aggregate"),
    ("monthly_metrics", None, "records"),
    ("monthly_metrics", "revenue", "records"),
    ("monthly_metrics", "department", "aggregate"),
    ("monthly_metrics", "registrations", "aggregate"),
    ("monthly_metrics", "revenue", "aggregate"),
]


@pytest.fixture
def client(runtime):
    with TestClient(create_app(runtime=runtime)) as c:
        yield c


def _headers(persona: str) -> dict[str, str]:
    spec = PERSONAS[persona]
    if spec is None:
        return {}
    return {"Authorization": f"Bearer {token(persona, spec['roles'], **spec['attributes'])}"}


def _principal(rt: WebMindRuntime, persona: str):
    spec = PERSONAS[persona]
    if spec is None:
        return principal_from_args(rt, anonymous=True)
    return principal_from_args(rt, user=persona, roles=spec["roles"], attributes=spec["attributes"])


def _resources(rt: WebMindRuntime) -> list[tuple[str, str]]:
    with rt.db.session() as s:
        return [(r.id, r.uri) for r in s.query(Resource).order_by(Resource.uri)]


def _live_query(kind: str, dataset: str, field: str | None) -> dict:
    if kind == "records":
        return {"kind": "records", "query": {"dataset": dataset, **({"columns": [field]} if field else {})}}
    if field in ("department", "status"):
        return {"kind": "aggregate", "query": {"dataset": dataset, "metrics": [{"fn": "count"}], "group_by": [field]}}
    return {"kind": "aggregate", "query": {"dataset": dataset, "metrics": [{"fn": "sum", "column": field}]}}


# ----------------------------------------------------------------------------------------- the matrix


@pytest.mark.parametrize("persona", sorted(PERSONAS))
def test_document_explanations_match_live_listing_and_direct_reads(runtime, client, persona):
    p = _principal(runtime, persona)
    listed = {i["id"] for i in client.get("/v1/resources", headers=_headers(persona)).json()["items"]}
    resources = _resources(runtime)
    assert len(resources) == 8
    for rid, uri in resources:
        exp = explain_resource(runtime, p, uri)
        try:
            runtime.resource_chunks(p, rid)
            direct = True
        except NotFoundError:
            direct = False
        assert exp.allowed == (rid in listed) == direct, (persona, uri, exp.reason)
        assert exp.decision in ("ALLOW", "DENY") and exp.reason


@pytest.mark.parametrize("persona", sorted(PERSONAS))
def test_dataset_explanations_match_live_analytics_api(runtime, client, persona):
    p = _principal(runtime, persona)
    for dataset, field, kind in DATASET_CASES:
        action = "records:read" if kind == "records" else "analytics"
        exp = explain_dataset(runtime, p, dataset, column=field, action=action)
        r = client.post("/v1/analytics/query", json=_live_query(kind, dataset, field), headers=_headers(persona))
        assert r.status_code in (200, 403), (persona, dataset, field, kind, r.text)
        assert exp.allowed == (r.status_code == 200), (persona, dataset, field, kind, exp.reason, r.text)
        if exp.allowed:  # the row scope explained is exactly the one the live query applied
            assert exp.row_scope == r.json()["table"]["applied_filters"], (persona, dataset, field, kind)


def test_token_and_explicit_claims_give_the_same_explanation(runtime):
    for persona, spec in PERSONAS.items():
        if spec is None:
            continue
        tok = token(persona, spec["roles"], **spec["attributes"])
        a = principal_from_args(runtime, token=tok)
        b = _principal(runtime, persona)
        for _, uri in _resources(runtime):
            assert explain_resource(runtime, a, uri).to_dict() == explain_resource(runtime, b, uri).to_dict()


# ----------------------------------------------------------------------------------------- specific outcomes


def test_allow_explanation_names_the_rule_its_origin_and_inherited_capability(runtime):
    p = _principal(runtime, "alice")  # reviewer → inherits employee → public
    exp = explain_resource(runtime, p, "internal/staff-handbook.html")
    assert exp.decision == "ALLOW" and "holds role ['reviewer']" in exp.reason
    assert exp.rule["roles"] == ["employee", "reviewer", "manager", "admin"]
    assert any("path_rules[0]" in n and "'^internal/'" in n for n in exp.notes)
    assert exp.principal["inherited_roles"] == ["employee", "public"]
    assert exp.steps[0].passed and "public" in exp.steps[0].detail  # documents:read comes from inherited public


def test_anonymous_is_denied_restricted_content_with_the_reason(runtime):
    exp = explain_resource(runtime, principal_from_args(runtime, anonymous=True), "internal/staff-handbook.html")
    assert exp.decision == "DENY" and exp.reason == "restricted content requires authentication"
    assert not exp.principal["authenticated"]


def test_missing_and_unknown_roles_grant_nothing(runtime):
    for roles in ([], ["ghost"]):
        p = principal_from_args(runtime, user="u1", roles=roles)
        exp = explain_resource(runtime, p, "about.html")
        assert exp.decision == "DENY" and "documents:read" in exp.reason  # no capability without a known role
        assert exp.principal["capabilities"] == []
        assert exp.principal["unknown_roles"] == roles
        ds = explain_dataset(runtime, p, "projects", action="analytics")
        assert ds.decision == "DENY" and "analytics" in ds.reason


def test_attribute_mismatch_and_missing_attribute_are_denied(runtime):
    report = "research-report-q1-2026.pdf"
    finance = principal_from_args(runtime, user="f", roles=["employee"], attributes={"department": "finance"})
    exp = explain_resource(runtime, finance, report)
    assert exp.decision == "DENY" and "requires department in" in exp.reason and "'finance'" in exp.reason
    bare = principal_from_args(runtime, user="b", roles=["employee"])
    exp = explain_resource(runtime, bare, report)
    assert exp.decision == "DENY" and "missing attributes never match" in exp.reason
    ok = principal_from_args(runtime, user="r", roles=["employee"], attributes={"department": "research"})
    assert explain_resource(runtime, ok, report).decision == "ALLOW"


def test_missing_row_filter_attribute_means_no_rows_not_all_rows(runtime, client):
    p = principal_from_args(runtime, user="nodept", roles=["employee"])
    exp = explain_dataset(runtime, p, "projects")
    assert exp.decision == "ALLOW" and "matches no rows" in exp.reason
    assert exp.row_sql in ("0 = 1", "false")  # a constant-false condition: never "all rows"
    r = client.post(
        "/v1/analytics/query",
        json={"kind": "records", "query": {"dataset": "projects"}},
        headers={"Authorization": f"Bearer {token('nodept', ['employee'])}"},
    )
    assert r.status_code == 200 and r.json()["table"]["rows"] == []


def test_protected_field_denial_names_the_field_rule(runtime):
    exp = explain_dataset(runtime, _principal(runtime, "sam"), "projects", column="budget", action="analytics")
    assert exp.decision == "DENY" and exp.reason.startswith("protected field:")
    assert exp.rule["field"]["roles"] == ["employee", "reviewer", "manager", "admin"]


def test_reviewer_row_scope_includes_department_and_date_window(runtime):
    exp = explain_dataset(runtime, _principal(runtime, "alice"), "projects")
    assert exp.decision == "ALLOW"
    assert "department = engineering (your department)" in exp.row_scope
    assert "projects.created_at >= '2026-01-01'" in exp.row_sql and "'2026-06-30'" in exp.row_sql


# ----------------------------------------------------------------------------------------- tenants and identity


def test_other_tenant_principal_sees_nothing_and_learns_nothing(runtime):
    p = principal_from_args(runtime, user="eve", tenant="acme", roles=["admin"])
    for _, uri in _resources(runtime):
        exp = explain_resource(runtime, p, uri)
        text = json.dumps(exp.to_dict()) + exp.render()
        assert exp.decision == "DENY" and exp.rule is None
        # Nothing derived from the other tenant's resource: no rule, rule origin, URL, title or tenant name.
        assert "requires" not in text and "path_rules" not in text and "rule origin" not in text
        assert "localhost:8000" not in text and "Lumen" not in text and "public_url" not in json.dumps(exp.target)
        assert "'default'" not in text and "tenant default" not in text
    for ds in ("projects", "monthly_metrics"):
        exp = explain_dataset(runtime, p, ds, action="analytics")
        assert exp.decision == "DENY" and exp.rule is None and exp.reason == "not available in your tenant"


def test_another_tenants_dataset_is_indistinguishable_from_a_missing_one(demo_dir):
    data = demo_config_dict(demo_dir)
    secret_ds = dict(data["datasets"][0], id="acme_payroll", tenant="acme")
    data["datasets"].append(secret_ds)
    rt = WebMindRuntime(config_from_dict(data, base_dir=demo_dir), llm=False, reranker=False)
    p = principal_from_args(rt, user="evan", roles=["employee"], attributes={"department": "engineering"})
    real = explain_dataset(rt, p, "acme_payroll", action="analytics").to_dict()
    fake = explain_dataset(rt, p, "no_such_dataset", action="analytics").to_dict()
    assert real["decision"] == fake["decision"] == "DENY"
    norm = lambda d: json.dumps(d).replace("acme_payroll", "X").replace("no_such_dataset", "X")  # noqa: E731
    assert norm(real) == norm(fake)  # identical apart from the id the caller typed
    acme = principal_from_args(rt, user="ann", tenant="acme", roles=["admin"])
    assert explain_dataset(rt, acme, "acme_payroll", action="analytics").decision == "ALLOW"  # its own tenant


def test_invalid_tokens_and_missing_identity_never_become_anonymous(runtime):
    with pytest.raises(AuthenticationError):
        principal_from_args(runtime, token="not-a-jwt")
    now = int(time.time())
    expired = jwt.encode({"sub": "x", "roles": ["admin"], "iat": now - 3600, "exp": now - 3000}, JWT_SECRET, "HS256")
    with pytest.raises(AuthenticationError):
        principal_from_args(runtime, token=expired)
    forged = issue_token("another-secret-" + "z" * 40, user_id="x", roles=["admin"])
    with pytest.raises(AuthenticationError):
        principal_from_args(runtime, token=forged)
    with pytest.raises(AuthenticationError, match="user id"):
        principal_from_args(runtime, roles=["admin"])  # roles without a user are not a principal
    with pytest.raises(AuthenticationError, match="tenant"):
        principal_from_args(runtime, user="x", tenant="bad tenant!")


def test_ambiguous_uri_requires_a_source(runtime):
    with runtime.db.session() as s:
        s.add(Resource(tenant_id="default", connector_id="documents", uri="about.html", access={}, links=[]))
    with pytest.raises(QueryValidationError, match="--source"):
        explain_resource(runtime, _principal(runtime, "ada"), "about.html")
    assert explain_resource(runtime, _principal(runtime, "ada"), "about.html", source_id="website").allowed


# ----------------------------------------------------------------------------------------- CLI


@pytest.fixture
def cli_config(runtime, demo_dir, monkeypatch):
    monkeypatch.setenv("WEBMIND_JWT_SECRET", JWT_SECRET)
    return str(demo_dir / "webmind.yaml")  # the same database the runtime fixture indexed


def _cli_args(persona: str) -> list[str]:
    spec = PERSONAS[persona]
    if spec is None:
        return ["--anonymous"]
    args = ["--user", persona]
    for r in spec["roles"]:
        args += ["--role", r]
    for k, v in spec["attributes"].items():
        args += ["--attr", f"{k}={v}"]
    return args


@pytest.mark.parametrize("persona", sorted(PERSONAS))
def test_cli_explanations_agree_with_the_live_api(runtime, client, cli_config, capsys, persona):
    listed = {i["url"] for i in client.get("/v1/resources", headers=_headers(persona)).json()["items"]}
    for _, uri in _resources(runtime):
        code = cli(["policy", "explain", "-c", cli_config, *_cli_args(persona), "--resource", uri, "--json"])
        out = json.loads(capsys.readouterr().out)
        assert code == (0 if out["decision"] == "ALLOW" else 1)
        assert (out["decision"] == "ALLOW") == (out["target"]["public_url"] in listed), (persona, uri)
    for dataset, field, kind in DATASET_CASES:
        action = "records:read" if kind == "records" else "analytics"
        extra = ["--column", field] if field else []
        code = cli(
            [
                "policy",
                "explain",
                "-c",
                cli_config,
                *_cli_args(persona),
                "--dataset",
                dataset,
                *extra,
                "--action",
                action,
                "--json",
            ]  # fmt: skip
        )
        out = json.loads(capsys.readouterr().out)
        r = client.post("/v1/analytics/query", json=_live_query(kind, dataset, field), headers=_headers(persona))
        assert (code == 0) == (out["decision"] == "ALLOW") == (r.status_code == 200), (persona, dataset, field, kind)


def test_cli_text_output_exit_codes_and_input_errors(runtime, cli_config, capsys):
    assert cli(["policy", "explain", "-c", cli_config, "--anonymous", "--resource", "about.html"]) == 0
    assert capsys.readouterr().out.startswith("Decision: ALLOW")
    assert (
        cli(["policy", "explain", "-c", cli_config, "--anonymous", "--resource", "internal/staff-handbook.html"]) == 1
    )
    assert "Decision: DENY" in capsys.readouterr().out
    assert cli(["policy", "explain", "-c", cli_config, "--role", "admin", "--resource", "about.html"]) == 2
    assert "user id" in capsys.readouterr().err
    assert cli(["policy", "explain", "-c", cli_config, "--anonymous", "--resource", "a", "--column", "x"]) == 2
    capsys.readouterr()
    assert cli(["policy", "explain", "-c", cli_config, "--token", "garbage", "--resource", "about.html"]) == 2
    assert "error:" in capsys.readouterr().err
    code = cli(
        [
            "policy",
            "explain",
            "-c",
            cli_config,
            "--user",
            "m",
            "--role",
            "employee",
            "--attr",
            "department=research",
            "--attr",
            "department=engineering",
            "--resource",
            "research-report-q1-2026.pdf",
            "--json",
        ]  # fmt: skip
    )
    out = json.loads(capsys.readouterr().out)
    assert code == 0 and out["principal"]["attributes"] == {"department": ["research", "engineering"]}
