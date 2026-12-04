"""G2: governance engine v2 (policy_model: 2) through the live authorization paths."""

from __future__ import annotations

import copy
import hashlib
import hmac
import json
import threading
import time
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text, update
from tests.conftest import JWT_SECRET, demo_config_dict, token

from webmind.api.app import create_app
from webmind.cli.main import main as cli
from webmind.core.config import config_from_dict
from webmind.core.config_service import ConfigService
from webmind.core.errors import AuthorizationError, ConfigurationError, NotFoundError
from webmind.intelligence.analytics import AggregateQuery, Filter, RecordQuery
from webmind.runtime import WebMindRuntime
from webmind.security.explain import explain_dataset, explain_resource, principal_from_args
from webmind.security.policy_tools import Persona, diff
from webmind.storage.models import AuditEvent, Resource

pytestmark = pytest.mark.security

HANDBOOK = "internal/staff-handbook.html"
REPORT = "research-report-q1-2026.pdf"
HOST_SECRET = "host-callback-secret-" + "h" * 32

STATEMENTS = [
    {
        "id": "no-handbook-for-interns",
        "effect": "deny",
        "description": "interns do not read the staff handbook",
        "subjects": {"roles": ["intern"], "exact": True},
        "resources": {"sources": ["website"], "paths": ["^internal/"]},
        "except": {"users": ["ivy"]},
    },
    {
        "id": "no-budget-for-interns",
        "effect": "deny",
        "subjects": {"roles": ["intern"], "exact": True},
        "resources": {"datasets": ["projects"], "columns": ["budget"]},
    },
    {
        "id": "cleared-staff-read-private-projects",
        "effect": "allow",
        "subjects": {"roles": ["employee"]},
        "conditions": [{"attribute": "clearance", "op": "eq", "value": "high"}],
        "resources": {"datasets": ["projects_private"]},
    },
    {
        "id": "own-department-private-projects",
        "effect": "allow",
        "subjects": {"roles": ["employee"]},
        "resources": {"datasets": ["projects_private"]},
        "rows": {"all": [{"column": "department", "op": "eq", "principal": "department"}]},
    },
    {
        "id": "hide-planned-private-projects",
        "effect": "deny",
        "subjects": {"roles": ["employee"]},
        "resources": {"datasets": ["projects_private"]},
        "rows": {"all": [{"column": "status", "op": "eq", "value": "planned"}]},
        "except": {"roles": ["admin"]},
    },
]


def v2_dict(demo_dir: Path, *, policies=None, host=None, model: int = 2) -> dict:
    data = demo_config_dict(demo_dir)
    data["policy_model"] = model
    data["security"]["roles"]["intern"] = {"inherits": ["employee"]}
    private = copy.deepcopy(next(d for d in data["datasets"] if d["id"] == "projects"))
    private.update(id="projects_private", access={"visibility": "restricted", "roles": ["admin"]})
    private.pop("row_filters", None)
    private.pop("date_window", None)
    private["columns"] = [{k: v for k, v in c.items() if k != "access"} for c in private["columns"]]
    data["datasets"].append(private)
    if model == 2:
        data["security"]["policies"] = copy.deepcopy(STATEMENTS if policies is None else policies)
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
async def v2(demo_dir):
    rt = await make_rt(demo_dir, v2_dict(demo_dir))
    yield rt
    await rt.close()


def who(rt, user=None, roles=(), **attrs):
    if user is None:
        return principal_from_args(rt, anonymous=True)
    return principal_from_args(rt, user=user, roles=list(roles), attributes=attrs)


def hdr(user, roles, **attrs):
    return {"Authorization": f"Bearer {token(user, list(roles), **attrs)}"}


def _rid(rt, uri):
    with rt.db.session() as s:
        return s.query(Resource.id).filter(Resource.uri == uri).scalar()


# ----------------------------------------------------------------------------------------- configuration contract


def test_v2_keys_under_model_1_are_rejected_not_ignored(demo_dir):
    data = v2_dict(demo_dir, model=1)
    data["security"]["policies"] = copy.deepcopy(STATEMENTS[:1])
    with pytest.raises(ConfigurationError, match="need `policy_model: 2`"):
        config_from_dict(data, base_dir=demo_dir)


