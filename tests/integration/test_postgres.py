"""PostgreSQL + pgvector integration (runs in CI; set WEBMIND_TEST_POSTGRES_URL locally).

Example: postgresql+psycopg://postgres:webmind@localhost:5432/postgres
"""

import os
import sqlite3
import uuid

import pytest
from sqlalchemy import create_engine, text
from tests.conftest import demo_config_dict, principal

from webmind.core.config import config_from_dict
from webmind.intelligence.analytics import AggregateQuery, RecordQuery
from webmind.runtime import WebMindRuntime

PG_URL = os.environ.get("WEBMIND_TEST_POSTGRES_URL")
pytestmark = [pytest.mark.postgres, pytest.mark.skipif(not PG_URL, reason="WEBMIND_TEST_POSTGRES_URL not set")]


@pytest.fixture
def pg_schema():
    """An isolated schema per test, dropped afterwards."""
    schema = f"wm_{uuid.uuid4().hex[:10]}"
    admin = create_engine(PG_URL)
    with admin.begin() as c:
        c.execute(text(f'CREATE SCHEMA "{schema}"'))
        c.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
    yield schema
    with admin.begin() as c:
        c.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
    admin.dispose()


def _url_with_schema(schema: str) -> str:
    sep = "&" if "?" in PG_URL else "?"
    return f"{PG_URL}{sep}options=-csearch_path%3D{schema},public"


async def test_pgvector_runtime_end_to_end(demo_dir, pg_schema):
    url = _url_with_schema(pg_schema)
    # Copy the demo records into PostgreSQL so the dataset path is exercised on PG too.
    src = sqlite3.connect(demo_dir / "generated" / "records.db")
    eng = create_engine(url)
    with eng.begin() as c:
        c.execute(
            text(
                "CREATE TABLE projects (id int, name text, department text, status text, created_at date, budget float)"
            )
        )
        c.execute(text("CREATE TABLE monthly_metrics (month date, department text, registrations int, revenue float)"))
        for row in src.execute("select * from projects"):
            c.execute(
                text("INSERT INTO projects VALUES (:a,:b,:c,:d,CAST(:e AS date),:f)"),
                dict(zip("abcdef", row, strict=True)),
            )
        for row in src.execute("select * from monthly_metrics"):
            c.execute(
                text("INSERT INTO monthly_metrics VALUES (CAST(:a AS date),:b,:c,:d)"),
                dict(zip("abcd", row, strict=True)),
            )
    eng.dispose()

    data = demo_config_dict(demo_dir)
    data["database"] = {"url": url}
    data["vector_store"] = {"provider": "pgvector"}
    for ds in data["datasets"]:
        ds["connection"] = url
    rt = WebMindRuntime(config_from_dict(data, base_dir=demo_dir))
    await rt.initialize()
    reports = await rt.sync()
    assert all(r.status == "succeeded" for r in reports)

    anon = rt.identity.anonymous()
    hits = await rt.retriever.search(anon, "eligibility requirements grade average")
    assert hits and "admissions.html" in (hits[0].url or "")
    assert all(
        "internal" not in (h.url or "") for h in await rt.retriever.search(anon, "staff leave policy annual leave")
    )
    other = rt.policy.build_principal(
        tenant_id="other", user_id="x", roles=["admin"], attributes={}, authenticated=True
    )
    assert await rt.retriever.search(other, "eligibility") == []

    mgr = principal(rt, "m", ["manager"])
    table, dims = await rt.datasets.aggregate(
        mgr,
        AggregateQuery(dataset="monthly_metrics", metrics=[{"fn": "sum", "column": "revenue"}], time_bucket="quarter"),
    )
    assert dims == ["period"] and table.rows[0]["period"] == "2026-Q1"
    rev = principal(rt, "r", ["reviewer"], department="engineering", review_from="2026-01-01", review_to="2026-03-31")
    rows = (await rt.datasets.query_records(rev, RecordQuery(dataset="projects"))).rows
    assert rows and {r["department"] for r in rows} == {"engineering"}

    engine = rt.datasets._engine(rt.cfg.dataset("projects"))
    with pytest.raises(Exception, match="(?i)read-only"), engine.begin() as c:
        c.execute(text("DELETE FROM projects"))
    await rt.close()


