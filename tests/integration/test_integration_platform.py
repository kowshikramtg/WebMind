"""Integration Platform v1: connector registry, lifecycle CLI, database connector, checkpoints, recovery, tenant
isolation, credential masking and governance preservation."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sqlite3
import uuid
from collections.abc import AsyncIterator
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

import pytest
import yaml
from sqlalchemy import select, text
from tests.conftest import demo_config_dict

from webmind.cli.main import main as cli
from webmind.core import connector_registry
from webmind.core.config import SourceBase, config_from_dict
from webmind.core.config_service import ConfigService
from webmind.core.errors import ConfigurationError
from webmind.ingestion.connectors.base import FetchResult, ResourceRef, SourceConnector, redact
from webmind.ingestion.connectors.database import DatabaseConnector
from webmind.ingestion.sync import build_connector, checkpoint_of
from webmind.runtime import WebMindRuntime
from webmind.storage.models import Resource, SyncJob

ROWS = [
    (1, "Refund policy", "Refunds are processed within 14 days.", "support", "published", "", "2026-12-01 10:00:00"),
    (
        2,
        "Salary bands",
        "Engineering salary bands are confidential.",
        "hr",
        "published",
        "alice",
        "2026-12-01 11:00:00",
    ),
    (3, "Draft roadmap", "Not ready.", "product", "draft", "", "2026-12-01 12:00:00"),
]


def make_db(path: Path, rows=ROWS) -> None:
    c = sqlite3.connect(path)
    c.executescript(
        "create table if not exists articles(id integer primary key, title text, body text, team text, status text,"
        " readers text, updated_at timestamp); delete from articles;"
    )
    c.executemany("insert into articles values (?,?,?,?,?,?,?)", rows)
    c.commit()
    c.close()


def sql(path: Path, statement: str, *params) -> None:
    c = sqlite3.connect(path)
    c.execute(statement, params)
    c.commit()
    c.close()


def db_source(**kw) -> dict:
    table = {
        "name": "articles",
        "key": "id",
        "title": "title",
        "content": ["body"],
        "fields": ["team"],
        "updated": "updated_at",
        "labels": {"team": "team"},
        "acl_users": "readers",
        "where": {"status": "published"},
        "url": "https://kb.example.com/a/{id}",
    }
    table.update(kw.pop("table", {}))
    src = {"id": "kb", "type": "database", "connection": "sqlite:///./kb.db", "tables": [table]}
    src.update(kw)
    return src


def cfg_dict(demo_dir: Path, *sources: dict, keep_demo: bool = False) -> dict:
    data = demo_config_dict(demo_dir)
    data["policy_model"] = 2
    data["sources"] = (data["sources"] if keep_demo else []) + list(sources)
    return data


async def make(demo_dir: Path, data: dict, *, sync: bool = True) -> WebMindRuntime:
    rt = WebMindRuntime(config_from_dict(data, base_dir=demo_dir), llm=False, reranker=False)
    await rt.initialize()
    if sync:
        await rt.sync()
    return rt


def active(rt: WebMindRuntime, source: str = "kb", tenant: str = "default") -> dict[str, Resource]:
    with rt.db.session() as s:
        rows = s.execute(
            select(Resource).where(
                Resource.connector_id == source, Resource.tenant_id == tenant, Resource.status == "active"
            )
        ).scalars()
        return {r.uri: r for r in rows}


def who(rt: WebMindRuntime, user: str, roles=(), tenant: str = "default", **attrs):
    return rt.policy.build_principal(
        tenant_id=tenant, user_id=user, roles=list(roles), attributes=attrs, authenticated=True
    )


def visible(rt: WebMindRuntime, p) -> set[str]:
    with rt.db.session() as s:
        keys = {r.id: f"{r.connector_id}:{r.uri}" for r in s.query(Resource).all()}
    return {keys[r["id"]] for r in rt.list_resources(p, limit=500)}


@pytest.fixture
def kb(demo_dir: Path) -> Path:
    make_db(demo_dir / "kb.db")
    return demo_dir / "kb.db"


# ------------------------------------------------------------------------------------------------ registry


def test_builtin_types_and_capabilities():
    types = {t.type: t for t in connector_registry.all_types()}
    assert {"website", "filesystem", "database"} <= set(types)
    assert types["database"].capabilities.incremental is True
    assert types["website"].capabilities.deletions == "confirm"
    assert types["filesystem"].capabilities.deletions == "full_listing"
    assert all(types[t].builtin for t in ("website", "filesystem", "database"))


def test_unknown_source_type_is_rejected_with_the_known_types(demo_dir):
    with pytest.raises(
        ConfigurationError, match=r"unknown source type 'jira' \(known: database, filesystem, rest, website"
    ):
        config_from_dict(cfg_dict(demo_dir, {"id": "j", "type": "jira"}), base_dir=demo_dir)


def test_builtin_types_cannot_be_replaced():
    spec = connector_registry.ConnectorType("website", "evil", SourceBase, lambda cfg, src: None)
    with pytest.raises(ValueError, match="already registered"):
        connector_registry.register(spec)
    assert connector_registry.get("website").description != "evil"


class NotesSourceConfig(SourceBase):
    type: Literal["notes"]
    notes: dict[str, str]


class NotesConnector(SourceConnector):
    type = "notes"

    def __init__(self, cfg: NotesSourceConfig) -> None:
        super().__init__(cfg.id)
        self.cfg = cfg

    async def discover(self) -> AsyncIterator[ResourceRef]:
        for name in self.cfg.notes:
            yield ResourceRef(uri=f"note/{name}", title=name)
        self.discovery_complete = True

    async def fetch(self, ref, previous=None) -> FetchResult:
        body = self.cfg.notes[ref.uri.split("/", 1)[1]]
        html = f"<html><head><title>{ref.title}</title></head><body><p>{body}</p></body></html>"
        return FetchResult(status="ok", uri=ref.uri, content=html.encode(), content_type="text/html")


async def test_a_new_connector_type_needs_no_core_changes(demo_dir):
    """A plugin type (registered as an entry point would) is configured, validated, synchronized and governed by
    the unchanged engine."""
    spec = connector_registry.ConnectorType(
        "notes", "In-memory notes (test plugin)", NotesSourceConfig, lambda cfg, src: NotesConnector(src)
    )
    connector_registry.register(spec)
    try:
        with pytest.raises(ConfigurationError, match=r"source 'n' \(notes\): notes"):
            config_from_dict(cfg_dict(demo_dir, {"id": "n", "type": "notes"}), base_dir=demo_dir)
        src = {
            "id": "n",
            "type": "notes",
            "notes": {"open": "Opening hours are nine to five.", "hr": "Payroll runs monthly."},
            "path_rules": [{"pattern": "^note/hr$", "access": {"visibility": "restricted", "roles": ["employee"]}}],
        }
        rt = await make(demo_dir, cfg_dict(demo_dir, src))
        try:
            assert set(active(rt, "n")) == {"note/open", "note/hr"}
            assert visible(rt, who(rt, "u")) == {"n:note/open"}
            assert visible(rt, who(rt, "s", ["employee"])) == {"n:note/open", "n:note/hr"}
            assert rt.cfg.model_dump()["sources"][0]["notes"]["open"].startswith("Opening")
        finally:
            await rt.close()
    finally:
        connector_registry.unregister("notes")
    assert connector_registry.get("notes") is None


def test_existing_configurations_load_and_round_trip(demo_dir):
    data = demo_config_dict(demo_dir)
    data["sources"].append(
        {"id": "site", "type": "website", "url": "https://www.example.org/", "headers": {"X-Api-Key": "k-123456"}}
    )
    cfg = config_from_dict(data, base_dir=demo_dir)
    dumped = cfg.model_dump(mode="json")
    assert dumped["sources"][-1]["url"] == "https://www.example.org/"
    assert dumped["sources"][0]["path"] == "./site"
    again = config_from_dict({**data, "sources": cfg.model_dump()["sources"]}, base_dir=demo_dir)
    assert again.model_dump() == cfg.model_dump()
    assert [type(s).__name__ for s in again.sources] == [
        "FilesystemSourceConfig",
        "FilesystemSourceConfig",
        "WebsiteSourceConfig",
    ]


# ------------------------------------------------------------------------------------------------ website


async def test_website_connector_via_registry_keeps_its_network_guard(demo_dir):
    from webmind.ingestion.connectors.website import GuardedNetworkBackend, WebsiteConnector

    secret = "hdr-secret-value-123"
    cfg = config_from_dict(
        cfg_dict(
            demo_dir,
            {
                "id": "site",
                "type": "website",
                "url": "http://127.0.0.1:9/",
                "allow_private_network": False,
                "headers": {"Authorization": secret},
            },
        ),
        base_dir=demo_dir,
    )
    conn = build_connector(cfg, cfg.sources[0])
    try:
        assert isinstance(conn, WebsiteConnector)
        assert isinstance(conn._client._transport._pool._network_backend, GuardedNetworkBackend)
        checks = await conn.check()
    finally:
        await conn.aclose()
    assert not any(c.ok for c in checks)
    assert "blocked" in " ".join(c.detail for c in checks).lower()
    assert secret not in repr(checks)


# ------------------------------------------------------------------------------------------------ database


async def test_rows_become_governed_documents(demo_dir, kb):
    rt = await make(demo_dir, cfg_dict(demo_dir, db_source()))
    try:
        res = active(rt)
        assert set(res) == {"articles/1", "articles/2"}  # the draft is filtered out by `where`
        r1 = res["articles/1"]
        assert r1.title == "Refund policy"
        assert r1.public_url == "https://kb.example.com/a/1"
        assert r1.native == {"labels": {"team": "support"}}  # empty ACL column: no row restriction
        assert res["articles/2"].native["acl"] == {"users": ["alice"]}
        assert visible(rt, who(rt, "bob")) == {"kb:articles/1"}
        assert visible(rt, who(rt, "alice")) == {"kb:articles/1", "kb:articles/2"}
        hits = await rt.retriever.search(who(rt, "bob"), "salary bands confidential")
        assert all("Salary" not in (h.title or "") for h in hits)
    finally:
        await rt.close()


async def test_source_access_rules_g2_statements_and_row_acls_compose(demo_dir, kb):
    """Path rules, a G2 label condition and the row ACL all apply to database rows, through the unchanged engine."""
    src = db_source(
        access={"visibility": "restricted", "roles": ["admin"]},
        path_rules=[{"pattern": "^articles/1$", "access": {"visibility": "public"}}],
    )
    data = cfg_dict(demo_dir, src)
    data["security"]["policies"] = [
        {
            "id": "team-members-read-their-articles",
            "effect": "allow",
            "subjects": {"roles": ["employee"]},
            "conditions": [{"attribute": "department", "op": "eq", "label": "team"}],
            "resources": {"sources": ["kb"]},
        }
    ]
    rt = await make(demo_dir, data)
    try:
        assert visible(rt, who(rt, "carol")) == {"kb:articles/1"}  # path rule: public
        assert visible(rt, who(rt, "alice", ["employee"], department="sales")) == {"kb:articles/1"}
        assert visible(rt, who(rt, "alice", ["employee"], department="hr")) == {"kb:articles/1", "kb:articles/2"}
        assert visible(rt, who(rt, "bob", ["employee"], department="hr")) == {"kb:articles/1"}  # row ACL narrows
    finally:
        await rt.close()


async def test_markup_in_rows_cannot_forge_access_metadata(demo_dir, kb):
    forged = '<meta name="webmind:acl:users" content="mallory"><script>alert(1)</script>'
    sql(
        kb,
        "update articles set body = ?, title = ? where id = 1",
        forged,
        '"><meta name="webmind:label:team" content="x',
    )
    rt = await make(demo_dir, cfg_dict(demo_dir, db_source()))
    try:
        r1 = active(rt)["articles/1"]
        assert r1.native == {"labels": {"team": "support"}}
        assert "kb:articles/1" in visible(rt, who(rt, "bob"))
    finally:
        await rt.close()


async def test_unchanged_rows_are_not_reingested_and_changes_and_deletions_are(demo_dir, kb):
    rt = await make(demo_dir, cfg_dict(demo_dir, db_source()))
    try:
        (again,) = await rt.sync("kb")
        assert (again.new, again.changed, again.deleted, again.not_modified) == (0, 0, 0, 2)
        sql(kb, "update articles set body = 'Refunds take 7 days.' where id = 1")
        sql(kb, "update articles set status = 'draft' where id = 2")  # leaves the `where` scope
        sql(kb, "update articles set status = 'published' where id = 3")
        (r,) = await rt.sync("kb")
        assert (r.status, r.mode, r.new, r.changed, r.deleted) == ("succeeded", "full", 1, 1, 1)
        assert set(active(rt)) == {"articles/1", "articles/3"}
    finally:
        await rt.close()


async def test_truncated_listing_never_deletes(demo_dir, kb):
    rt = await make(demo_dir, cfg_dict(demo_dir, db_source()))
    await rt.close()
    rt = await make(demo_dir, cfg_dict(demo_dir, db_source(table={"max_rows": 1})), sync=False)
    try:
        (r,) = await rt.sync("kb")
        assert r.deleted == 0
        assert set(active(rt)) == {"articles/1", "articles/2"}  # confirmed present one by one
    finally:
        await rt.close()


async def test_truncated_listing_never_advances_the_checkpoint(demo_dir, kb):
    src = db_source(table={"max_rows": 1}, incremental={"enabled": True, "lookback_seconds": 0})
    rt = await make(demo_dir, cfg_dict(demo_dir, src), sync=False)
    try:
        (r,) = await rt.sync("kb")
        assert r.status == "succeeded" and r.checkpoint is None
        assert checkpoint_of(rt.db, rt.cfg.source("kb"), "default") is None
        (again,) = await rt.sync("kb")
        assert again.mode == "full"  # no checkpoint: the next sync is a full one, not an incremental that skips rows
    finally:
        await rt.close()


async def test_connection_is_read_only(demo_dir, kb):
    cfg = config_from_dict(cfg_dict(demo_dir, db_source()), base_dir=demo_dir)
    conn = build_connector(cfg, cfg.sources[0])
    assert isinstance(conn, DatabaseConnector)
    try:
        with (
            pytest.raises(Exception, match="readonly|read-only|query_only|attempt to write"),
            conn._engine().begin() as c,
        ):
            c.execute(text("delete from articles"))
    finally:
        await conn.aclose()
    assert sqlite3.connect(kb).execute("select count(*) from articles").fetchone()[0] == 3


async def test_schema_errors_fail_the_sync_without_touching_the_index(demo_dir, kb):
    rt = await make(demo_dir, cfg_dict(demo_dir, db_source()))
    await rt.close()
    rt = await make(demo_dir, cfg_dict(demo_dir, db_source(table={"fields": ["team", "missing_col"]})), sync=False)
    try:
        (r,) = await rt.sync("kb")
        assert r.status == "failed"
        assert "missing_col" in r.error_samples[0]
        assert set(active(rt)) == {"articles/1", "articles/2"}
        status = rt.sync_status("default")["sources"][0]
        assert status["health"] == "failing"
        assert "missing_col" in status["last_job"]["error"]
    finally:
        await rt.close()


@pytest.mark.parametrize(
    ("mutate", "match"),
    [
        (lambda s: s.update(incremental={"enabled": True}, tables=[{**s["tables"][0], "updated": None}]), "updated"),
        (lambda s: s["tables"][0].update(key="id; drop table articles"), "key"),
        (lambda s: s["tables"][0].update(content=["body", "x y"]), "invalid column name"),
        (lambda s: s["tables"][0].update(name="articles; --"), "name"),
        (lambda s: s.update(tables=[s["tables"][0], dict(s["tables"][0])]), "unique"),
        (lambda s: s.update(connection="sqlite:///:memory:"), "database file"),
        (lambda s: s.update(connection="mssql+pyodbc://h/db"), "unsupported database backend"),
        (lambda s: s["tables"][0].update(url="javascript:alert(1)"), "http"),
        (lambda s: s["tables"][0].update(labels={"Bad Key": "team"}), "label key"),
    ],
)
def test_invalid_database_sources_are_rejected(demo_dir, mutate, match):
    src = db_source()
    mutate(src)
    with pytest.raises(ConfigurationError, match=match):
        config_from_dict(cfg_dict(demo_dir, src), base_dir=demo_dir)


def test_row_acls_require_policy_model_2(demo_dir):
    data = cfg_dict(demo_dir, db_source())
    data["policy_model"] = 1
    with pytest.raises(ConfigurationError, match="policy_model: 2"):
        config_from_dict(data, base_dir=demo_dir)
    ok = cfg_dict(demo_dir, db_source(table={"acl_users": None}))
    ok["policy_model"] = 1
    config_from_dict(ok, base_dir=demo_dir)


# ------------------------------------------------------------------------------------------------ checkpoints


def _inc(**kw) -> dict:
    return db_source(incremental={"enabled": True, "lookback_seconds": 0, **kw})


async def test_incremental_sync_reads_changes_and_full_syncs_reconcile_deletions(demo_dir, kb):
    rt = await make(demo_dir, cfg_dict(demo_dir, _inc(full_every=2)), sync=False)
    try:
        (r1,) = await rt.sync("kb")
        assert r1.mode == "full" and r1.new == 2
        assert checkpoint_of(rt.db, rt.cfg.source("kb"), "default") == {
            "tables": {"articles": {"kind": "datetime", "value": "2026-12-01T11:00:00"}},
            "since_full": 0,
        }
        sql(kb, "update articles set body = 'Refunds take 7 days.', updated_at = '2026-12-02 09:00:00' where id = 1")
        sql(kb, "delete from articles where id = 2")
        (r2,) = await rt.sync("kb")
        assert (r2.mode, r2.discovered, r2.changed, r2.deleted) == ("incremental", 1, 1, 0)
        assert set(active(rt)) == {"articles/1", "articles/2"}  # the deletion waits for the next full sync
        cp = checkpoint_of(rt.db, rt.cfg.source("kb"), "default")
        assert cp["tables"]["articles"]["value"] == "2026-12-02T09:00:00" and cp["since_full"] == 1
        (r3,) = await rt.sync("kb")  # full_every=2: every second sync is a full reconciliation
        assert (r3.mode, r3.deleted) == ("full", 1)
        assert set(active(rt)) == {"articles/1"}
        assert rt.sync_status("default")["sources"][0]["last_job"]["mode"] == "full"
    finally:
        await rt.close()


async def test_failed_and_partial_syncs_never_advance_the_checkpoint(demo_dir, kb, monkeypatch):
    rt = await make(demo_dir, cfg_dict(demo_dir, _inc()), sync=False)
    try:
        await rt.sync("kb")
        before = checkpoint_of(rt.db, rt.cfg.source("kb"), "default")
        sql(kb, "update articles set updated_at = '2026-12-03 00:00:00', body = 'x' where id in (1, 2)")
        real = DatabaseConnector.fetch

        async def flaky(self, ref, previous=None):
            if ref.uri == "articles/2":
                return FetchResult(status="error", uri=ref.uri, error="transient")
            return await real(self, ref, previous)

        monkeypatch.setattr(DatabaseConnector, "fetch", flaky)
        (partial,) = await rt.sync("kb")
        assert partial.status == "partial"
        assert checkpoint_of(rt.db, rt.cfg.source("kb"), "default") == before
        monkeypatch.setattr(DatabaseConnector, "fetch", real)
        (retry,) = await rt.sync("kb")  # retried from the previous checkpoint: the failed row is picked up again
        assert retry.status == "succeeded" and retry.mode == "incremental" and retry.changed == 1
        assert checkpoint_of(rt.db, rt.cfg.source("kb"), "default")["tables"]["articles"]["value"].startswith(
            "2026-12-03"
        )

        async def broken_discover(self):
            yield ResourceRef(uri="articles/1")
            raise RuntimeError("connection dropped mid-sync")

        after_retry = checkpoint_of(rt.db, rt.cfg.source("kb"), "default")
        monkeypatch.setattr(DatabaseConnector, "discover", broken_discover)
        (failed,) = await rt.sync("kb")
        assert failed.status == "failed" and failed.deleted == 0
        assert checkpoint_of(rt.db, rt.cfg.source("kb"), "default") == after_retry
        assert set(active(rt)) == {"articles/1", "articles/2"}
    finally:
        await rt.close()


async def test_configuration_changes_invalidate_the_checkpoint(demo_dir, kb):
    rt = await make(demo_dir, cfg_dict(demo_dir, _inc()))
    await rt.close()
    rt = await make(demo_dir, cfg_dict(demo_dir, _inc(full_every=5)), sync=False)
    try:
        assert checkpoint_of(rt.db, rt.cfg.source("kb"), "default") is None
        (r,) = await rt.sync("kb")
        assert r.mode == "full"
    finally:
        await rt.close()


async def test_targeted_syncs_and_rebuilds(demo_dir, kb):
    rt = await make(demo_dir, cfg_dict(demo_dir, _inc()))
    try:
        cp = checkpoint_of(rt.db, rt.cfg.source("kb"), "default")
        sql(kb, "update articles set body = 'webhook change' where id = 2")
        (t,) = await rt.sync("kb", uris=["articles/2", "articles/999", "other/1"])
        assert (t.changed, t.deleted, t.errors) == (1, 0, 1)  # 999 was never indexed; other/1 is not ours
        assert checkpoint_of(rt.db, rt.cfg.source("kb"), "default") == cp  # targeted syncs keep the checkpoint
        (n,) = await rt.sync("kb")
        assert n.mode == "incremental"
        (b,) = await rt.sync("kb", rebuild=True)
        assert b.mode == "full"
    finally:
        await rt.close()


async def test_abandoned_jobs_are_recovered_before_the_next_sync(demo_dir, kb):
    rt = await make(demo_dir, cfg_dict(demo_dir, _inc()))
    try:
        with rt.db.session() as s:
            s.add(SyncJob(id="crashed", tenant_id="default", connector_id="kb", status="running", stats={}))
        (r,) = await rt.sync("kb")
        assert r.status == "succeeded" and r.mode == "incremental"
        with rt.db.session() as s:
            assert s.get(SyncJob, "crashed").status == "abandoned"
    finally:
        await rt.close()


# ------------------------------------------------------------------------------------------------ tenants


async def test_tenant_isolation_across_connector_operations(demo_dir, kb):
    other = demo_dir / "globex.db"
    make_db(other, [(1, "Globex plan", "Globex secret plan.", "ops", "published", "", "2026-12-01 10:00:00")])
    data = cfg_dict(demo_dir, _inc(), {**_inc(), "id": "gx", "tenant": "globex", "connection": "sqlite:///./globex.db"})
    data["security"]["tenants"] = {"default": {}, "globex": {}}
    rt = await make(demo_dir, data)
    try:
        assert visible(rt, who(rt, "alice")) == {"kb:articles/1", "kb:articles/2"}
        assert visible(rt, who(rt, "alice", tenant="globex")) == {"gx:articles/1"}
        assert checkpoint_of(rt.db, rt.cfg.source("kb"), "globex") is None
        assert checkpoint_of(rt.db, rt.cfg.source("gx"), "default") is None
        assert [s["id"] for s in rt.sync_status("globex")["sources"]] == ["gx"]
        assert await rt.sync_engine.purge_source("globex", "kb") == 0  # kb is not globex's
        assert set(active(rt)) == {"articles/1", "articles/2"}
        assert await rt.sync_engine.purge_source("globex", "gx") == 1
        assert active(rt, "gx", "globex") == {}
        assert visible(rt, who(rt, "alice", tenant="globex")) == set()
        assert len(active(rt)) == 2
    finally:
        await rt.close()


async def test_purge_waits_for_the_source_lease(demo_dir, kb):
    rt = await make(demo_dir, cfg_dict(demo_dir, db_source()))
    try:
        from webmind.storage.leases import sync_lease_name

        held = rt.sync_engine.leases.try_acquire(sync_lease_name("default", "kb"), 60)
        assert held is not None
        assert await rt.sync_engine.purge_source("default", "kb") is None
        assert len(active(rt)) == 2
        held.release()
        assert await rt.sync_engine.purge_source("default", "kb") == 2
    finally:
        await rt.close()


# ------------------------------------------------------------------------------------------------ credentials

URL_PW = "urlpass-7f3a91"
FIELD_PW = "fieldpass-c4e2b8"


def _secret_source() -> dict:
    # Port 1 on loopback: refused or dropped (some hosts drop it; the connect timeout bounds the attempt).
    return db_source(
        connection=f"postgresql+psycopg://reader:{URL_PW}@127.0.0.1:1/kb", password=FIELD_PW, connect_timeout_seconds=1
    )


def test_redact_removes_secrets_headers_and_url_passwords():
    cfg = config_from_dict(
        {
            **demo_config_dict(Path("examples/basic-website")),
            "policy_model": 2,
            "sources": [_secret_source()],
        },
        base_dir="examples/basic-website",
    )
    msg = redact(cfg.sources[0], f"failed: postgresql://reader:{URL_PW}@h/kb and {FIELD_PW} (also x://u:other@h)")
    assert URL_PW not in msg and FIELD_PW not in msg and "other" not in msg


async def test_credentials_never_leak_through_outputs(demo_dir, caplog, capsys):
    data = cfg_dict(demo_dir, _secret_source())
    caplog.set_level(logging.DEBUG)
    cfg = config_from_dict(data, base_dir=demo_dir)
    shown = json.dumps(ConfigService.effective(cfg), default=str)
    rt = await make(demo_dir, data, sync=False)
    try:
        checks = await rt.check_source("kb")
        assert not any(c["ok"] for c in checks)
        (r,) = await rt.sync("kb")
        assert r.status == "failed"
        status = rt.sync_status("default")
    finally:
        await rt.close()
    path = demo_dir / "webmind.yaml"
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    for action in ("list", "inspect", "test", "status"):
        await asyncio.to_thread(cli, ["connectors", action, "--id", "kb", "--json", "--config", str(path)])
    out = capsys.readouterr()
    for blob in (
        shown,
        json.dumps(checks),
        json.dumps(r.as_dict()),
        json.dumps(status, default=str),
        caplog.text,
        out.out,
        out.err,
    ):
        assert URL_PW not in blob
        assert FIELD_PW not in blob
    assert "(secret)" in shown and "***" in shown


# ------------------------------------------------------------------------------------------------ CLI lifecycle


def _write_config(demo_dir: Path, data: dict) -> Path:
    path = demo_dir / "webmind.yaml"
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    return path


def test_cli_lifecycle(demo_dir, kb, capsys):
    path = _write_config(demo_dir, cfg_dict(demo_dir))
    (demo_dir / "kb-source.yaml").write_text(yaml.safe_dump(_inc()), encoding="utf-8")
    c = ["--config", str(path)]
    assert cli(["connectors", "types", "--json"]) == 0
    assert "database" in {t["type"] for t in json.loads(capsys.readouterr().out)}
    assert cli(["connectors", "add", "--from-file", str(demo_dir / "kb-source.yaml"), "--dry-run", *c]) == 0
    assert "kb" not in path.read_text(encoding="utf-8")
    assert cli(["connectors", "add", "--from-file", str(demo_dir / "kb-source.yaml"), *c]) == 0
    assert cli(["connectors", "add", "--from-file", str(demo_dir / "kb-source.yaml"), *c]) == 1  # duplicate id
    capsys.readouterr()
    assert cli(["connectors", "list", "--json", *c]) == 0
    assert [s["id"] for s in json.loads(capsys.readouterr().out)] == ["kb"]
    assert cli(["connectors", "validate", *c]) == 0
    assert cli(["connectors", "test", "--id", "kb", *c]) == 0
    assert cli(["sync", "--source", "kb", *c]) == 0
    capsys.readouterr()
    assert cli(["connectors", "status", "--id", "kb", "--json", *c]) == 0
    (st,) = json.loads(capsys.readouterr().out)
    assert st["health"] == "ok" and st["resources"]["active"] == 2 and st["last_job"]["mode"] == "full"
    (demo_dir / "kb.db").unlink()  # the source breaks: the next sync fails and status reports it (both forms)
    assert cli(["sync", "--source", "kb", *c]) == 1
    capsys.readouterr()
    assert cli(["connectors", "status", "--id", "kb", "--json", *c]) == 1
    assert json.loads(capsys.readouterr().out)[0]["health"] == "failing"
    assert cli(["connectors", "status", "--id", "kb", *c]) == 1
    assert cli(["connectors", "remove", "--id", "kb", "--purge", *c]) == 0
    assert "kb" not in [s.id for s in ConfigService(path).load().config.sources]
    rt = WebMindRuntime(config_from_dict(cfg_dict(demo_dir, _inc()), base_dir=demo_dir), llm=False, reranker=False)
    try:
        assert active(rt) == {}
    finally:
        rt.db.dispose()


def test_cli_add_rejects_invalid_sources_and_writes_nothing(demo_dir, capsys):
    path = _write_config(demo_dir, cfg_dict(demo_dir))
    before = path.read_bytes()
    bad = demo_dir / "bad.yaml"
    bad.write_text(yaml.safe_dump(db_source(incremental={"enabled": True}, table={"updated": None})), encoding="utf-8")
    assert cli(["connectors", "add", "--from-file", str(bad), "--config", str(path)]) != 0
    bad.write_text(yaml.safe_dump({"id": "x", "type": "nosuch"}), encoding="utf-8")
    assert cli(["connectors", "add", "--from-file", str(bad), "--config", str(path)]) == 2
    assert path.read_bytes() == before
    assert cli(["connectors", "add", "--id", "d", "--type", "database", "--config", str(path)]) == 2
    assert "--from-file" in capsys.readouterr().err


def test_cli_remove_edits_the_fragment_that_defines_sources(demo_dir, kb):
    data = cfg_dict(demo_dir)
    data.pop("sources")
    path = _write_config(demo_dir, data)
    (demo_dir / "webmind.d").mkdir()
    frag = demo_dir / "webmind.d" / "sources.yaml"
    frag.write_text(yaml.safe_dump({"sources": [db_source(), {**db_source(), "id": "kb2"}]}), encoding="utf-8")
    main_before = path.read_bytes()
    assert cli(["connectors", "remove", "--id", "kb", "--config", str(path)]) == 0
    assert [s["id"] for s in yaml.safe_load(frag.read_text(encoding="utf-8"))["sources"]] == ["kb2"]
    assert path.read_bytes() == main_before
    with pytest.raises(SystemExit, match="unknown source 'nope'"):
        cli(["connectors", "remove", "--id", "nope", "--config", str(path)])


# ------------------------------------------------------------------------------------------------ PostgreSQL

PG_URL = os.environ.get("WEBMIND_TEST_POSTGRES_URL")


@pytest.mark.postgres
@pytest.mark.skipif(not PG_URL, reason="WEBMIND_TEST_POSTGRES_URL not set")
async def test_postgres_database_source_end_to_end(demo_dir):
    """A PostgreSQL table (timestamptz change column, schema-qualified) through the read-only connection:
    extraction, row ACLs, incremental checkpoints, deletion reconciliation and write refusal."""
    from sqlalchemy import create_engine

    schema = f"kb_{uuid.uuid4().hex[:10]}"
    admin = create_engine(PG_URL)
    with admin.begin() as c:
        c.execute(text(f'CREATE SCHEMA "{schema}"'))
        c.execute(
            text(
                f'CREATE TABLE "{schema}".tickets (id bigint primary key, subject text, body text, '
                "groups text[], updated_at timestamptz not null)"
            )
        )
        c.execute(
            text(
                f'INSERT INTO "{schema}".tickets VALUES '
                "(1, 'Printer jam', 'Tray two jams daily.', '{}', '2026-12-01 10:00+00'), "
                "(2, 'Payroll error', 'Payroll ran twice.', '{payroll}', '2026-12-01 11:00+00')"
            )
        )
    src = {
        "id": "tickets",
        "type": "database",
        "connection": PG_URL,
        "tables": [
            {
                "name": f"{schema}.tickets",
                "id": "tickets",
                "key": "id",
                "title": "subject",
                "content": ["body"],
                "updated": "updated_at",
                "acl_groups": "groups",
            }
        ],
        "incremental": {"enabled": True, "lookback_seconds": 0, "full_every": 2},
    }
    rt = await make(demo_dir, cfg_dict(demo_dir, src), sync=False)
    try:
        (r1,) = await rt.sync("tickets")
        assert (r1.status, r1.mode, r1.new) == ("succeeded", "full", 2), r1.error_samples
        res = active(rt, "tickets")
        assert res["tickets/2"].native == {"acl": {"groups": ["payroll"]}}
        assert visible(rt, who(rt, "u")) == {"tickets:tickets/1"}
        assert visible(rt, who(rt, "u", groups=["payroll"])) == {"tickets:tickets/1", "tickets:tickets/2"}
        cp = checkpoint_of(rt.db, rt.cfg.source("tickets"), "default")
        # timestamptz values come back in the session time zone: compare instants, not strings.
        assert cp["tables"]["tickets"]["kind"] == "datetime"
        assert datetime.fromisoformat(cp["tables"]["tickets"]["value"]) == datetime(
            2026, 12, 1, 11, tzinfo=timezone.utc
        )
        with admin.begin() as c:
            c.execute(text(f"UPDATE \"{schema}\".tickets SET body = 'Fixed.', updated_at = now() WHERE id = 1"))
            c.execute(text(f'DELETE FROM "{schema}".tickets WHERE id = 2'))
        (r2,) = await rt.sync("tickets")
        assert (r2.mode, r2.discovered, r2.changed, r2.deleted) == ("incremental", 1, 1, 0)
        (r3,) = await rt.sync("tickets")
        assert (r3.mode, r3.deleted) == ("full", 1)
        conn = build_connector(rt.cfg, rt.cfg.source("tickets"))
        try:
            with pytest.raises(Exception, match="read-only"), conn._engine().begin() as c:
                c.execute(text(f'DELETE FROM "{schema}".tickets'))
        finally:
            await conn.aclose()
    finally:
        await rt.close()
        with admin.begin() as c:
            c.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        admin.dispose()