@pytest.mark.parametrize(
    ("mutate", "match"),
    [
        (lambda d: d["security"]["roles"].update(a={"inherits": ["b"]}, b={"inherits": ["a"]}), "circular role"),
        (lambda d: d["security"]["policies"][0]["resources"].update(sources=["nope"]), "unknown source 'nope'"),
        (lambda d: d["security"]["policies"][1]["resources"].update(columns=["salary"]), "unknown column"),
        (lambda d: d["security"]["policies"][2].update({"except": {"users": ["x"]}}), "except is only valid on deny"),
        (lambda d: d["security"]["policies"][2]["subjects"].update(users=["u1"]), "need a reason"),
        (
            lambda d: d["security"]["policies"][0].update(rows={"all": [{"column": "x", "op": "eq", "value": 1}]}),
            "rows apply",
        ),
        (lambda d: d["security"]["policies"].append(copy.deepcopy(d["security"]["policies"][0])), "must be unique"),
        (lambda d: d["security"]["policies"][2]["conditions"].append({"attribute": "a", "op": "eq"}), "exactly one of"),
        (
            lambda d: d["security"].update(
                host_authorization={"url": "https://h/x", "secret": "short", "sources": ["website"]}
            ),
            "at least 32",
        ),
    ],
)
def test_invalid_v2_policies_fail_validation(demo_dir, mutate, match):
    data = v2_dict(demo_dir)
    mutate(data)
    with pytest.raises(ConfigurationError, match=match):
        config_from_dict(data, base_dir=demo_dir)


def test_model_1_tolerates_role_cycles_with_a_warning(demo_dir):
    data = v2_dict(demo_dir, model=1)
    data["security"]["roles"].update(a={"inherits": ["b"]}, b={"inherits": ["a"]})
    cfg = config_from_dict(data, base_dir=demo_dir)
    assert any("circular inheritance" in f.message for f in ConfigService.check(cfg))


# ----------------------------------------------------------------------------------------- compatibility


async def test_demo_decisions_are_identical_under_model_1_and_model_2_without_statements(demo_dir):
    """The demo lists roles explicitly, so model 2 (rules with inheritance, no statements) changes nothing."""
    data1 = demo_config_dict(demo_dir)
    one = await make_rt(demo_dir, data1)
    data2 = demo_config_dict(demo_dir) | {"policy_model": 2}
    two = WebMindRuntime(config_from_dict(data2, base_dir=demo_dir), llm=False, reranker=False)
    personas = [
        Persona("anonymous", None, (), {}),
        Persona("evan", "evan", ("employee",), {"department": "engineering"}),
        Persona("dana", "dana", ("employee",), {"department": "research"}),
        Persona(
            "alice", "alice", ("reviewer",),
            {"department": "engineering", "review_from": "2026-01-01", "review_to": "2026-06-30"},
        ),
        Persona("ada", "ada", ("admin",), {}),
        Persona("sam", "sam", ("student",), {}),
    ]  # fmt: skip
    try:
        assert diff(one, two, personas) == []  # documents, datasets, fields and row scopes
    finally:
        await one.close()
        two.db.dispose()


async def test_inheritance_is_the_model_2_change_and_diff_reports_it(demo_dir):
    one = await make_rt(demo_dir, v2_dict(demo_dir, model=1))
    two = WebMindRuntime(config_from_dict(v2_dict(demo_dir, policies=[]), base_dir=demo_dir), llm=False, reranker=False)
    try:
        rows = diff(one, two, [Persona("intern", "tom", ("intern",), {"department": "engineering"})])
    finally:
        await one.close()
        two.db.dispose()
    changed = {r.target for r in rows}
    assert f"document website:{HANDBOOK}" in changed  # intern inherits employee: the staff rule now admits them
    assert all(r.after for r in rows if not r.target.startswith("rows "))  # inheritance only ever widens


# ----------------------------------------------------------------------------------------- inheritance, statements


async def test_inherited_roles_satisfy_rules_and_exact_denies_and_excepts_apply(v2):
    manager = who(v2, "mo", ["manager"])  # manager -> reviewer -> employee
    assert explain_resource(v2, manager, HANDBOOK).decision == "ALLOW"
    tom = who(v2, "tom", ["intern"], department="engineering")
    e = explain_resource(v2, tom, HANDBOOK)
    assert e.decision == "DENY" and e.reason == "denied by statement 'no-handbook-for-interns'"
    assert explain_resource(v2, who(v2, "ivy", ["intern"]), HANDBOOK).decision == "ALLOW"  # excepted user
    assert explain_resource(v2, tom, "about.html").decision == "ALLOW"  # the deny only covers its paths