async def test_governance_v2_on_postgresql(demo_dir, pg_schema):
    """Policy model 2 with a PostgreSQL metadata database and a PostgreSQL dataset: migration 0003, query-time
    document decisions, native metadata JSON, statement row scopes compiled for PostgreSQL."""
    from sqlalchemy import update
    from tests.security.test_governance_v2 import HANDBOOK, v2_dict, who

    from webmind.core.errors import NotFoundError
    from webmind.intelligence.analytics import RecordQuery
    from webmind.storage.models import Resource

    url = _url_with_schema(pg_schema)
    src = sqlite3.connect(demo_dir / "generated" / "records.db")
    eng = create_engine(url)
    with eng.begin() as c:
        c.execute(
            text(
                "CREATE TABLE projects (id int, name text, department text, status text, created_at date, budget float)"
            )
        )
        for row in src.execute("select * from projects"):
            c.execute(
                text("INSERT INTO projects VALUES (:a,:b,:c,:d,CAST(:e AS date),:f)"),
                dict(zip("abcdef", row, strict=True)),
            )
    eng.dispose()
    data = v2_dict(demo_dir)
    data["database"] = {"url": url}
    for ds in data["datasets"]:
        ds["connection"] = url
    data["datasets"] = [d for d in data["datasets"] if d["id"] in ("projects", "projects_private")]
    rt = WebMindRuntime(config_from_dict(data, base_dir=demo_dir), llm=False, reranker=False)
    await rt.initialize()
    try:
        await rt.sync()
        with rt.db.engine.connect() as conn:
            assert (
                conn.execute(text("SELECT version_num FROM alembic_version")).scalar()
                == "0004_conversation_message_meta"
            )
        with rt.db.session() as s:
            assert s.query(Resource).filter(Resource.native.is_(None)).count() == 0  # JSON column populated on PG
            s.execute(update(Resource).values(access={"visibility": "public", "roles": [], "attributes": {}}))
            hid = s.query(Resource.id).filter(Resource.uri == HANDBOOK).scalar()
        with pytest.raises(NotFoundError):  # query time: the corrupted snapshot is ignored
            rt.resource_chunks(who(rt), hid)
        with pytest.raises(NotFoundError):  # the intern deny statement applies
            rt.resource_chunks(who(rt, "tom", ["intern"]), hid)
        assert rt.resource_chunks(who(rt, "mo", ["employee"]), hid)
        q = RecordQuery(dataset="projects_private", columns=["department", "status"])
        rows = (await rt.datasets.query_records(who(rt, "d", ["employee"], department="research"), q)).rows
        assert rows and {r["department"] for r in rows} == {"research"} and "planned" not in {r["status"] for r in rows}
        assert (await rt.datasets.query_records(who(rt, "x", ["employee"]), q)).rows == []  # missing attribute
    finally:
        await rt.close()


async def test_tenant_governance_on_postgresql(demo_dir, pg_schema):
    """G3 with a PostgreSQL metadata database and PostgreSQL datasets: two tenants with colliding role names,
    tenant-scoped statements and row scopes, isolated on every path; no new schema revision."""
    from tests.security.test_tenant_governance import GLOBEX_URL, REPORT, _rid, _visible, tenant_dict, who

    from webmind.core.errors import AuthorizationError, NotFoundError, QueryValidationError
    from webmind.intelligence.analytics import RecordQuery

    url = _url_with_schema(pg_schema)
    src = sqlite3.connect(demo_dir / "generated" / "records.db")
    eng = create_engine(url)
    with eng.begin() as c:
        c.execute(
            text(
                "CREATE TABLE projects (id int, name text, department text, status text, created_at date, budget float)"
            )
        )
        for row in src.execute("select * from projects"):
            c.execute(
                text("INSERT INTO projects VALUES (:a,:b,:c,:d,CAST(:e AS date),:f)"),
                dict(zip("abcdef", row, strict=True)),
            )
    eng.dispose()
    data = tenant_dict(demo_dir)
    data["database"] = {"url": url}
    data["datasets"] = [d for d in data["datasets"] if d["id"] in ("projects", "globex_projects")]
    for ds in data["datasets"]:
        ds["connection"] = url
    rt = WebMindRuntime(config_from_dict(data, base_dir=demo_dir), llm=False, reranker=False)
    await rt.initialize()
    try:
        await rt.sync()
        with rt.db.engine.connect() as conn:  # G3 is configuration only: the schema stays at G2's head
            assert (
                conn.execute(text("SELECT version_num FROM alembic_version")).scalar()
                == "0004_conversation_message_meta"
            )
        root, gus = who(rt, "root", ["admin"]), who(rt, "gus", ["editor"], tenant="globex")
        assert all(not v.startswith("globex_docs:") for v in _visible(rt, root))
        assert _visible(rt, gus) and all(v.startswith("globex_docs:") for v in _visible(rt, gus))
        with pytest.raises(NotFoundError):
            rt.resource_chunks(root, _rid(rt, "globex_docs", REPORT))
        assert GLOBEX_URL in str(rt.resource_chunks(gus, _rid(rt, "globex_docs", REPORT))[0])
        with pytest.raises(QueryValidationError, match="unknown dataset"):  # S14: same as a missing dataset
            await rt.datasets.query_records(root, RecordQuery(dataset="globex_projects", columns=["name"]))
        auditor = who(rt, "au", ["auditor"], tenant="globex")
        rows = (
            await rt.datasets.query_records(auditor, RecordQuery(dataset="globex_projects", columns=["status"]))
        ).rows
        assert rows and {r["status"] for r in rows} == {"completed"}
        with pytest.raises(AuthorizationError, match="budget"):
            await rt.datasets.query_records(gus, RecordQuery(dataset="globex_projects", columns=["budget"]))
    finally:
        await rt.close()