async def test_deny_overrides_allow_regardless_of_order(demo_dir):
    allow_all = {
        "id": "a-allow",
        "effect": "allow",
        "subjects": {"roles": ["intern"]},
        "resources": {"sources": ["website"]},
    }
    for order in (STATEMENTS[:1] + [allow_all], [allow_all] + STATEMENTS[:1]):
        rt = await make_rt(demo_dir, v2_dict(demo_dir, policies=order))  # indexed: never "not found"
        try:
            e = explain_resource(rt, who(rt, "tom", ["intern"]), HANDBOOK)
            assert e.decision == "DENY" and e.reason == "denied by statement 'no-handbook-for-interns'"
            assert "a-allow" in " ".join(e.notes)  # the allow matched too; the deny still wins
        finally:
            await rt.close()


async def test_expired_statements_stop_applying(demo_dir):
    expired = dict(STATEMENTS[0], expires="2020-01-01", reason="temporary freeze")
    rt = await make_rt(demo_dir, v2_dict(demo_dir, policies=[expired]))
    try:
        e = explain_resource(rt, who(rt, "tom", ["intern"]), HANDBOOK)
        assert e.decision == "ALLOW" and any("expired on 2020-01-01" in s.detail for s in e.steps)
        assert any("expired" in f.message for f in ConfigService.check(rt.cfg))
    finally:
        await rt.close()


# ----------------------------------------------------------------------------------------- attributes (ABAC)


async def test_conditions_need_verified_matching_attributes(v2):
    q = RecordQuery(dataset="projects_private")
    ok = who(v2, "c", ["employee"], clearance="high", department="research")
    table = await v2.datasets.query_records(ok, q)
    assert len(table.rows) > 0 and {r["department"] for r in table.rows} > {"research"}  # clearance: all departments
    for attrs in ({"clearance": "low"}, {}, {"clearance": ""}, {"clearance": ["low", "medium"]}):
        p = who(v2, "c", ["employee"], **attrs)
        table = await v2.datasets.query_records(p, q)  # still allowed by the department-scoped statement...
        assert table.rows == []  # ...but with no department attribute it admits no row (never "all rows")


async def test_attributes_cannot_be_spoofed_without_a_valid_token(v2):
    with TestClient(create_app(runtime=v2)) as client:
        forged = token("eve", ["employee"], clearance="high").rsplit(".", 1)[0] + ".forged"
        r = client.post(
            "/v1/analytics/query",
            json={"kind": "records", "query": {"dataset": "projects_private"}},
            headers={"Authorization": f"Bearer {forged}"},
        )
        assert r.status_code == 401  # never downgraded to anonymous or trusted
        r = client.post("/v1/analytics/query", json={"kind": "records", "query": {"dataset": "projects_private"}})
        assert r.status_code == 403  # anonymous: no records capability


# ----------------------------------------------------------------------------------------- query time


async def test_model_2_never_reads_the_stored_snapshot(v2):
    with v2.db.session() as s:
        s.execute(update(Resource).values(access={"visibility": "public", "roles": [], "attributes": {}}))
    anon = who(v2)
    assert all("internal" not in (r["url"] or "") for r in v2.list_resources(anon))
    with pytest.raises(NotFoundError):
        v2.resource_chunks(anon, _rid(v2, HANDBOOK))
    hits = await v2.retriever.search(anon, "staff handbook leave policy expense")
    assert all("internal" not in (h.url or "") for h in hits)


async def test_a_policy_change_applies_on_the_next_start_without_reindexing(demo_dir):
    rt = await make_rt(demo_dir, v2_dict(demo_dir, policies=[]))
    tom = who(rt, "tom", ["intern"])
    assert explain_resource(rt, tom, HANDBOOK).decision == "ALLOW"
    await rt.close()
    rt = await make_rt(demo_dir, v2_dict(demo_dir), sync=False)  # restart with the deny; no sync, no re-index
    try:
        assert explain_resource(rt, who(rt, "tom", ["intern"]), HANDBOOK).decision == "DENY"
        assert HANDBOOK not in {r["url"].split("8000/")[-1] for r in rt.list_resources(who(rt, "tom", ["intern"]))}
    finally:
        await rt.close()


# ----------------------------------------------------------------------------------------- every retrieval path


async def test_document_decisions_hold_on_every_retrieval_path(v2):
    intern, staff = hdr("tom", ["intern"], department="engineering"), hdr("mo", ["employee"], department="engineering")
    q = "staff handbook leave policy expense travel"
    with TestClient(create_app(runtime=v2)) as client:

        def leaks(h) -> set[str]:
            out = set()
            for name, r in {
                "search": client.post("/v1/search", json={"query": q}, headers=h),
                "chat": client.post("/v1/chat", json={"message": f"What does the {q} say?"}, headers=h),
                "stream": client.post("/v1/chat/stream", json={"message": f"What does the {q} say?"}, headers=h),
                "navigate": client.post("/v1/chat", json={"message": "Where is the staff handbook?"}, headers=h),
                "resources": client.get("/v1/resources", headers=h),
            }.items():
                if "staff-handbook" in r.text.replace("staff handbook", ""):
                    out.add(name)
            return out

        assert leaks(intern) == set()
        assert {"search", "resources"} <= leaks(staff)
    with pytest.raises(NotFoundError):
        v2.resource_chunks(who(v2, "tom", ["intern"]), _rid(v2, HANDBOOK))
    assert v2.resource_chunks(who(v2, "mo", ["employee"]), _rid(v2, HANDBOOK))


# ----------------------------------------------------------------------------------------- datasets, rows, fields


async def test_column_denial_holds_on_every_query_part(v2):
    tom = who(v2, "tom", ["intern"], department="engineering")
    budget_queries = [
        ("records", RecordQuery(dataset="projects", columns=["budget"])),
        ("records", RecordQuery(dataset="projects", filters=[Filter(column="budget", op="gt", value=1)])),
        ("records", RecordQuery(dataset="projects", order_by="budget")),
        ("aggregate", AggregateQuery(dataset="projects", metrics=[{"fn": "sum", "column": "budget"}])),
        ("aggregate", AggregateQuery(dataset="projects", metrics=[{"fn": "count"}], filters=[Filter(column="budget", op="gt", value=1)])),
    ]  # fmt: skip
    for kind, q in budget_queries:
        with pytest.raises(AuthorizationError, match="budget"):
            await (v2.datasets.query_records(tom, q) if kind == "records" else v2.datasets.aggregate(tom, q))
    table = await v2.datasets.query_records(tom, RecordQuery(dataset="projects"))
    assert "budget" not in table.columns  # hidden from the default projection, not an error
    ok = await v2.datasets.query_records(
        who(v2, "mo", ["employee"], department="engineering"), RecordQuery(dataset="projects", columns=["budget"])
    )
    assert ok.rows


async def test_row_statements_union_allows_and_subtract_denies(v2):
    q = RecordQuery(dataset="projects_private", columns=["department", "status"])
    research = await v2.datasets.query_records(who(v2, "d", ["employee"], department="research"), q)
    assert research.rows and {r["department"] for r in research.rows} == {"research"}
    assert "planned" not in {r["status"] for r in research.rows}  # removed by the deny scope
    admin = await v2.datasets.query_records(who(v2, "a", ["admin"]), q)
    assert "planned" in {r["status"] for r in admin.rows}  # rule allows all rows; admin is excepted from the deny
    assert len(admin.rows) > len(research.rows)


async def test_row_predicate_values_are_bound_not_executed(v2):
    q = RecordQuery(dataset="projects_private")
    p = who(v2, "x", ["employee"], department="research' OR '1'='1")
    assert (await v2.datasets.query_records(p, q)).rows == []


async def test_missing_attribute_in_a_deny_scope_removes_every_row(demo_dir):
    deny = {
        "id": "deny-other-departments",
        "effect": "deny",
        "subjects": {"roles": ["admin"]},
        "resources": {"datasets": ["projects_private"]},
        "rows": {"all": [{"column": "department", "op": "eq", "principal": "blocked_department"}]},
    }
    rt = await make_rt(demo_dir, v2_dict(demo_dir, policies=[deny]), sync=False)
    try:
        q = RecordQuery(dataset="projects_private")
        assert (await rt.datasets.query_records(who(rt, "a", ["admin"]), q)).rows == []  # fail closed
        blocked = await rt.datasets.query_records(who(rt, "a", ["admin"], blocked_department="research"), q)
        assert blocked.rows and "research" not in {r["department"] for r in blocked.rows}
    finally:
        await rt.close()


# ----------------------------------------------------------------------------------------- native ACL and labels