async def test_identity_providers_on_postgresql(demo_dir, pg_schema):
    """G1 with a PostgreSQL metadata database: provider tokens of two tenants verified with real keys; the
    resulting principals get exactly their tenant's documents; no schema revision is added."""
    pytest.importorskip("cryptography")
    import httpx
    from tests.security.test_identity_federation import (
        GLOBEX_KEY,
        LUMEN_KEY,
        Jwks,
        fed_dict,
        globex_claims,
        lumen_claims,
    )
    from tests.security.test_tenant_governance import _visible

    data = fed_dict(demo_dir)
    data["database"] = {"url": _url_with_schema(pg_schema)}
    rt = WebMindRuntime(config_from_dict(data, base_dir=demo_dir), llm=False, reranker=False)
    jwks = Jwks()
    for _, _, keys in rt.identity.providers.values():
        keys._transport = httpx.MockTransport(jwks)
    await rt.initialize()
    try:
        await rt.sync()
        with rt.db.engine.connect() as conn:
            assert (
                conn.execute(text("SELECT version_num FROM alembic_version")).scalar()
                == "0004_conversation_message_meta"
            )
        d = rt.identity.verify(LUMEN_KEY.sign(lumen_claims(roles=["admin"])))
        g = rt.identity.verify(GLOBEX_KEY.sign(globex_claims(roles=["gx-editor"])))
        assert (d.tenant_id, g.tenant_id) == ("default", "globex")
        dv, gv = _visible(rt, d), _visible(rt, g)
        assert dv and gv and not any(v.startswith("globex_docs:") for v in dv)
        assert all(v.startswith("globex_docs:") for v in gv)
    finally:
        await rt.close()


async def test_conversation_history_on_postgresql(demo_dir, pg_schema):
    """Migration 0004's JSON column on PostgreSQL: stored citations round-trip, are re-authorized on read, and
    deletion removes the messages."""
    from sqlalchemy import func, select, update

    from webmind.storage.models import ConversationMessage

    data = demo_config_dict(demo_dir)
    data["database"] = {"url": _url_with_schema(pg_schema)}
    rt = WebMindRuntime(config_from_dict(data, base_dir=demo_dir), llm=False, reranker=False)
    await rt.initialize()
    try:
        await rt.sync()
        staff = rt.policy.build_principal(tenant_id="default", user_id="emp-1", roles=["employee"], authenticated=True)
        resp = await rt.orchestrator.chat(staff, "What is the leave policy for staff?")
        assert resp.citations
        hist = rt.orchestrator.history
        conv = hist.get(staff, resp.conversation_id)
        assert conv["messages"][1]["citations"][0]["resource_id"] == resp.citations[0].resource_id
        downgraded = rt.policy.build_principal(
            tenant_id="default", user_id="emp-1", roles=["public"], authenticated=True
        )
        withheld = hist.get(downgraded, resp.conversation_id)["messages"][1]
        assert withheld["withheld"] and withheld["citations"] == []
        other_tenant = rt.policy.build_principal(
            tenant_id="acme", user_id="emp-1", roles=["employee"], authenticated=True
        )
        assert hist.get(other_tenant, resp.conversation_id) is None and hist.list(other_tenant) == []
        with rt.db.session() as s:
            s.execute(update(ConversationMessage).values(meta=None))  # rows written before 0004
        assert hist.get(staff, resp.conversation_id)["messages"][1]["citations"] == []
        assert hist.delete(staff, resp.conversation_id) is True
        with rt.db.session() as s:
            assert s.execute(select(func.count()).select_from(ConversationMessage)).scalar() == 0
    finally:
        await rt.close()