def _site(base: Path) -> None:
    site = base / "acl-site"
    site.mkdir()
    (site / "pay.html").write_text(
        '<html><head><title>Pay</title><meta name="webmind:acl:groups" content="payroll">'
        '<meta name="webmind:label:dept" content="hr"></head><body><p>Payroll calendar zanzibar.</p></body></html>'
    )
    (site / "hr-news.html").write_text(
        '<html><head><title>HR news</title><meta name="webmind:label:dept" content="hr"></head>'
        "<body><p>HR newsletter zanzibar.</p></body></html>"
    )


async def test_native_acl_narrows_and_labels_drive_conditions(demo_dir):
    _site(demo_dir)
    data = v2_dict(demo_dir, policies=[
        {"id": "dept-labelled", "effect": "allow", "subjects": {"roles": ["employee"]},
         "conditions": [{"attribute": "department", "op": "eq", "label": "dept"}],
         "resources": {"sources": ["intranet"]}},
    ])  # fmt: skip
    data["sources"].append(
        {"id": "intranet", "type": "filesystem", "path": "./acl-site", "patterns": ["*.html"],
         "access": {"visibility": "restricted", "roles": ["admin"]}}
    )  # fmt: skip
    rt = await make_rt(demo_dir, data)
    try:
        with rt.db.session() as s:
            native = dict(s.query(Resource.uri, Resource.native).filter(Resource.connector_id == "intranet").all())
        assert native["pay.html"] == {"acl": {"groups": ["payroll"]}, "labels": {"dept": "hr"}}
        hr = who(rt, "h", ["employee"], department="hr")
        assert explain_resource(rt, hr, "hr-news.html").decision == "ALLOW"  # label condition matches
        e = explain_resource(rt, hr, "pay.html")
        assert e.decision == "DENY" and "native ACL" in e.reason  # allowed by statement, narrowed by the ACL
        assert (
            explain_resource(rt, who(rt, "h", ["employee"], department="hr", groups=["payroll"]), "pay.html").decision
            == "ALLOW"
        )
        assert (
            explain_resource(rt, who(rt, "e", ["employee"], department="engineering"), "hr-news.html").decision
            == "DENY"
        )
        assert explain_resource(rt, who(rt, "e", ["admin"]), "pay.html").decision == "DENY"  # even the rule's role
        assert any("labels come from document content" in f.message for f in ConfigService.check(rt.cfg))
    finally:
        await rt.close()


async def test_resources_indexed_before_native_metadata_are_read_once(demo_dir):
    rt = await make_rt(demo_dir, v2_dict(demo_dir, policies=[]))
    with rt.db.session() as s:
        s.execute(update(Resource).values(native=None))  # as after migration 0003
        chunks_before = s.execute(text("SELECT count(*) FROM chunks")).scalar()
    reports = await rt.sync()
    with rt.db.session() as s:
        assert s.query(Resource).filter(Resource.native.is_(None)).count() == 0
        assert s.execute(text("SELECT count(*) FROM chunks")).scalar() == chunks_before
    assert all(r.new == r.changed == 0 for r in reports)  # re-read, not re-indexed
    await rt.close()


# ----------------------------------------------------------------------------------------- host callback


class Host:
    """A host authorization endpoint (mock transport) recording every request."""

    def __init__(self, decide=lambda item: True, mode="ok"):
        self.decide, self.mode, self.requests = decide, mode, []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        self.requests.append((dict(request.headers), body))
        if self.mode == "timeout":
            raise httpx.ReadTimeout("slow host", request=request)
        if self.mode == "500":
            return httpx.Response(500)
        if self.mode == "garbage":
            return httpx.Response(200, text="not json")
        answers = [{"decision": bool(self.decide(e["resource"]))} for e in body["evaluations"]]
        rid = body["request_id"]
        if self.mode == "wrong-id":
            rid = "0" * 32
        if self.mode == "short":
            answers = answers[:-1] or []
        if self.mode == "extra":
            answers = [*answers, {"decision": True}]
        if self.mode == "string":
            answers = [{"decision": "true"} for _ in answers]
        return httpx.Response(200, json={"request_id": rid, "evaluations": answers})


HOST_CFG = {
    "url": "https://host.example/authz",
    "secret": HOST_SECRET,
    "timeout_ms": 200,
    "sources": ["website"],
    "datasets": ["projects"],
}


@pytest.fixture
async def hosted(demo_dir):
    rt = await make_rt(demo_dir, v2_dict(demo_dir, policies=[], host=dict(HOST_CFG)))
    yield rt
    await rt.close()


def _plug(rt, host: Host) -> Host:
    rt.host_authz._transport = httpx.MockTransport(host)
    return host


async def test_host_can_narrow_and_is_never_asked_about_policy_denied_resources(hosted):
    host = _plug(hosted, Host(decide=lambda r: r["id"] != "about.html"))
    mo = who(hosted, "mo", ["employee"])
    listed = {r["url"].rsplit("/", 1)[-1] for r in hosted.list_resources(mo)}
    assert "about.html" not in listed and "index.html" in listed and "staff-handbook.html" in listed
    asked_sources = {e["resource"]["source"] for _, body in host.requests for e in body["evaluations"]}
    assert asked_sources == {"website"}  # the documents source is not host-checked
    anon = who(hosted)
    yes_man = _plug(hosted, Host(decide=lambda r: True))  # a host that says yes to everything...
    listed = {r["url"].rsplit("/", 1)[-1] for r in hosted.list_resources(anon)}
    assert "staff-handbook.html" not in listed  # ...still cannot grant what policy denies
    asked = [e["resource"]["id"] for _, body in yes_man.requests for e in body["evaluations"]]
    assert asked and HANDBOOK not in asked  # policy-denied resources are never even sent to the host
    headers, body = host.requests[0]
    sig = hmac.new(
        HOST_SECRET.encode(), json.dumps(body, separators=(",", ":"), sort_keys=True).encode(), hashlib.sha256
    )
    assert headers["x-webmind-signature"] == f"sha256={sig.hexdigest()}"
    assert body["subject"] == {
        "type": "user",
        "id": "mo",
        "tenant": "default",
        "authenticated": True,
        "roles": ["employee"],
    }


@pytest.mark.parametrize("mode", ["timeout", "500", "garbage", "wrong-id", "short", "extra", "string"])
async def test_every_host_failure_denies_the_checked_resources(hosted, mode):
    _plug(hosted, Host(mode=mode))
    mo = who(hosted, "mo", ["employee"])
    listed = {r["source"] for r in hosted.list_resources(mo)}
    assert "website" not in listed and "documents" in listed  # only the host-checked source is affected
    with pytest.raises(NotFoundError):
        hosted.resource_chunks(mo, _rid(hosted, "about.html"))
    with pytest.raises(AuthorizationError, match="fail closed"):
        hosted.datasets.authorize(mo, hosted.cfg.dataset("projects"), "analytics")
    with hosted.db.session() as s:
        events = s.query(AuditEvent).filter(AuditEvent.action == "host_authz").all()
    assert events and all(e.decision == "error" for e in events)


async def test_host_revocation_applies_to_the_next_request(hosted):
    allowed = {"value": True}
    _plug(hosted, Host(decide=lambda r: allowed["value"]))
    mo = who(hosted, "mo", ["employee"])
    assert hosted.resource_chunks(mo, _rid(hosted, "about.html"))
    allowed["value"] = False  # no caching: the next request sees the revocation
    with pytest.raises(NotFoundError):
        hosted.resource_chunks(mo, _rid(hosted, "about.html"))


async def test_a_real_slow_host_times_out_within_the_bound(demo_dir):
    import http.server

    class Slow(http.server.BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            time.sleep(2)
            self.send_response(200)
            self.end_headers()

        def log_message(self, *a):  # noqa: ANN002
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Slow)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    host = dict(HOST_CFG, url=f"http://127.0.0.1:{server.server_address[1]}/authz", timeout_ms=150)
    rt = await make_rt(demo_dir, v2_dict(demo_dir, policies=[], host=host))
    try:
        started = time.monotonic()
        with pytest.raises(NotFoundError):
            rt.resource_chunks(who(rt, "mo", ["employee"]), _rid(rt, "about.html"))
        assert time.monotonic() - started < 1.5  # bounded by timeout_ms, not by the host
    finally:
        await rt.close()
        server.shutdown()


async def test_explain_shows_host_results(hosted):
    _plug(hosted, Host(decide=lambda r: False))
    e = explain_resource(hosted, who(hosted, "mo", ["employee"]), "about.html")
    assert e.decision == "DENY" and e.reason == "the host application denied it"
    assert any(s.check == "host authorization" and not s.passed for s in e.steps)
    e = explain_dataset(hosted, who(hosted, "mo", ["employee"]), "projects", action="analytics")
    assert e.decision == "DENY" and "host application denied" in e.reason


# ----------------------------------------------------------------------------------------- explain == live API


PERSONAS = {
    "anon": None,
    "tom-intern": (["intern"], {"department": "engineering"}),
    "ivy-intern": (["intern"], {}),
    "dana-research": (["employee"], {"department": "research"}),
    "cleared": (["employee"], {"clearance": "high", "department": "finance"}),
    "ada-admin": (["admin"], {}),
}
DATASET_CASES = [
    ("projects", None, "records"), ("projects", "budget", "records"), ("projects", "budget", "aggregate"),
    ("projects_private", None, "records"), ("projects_private", "status", "aggregate"),
]  # fmt: skip


@pytest.mark.parametrize("persona", sorted(PERSONAS))
async def test_v2_explanations_match_the_live_api(v2, persona):
    spec = PERSONAS[persona]
    user = persona.split("-")[0]
    p = who(v2) if spec is None else who(v2, user, spec[0], **spec[1])
    h = {} if spec is None else hdr(user, spec[0], **spec[1])
    with TestClient(create_app(runtime=v2)) as client:
        listed = {i["id"] for i in client.get("/v1/resources", headers=h).json()["items"]}
        with v2.db.session() as s:
            resources = [(r.id, r.uri) for r in s.query(Resource)]
        for rid, uri in resources:
            e = explain_resource(v2, p, uri)
            try:
                v2.resource_chunks(p, rid)
                direct = True
            except NotFoundError:
                direct = False
            assert e.allowed == (rid in listed) == direct, (persona, uri, e.reason)
        for ds, field, kind in DATASET_CASES:
            body = (
                {"kind": "records", "query": {"dataset": ds, **({"columns": [field]} if field else {})}}
                if kind == "records"
                else {"kind": "aggregate", "query": {"dataset": ds, "metrics": [{"fn": "count"}], "group_by": [field]}}
                if field == "status"
                else {"kind": "aggregate", "query": {"dataset": ds, "metrics": [{"fn": "sum", "column": field}]}}
            )
            r = client.post("/v1/analytics/query", json=body, headers=h)
            e = explain_dataset(v2, p, ds, column=field, action="records:read" if kind == "records" else "analytics")
            assert e.allowed == (r.status_code == 200), (persona, ds, field, kind, e.reason, r.text)
            if e.allowed:
                assert e.row_scope == r.json()["table"]["applied_filters"], (persona, ds, field, kind)


# ----------------------------------------------------------------------------------------- tenants


async def test_statements_and_resources_never_cross_tenants(v2):
    eve = principal_from_args(v2, user="eve", tenant="acme", roles=["admin"])
    assert v2.list_resources(eve) == []
    e = explain_resource(v2, eve, HANDBOOK)
    text = json.dumps(e.to_dict()) + e.render()
    assert e.decision == "DENY" and "no-handbook" not in text and "localhost:8000" not in text
    with pytest.raises(AuthorizationError, match="tenant mismatch"):
        v2.datasets.authorize(eve, v2.cfg.dataset("projects_private"), "records:read")


# ----------------------------------------------------------------------------------------- migration and rollback


async def test_enable_then_roll_back_restores_model_1_decisions(demo_dir, tmp_path):
    baseline = await make_rt(demo_dir, v2_dict(demo_dir, model=1))
    tom = who(baseline, "tom", ["intern"])
    before = explain_resource(baseline, tom, HANDBOOK).decision
    await baseline.close()
    enabled = await make_rt(demo_dir, v2_dict(demo_dir), sync=False)
    assert explain_resource(enabled, who(enabled, "tom", ["intern"]), HANDBOOK).decision == "DENY"
    await enabled.close()
    leftover = v2_dict(demo_dir, model=1)
    leftover["security"]["policies"] = copy.deepcopy(STATEMENTS)  # rolled back the key but not the statements
    with pytest.raises(ConfigurationError, match="need `policy_model: 2`"):
        config_from_dict(leftover, base_dir=demo_dir)
    rolled_back = await make_rt(demo_dir, v2_dict(demo_dir, model=1), sync=False)  # same database, no re-index
    try:
        assert explain_resource(rolled_back, who(rolled_back, "tom", ["intern"]), HANDBOOK).decision == before
    finally:
        await rolled_back.close()


# ----------------------------------------------------------------------------------------- CLI


def test_policy_cli_show_validate_simulate_diff(runtime, demo_dir, monkeypatch, capsys):
    import yaml

    monkeypatch.setenv("WEBMIND_JWT_SECRET", JWT_SECRET)
    data = yaml.safe_load((demo_dir / "webmind.yaml").read_text(encoding="utf-8"))
    data["security"]["roles"]["intern"] = {"inherits": ["employee"]}
    v1 = demo_dir / "webmind.yaml"
    v1.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    data2 = dict(data, policy_model=2)
    data2["security"] = dict(data["security"], policies=copy.deepcopy(STATEMENTS[:1]))
    v2file = demo_dir / "webmind-v2.yaml"
    v2file.write_text(yaml.safe_dump(data2, sort_keys=False), encoding="utf-8")

    assert cli(["policy", "show", "-c", str(v2file), "--json"]) == 0
    shown = json.loads(capsys.readouterr().out)
    assert shown["policy_model"] == 2 and shown["statements"][0]["id"] == "no-handbook-for-interns"
    assert "except" in shown["statements"][0] and shown["roles"]["intern"]["inherited_roles"] == ["employee", "public"]
    assert cli(["policy", "validate", "-c", str(v2file)]) == 0 and "policy valid" in capsys.readouterr().out
    assert cli(["policy", "simulate", "-c", str(v2file), "--user", "tom", "--role", "intern", "--json"]) == 0
    sim = {d["target"]: d for d in json.loads(capsys.readouterr().out)}
    assert sim[f"document website:{HANDBOOK}"]["decision"] == "DENY"
    personas = demo_dir / "personas.yaml"
    personas.write_text("- {name: tom, user: tom, roles: [intern]}\n", encoding="utf-8")
    assert cli(["policy", "diff", "-c", str(v1), "--against", str(v2file), "--personas", str(personas)]) == 1
    out = capsys.readouterr().out
    assert "field projects.budget: DENY -> ALLOW" in out  # inheritance: intern inherits employee's field rule
    assert HANDBOOK not in out  # the deny statement keeps the handbook denied, so it is not a change
    assert cli(["policy", "diff", "-c", str(v1), "--policy-model", "2", "--personas", str(personas)]) == 1
    out = capsys.readouterr().out  # the same file under model 2 without statements: the handbook opens up
    assert f"document website:{HANDBOOK}: DENY -> ALLOW" in out and "field projects.budget: DENY -> ALLOW" in out
    assert cli(["policy", "diff", "-c", str(v2file), "--against", str(v2file), "--personas", str(personas)]) == 0
    assert "no decision changes" in capsys.readouterr().out


async def test_inheriting_an_exempt_role_never_lifts_row_restrictions(demo_dir):
    """reviewer inherits employee, and employee is in the date window's unless_roles. Exemptions match assigned
    roles only, so a model 2 reviewer keeps exactly the model 1 department and date-window scope."""
    alice = {"department": "engineering", "review_from": "2026-01-01", "review_to": "2026-06-30"}
    scopes = []
    for model in (1, 2):
        rt = await make_rt(demo_dir, v2_dict(demo_dir, model=model, policies=[]), sync=False)
        try:
            table = await rt.datasets.query_records(
                who(rt, "alice", ["reviewer"], **alice), RecordQuery(dataset="projects")
            )
            scopes.append((table.applied_filters, sorted(map(str, (r["id"] for r in table.rows)))))
        finally:
            await rt.close()
    assert scopes[0] == scopes[1]
    assert any("permitted window" in n for n in scopes[1][0])  # the window still applies under model 2


async def test_except_roles_are_exact_so_inheritance_never_lifts_a_deny(demo_dir):
    deny = {
        "id": "deny-handbook-except-reviewers",
        "effect": "deny",
        "subjects": {"roles": ["employee"]},
        "resources": {"sources": ["website"], "paths": ["^internal/"]},
        "except": {"roles": ["reviewer"]},
    }
    rt = await make_rt(demo_dir, v2_dict(demo_dir, policies=[deny]))  # indexed: never "not found"
    try:
        assert explain_resource(rt, who(rt, "r", ["reviewer"]), HANDBOOK).decision == "ALLOW"  # excepted directly
        e = explain_resource(rt, who(rt, "m", ["manager"]), HANDBOOK)  # manager inherits reviewer: still denied
        assert e.decision == "DENY" and e.reason == "denied by statement 'deny-handbook-except-reviewers'"
    finally:
        await rt.close()
