"""Schema migrations: fresh databases, adoption of real 0.1 databases, upgrades, failures, interruption.

``tests/fixtures/webmind_0_1.sql`` is a genuine 0.1 database (schema and data) produced by the committed
0.1 code; see ``tests/fixtures/make_webmind_0_1_fixture.py``. Tests restore it to a file and migrate that.
"""

from __future__ import annotations

import os
import shutil
import sqlite3
import subprocess
import sys
import textwrap
import time
import uuid
from pathlib import Path

import pytest
from alembic.autogenerate import compare_metadata
from alembic.runtime.migration import MigrationContext
from sqlalchemy import inspect, text

from webmind.cli.main import main as cli
from webmind.core.config import config_from_dict
from webmind.runtime import WebMindRuntime
from webmind.storage import migrate as m
from webmind.storage.database import Database
from webmind.storage.models import Base

FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "webmind_0_1.sql"
HEAD = m._script(None).get_current_head()  # newest bundled revision
TEST_REV = "9990_test"
BASELINE_TABLES = {
    "tenants", "connectors", "resources", "resource_versions", "documents", "chunks", "embeddings",
    "embedding_cache", "index_settings", "sync_jobs", "conversations", "conversation_messages",
    "audit_events", "export_jobs", "query_metrics",
}  # fmt: skip


# ----------------------------------------------------------------------------------------- helpers


def restore_0_1(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(path)
    con.executescript(FIXTURE.read_text(encoding="utf-8"))
    con.close()
    return path


def snapshot(path: Path) -> dict[str, list]:
    """Every row of every table, the stored schema, and an FTS query result."""
    con = sqlite3.connect(path)
    tables = [
        r[0]
        for r in con.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' "
            "AND name NOT LIKE 'chunks_fts%' AND name != 'alembic_version' ORDER BY name"
        )
        if r[0] in BASELINE_TABLES
    ]
    cols = _baseline_columns()  # exactly the 0.1 columns: later migrations may add columns, never change these
    snap = {
        t: con.execute(
            f'SELECT {", ".join(chr(34) + c + chr(34) for c in cols[t])} FROM "{t}" ORDER BY rowid'
        ).fetchall()  # noqa: S608
        for t in tables
    }
    snap["__schema__"] = [
        row
        for row in con.execute(
            "SELECT type, name, sql, tbl_name FROM sqlite_master WHERE name NOT LIKE 'sqlite_%' ORDER BY type, name"
        )
        if row[3] in BASELINE_TABLES or row[3].startswith("chunks_fts")
    ]
    # Table DDL text changes when a later migration adds a column; table structure is compared by `structure()`.
    snap["__schema__"] = [(t, n, None if t == "table" else sql, tbl) for t, n, sql, tbl in snap["__schema__"]]
    snap["__fts__"] = con.execute(
        "SELECT chunk_id FROM chunks_fts WHERE chunks_fts MATCH 'admission OR scholarship' ORDER BY chunk_id"
    ).fetchall()
    con.close()
    return snap


def _baseline_columns() -> dict[str, list[str]]:
    rev = m._script(None).get_revision(m.BASELINE_REVISION)
    con_order = {}
    for t, cols in rev.module.TABLES.items():
        con_order[t] = cols
    return con_order


def structure(path: Path) -> dict[str, tuple]:
    """Column/index/foreign-key structure of the baseline tables (formatting-independent)."""
    con = sqlite3.connect(path)
    out = {}
    for t in sorted(BASELINE_TABLES):
        frozen = set(_baseline_columns()[t])
        cols = [tuple(r[1:6]) for r in con.execute(f'PRAGMA table_info("{t}")') if r[1] in frozen]
        idx = sorted(
            (r[1], r[2], tuple(c[2] for c in con.execute(f'PRAGMA index_info("{r[1]}")')))
            for r in con.execute(f'PRAGMA index_list("{t}")')
        )
        fks = sorted(tuple(r[2:7]) for r in con.execute(f'PRAGMA foreign_key_list("{t}")'))
        out[t] = (cols, idx, fks)
    out["__triggers__"] = tuple(
        sorted(r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='trigger'"))
    )
    con.close()
    return out


def revision(path: Path) -> list[str]:
    con = sqlite3.connect(path)
    try:
        return [r[0] for r in con.execute("SELECT version_num FROM alembic_version")]
    except sqlite3.OperationalError:
        return []
    finally:
        con.close()


def db_at(path: Path) -> Database:
    return Database(f"sqlite:///{path.as_posix()}")


def scripts_with(tmp_path: Path, upgrade_body: str) -> Path:
    """A copy of the bundled migrations plus one extra revision ``9990_test`` after the current head."""
    loc = tmp_path / "migrations"
    shutil.copytree(m.MIGRATIONS_DIR, loc, ignore=shutil.ignore_patterns("__pycache__"))
    (loc / "versions" / f"{TEST_REV}.py").write_text(
        textwrap.dedent(
            """
            import sqlalchemy as sa
            from alembic import op

            revision = "{test_rev}"
            down_revision = "{head}"
            branch_labels = None
            depends_on = None


            def upgrade():
            """
        ).format(test_rev=TEST_REV, head=HEAD)
        + textwrap.indent(textwrap.dedent(upgrade_body).strip(), "    ")
        + "\n",
        encoding="utf-8",
    )
    return loc


ADD_TABLE_AND_RECREATE_RESOURCES = """
    op.create_table("test_extra", sa.Column("id", sa.Integer, primary_key=True))
    with op.batch_alter_table("resources", recreate="always") as batch:
        batch.add_column(sa.Column("test_flag", sa.Boolean(), nullable=True))
"""


# ----------------------------------------------------------------------------------------- fixture sanity


def test_fixture_is_a_real_populated_0_1_database(tmp_path):
    path = restore_0_1(tmp_path / "w.db")
    snap = snapshot(path)
    assert revision(path) == []  # no migration history, like every 0.1 database
    assert {t for t in snap if not t.startswith("__")} == BASELINE_TABLES
    empty = [t for t in BASELINE_TABLES if not snap[t]]
    assert empty == [], f"fixture tables without data: {empty}"
    assert len(snap["chunks"]) >= 20 and len(snap["embeddings"]) == len(snap["chunks"]) and snap["__fts__"]


# ----------------------------------------------------------------------------------------- fresh databases


def test_fresh_sqlite_schema_matches_models_and_the_real_0_1_schema(tmp_path):
    db = db_at(tmp_path / "fresh.db")
    report = m.migrate(db)
    assert report.before.state == "empty" and report.after.state == "current"
    with db.engine.connect() as conn:
        ctx = MigrationContext.configure(conn, opts={"include_object": _managed})
        assert compare_metadata(ctx, Base.metadata) == []  # migrations == current models
    db.dispose()
    # ...and == the schema the 0.1 code actually produced (columns, types, nullability, PKs, indexes, FKs, triggers)
    assert structure(tmp_path / "fresh.db") == structure(restore_0_1(tmp_path / "legacy.db"))


def _managed(obj, name, type_, reflected, compare_to) -> bool:  # noqa: ANN001
    return not (type_ == "table" and (name.startswith("chunks_fts") or name == "alembic_version"))


async def test_runtime_creates_a_fresh_database_at_head(tmp_path):
    cfg = config_from_dict(
        {"database": {"url": "sqlite:///./data/webmind.db"}, "llm": {"provider": "none"}}, base_dir=tmp_path
    )
    rt = WebMindRuntime(cfg, llm=False, reranker=False)
    await rt.initialize()
    await rt.close()
    assert revision(tmp_path / "data" / "webmind.db") == [HEAD]


def test_postgresql_and_sqlite_sql_render_offline():
    pg = m.render_sql("postgresql://user@db.example/webmind")
    for table in BASELINE_TABLES:
        assert f"CREATE TABLE {table} " in pg, table
    assert "GENERATED ALWAYS AS (to_tsvector" in pg and "USING GIN (tsv)" in pg
    assert "TIMESTAMP WITH TIME ZONE" in pg and "BYTEA" in pg and "JSON" in pg
    lite = m.render_sql("sqlite:///x.db")
    assert "USING fts5" in lite and "CREATE TRIGGER IF NOT EXISTS chunks_fts_ai" in lite


# ----------------------------------------------------------------------------------------- existing 0.1 databases


def test_existing_0_1_database_is_adopted_without_changing_any_data(tmp_path):
    path = restore_0_1(tmp_path / "w.db")
    before = snapshot(path)
    db = db_at(path)
    assert m.schema_status(db).state == "unversioned"
    with pytest.raises(m.DatabaseSchemaError, match="pending migration"):
        m.ensure_schema(db)  # what runtime start-up does: adopt, then refuse to apply later migrations
    assert revision(path) == [m.BASELINE_REVISION]
    assert snapshot(path) == before  # every row, the schema and the FTS index are untouched
    assert not list(tmp_path.glob("*.bak"))  # adoption alone changes no data, so no backup is needed

    report = m.migrate(db)  # the operator's explicit upgrade
    db.dispose()
    assert report.after.state == "current" and revision(path) == [HEAD] and report.backup is not None
    assert snapshot(path) == before  # later migrations are additive: all 0.1 rows and schema unchanged


async def test_adopted_0_1_database_serves_its_existing_index(demo_dir, demo_config):
    path = restore_0_1(demo_dir / "data" / "webmind.db")
    rows_before = snapshot(path)
    upgrade = db_at(path)
    m.migrate(upgrade)  # an operator upgrading a 0.1 install runs `webmind migrate` first
    upgrade.dispose()
    rt = WebMindRuntime(demo_config)
    await rt.initialize()
    try:
        anon = rt.identity.anonymous()
        hits = await rt.retriever.search(anon, "admission eligibility requirements")
        assert hits and any("admissions" in (h.url or "") for h in hits)  # served from 0.1 data, no sync
        assert all("internal" not in (r["url"] or "") for r in rt.list_resources(anon))  # 0.1 ACLs still enforced
        report = {r.source_id: r for r in await rt.sync()}  # re-sync the same site: nothing is duplicated
        assert all(r.new == 0 for r in report.values()), report
        with rt.db.session() as s:
            assert s.execute(text("SELECT count(*) FROM resources")).scalar() == len(rows_before["resources"])
    finally:
        await rt.close()
    after = snapshot(path)
    for table in ("conversations", "conversation_messages", "export_jobs", "query_metrics", "embedding_cache"):
        assert after[table] == rows_before[table], table


def test_repeated_migrations_are_idempotent(tmp_path):
    path = restore_0_1(tmp_path / "w.db")
    db = db_at(path)
    first = m.migrate(db)
    snap = snapshot(path)
    second = m.migrate(db)
    third = m.migrate(db)
    db.dispose()
    assert first.adopted and not second.adopted and not third.adopted
    assert tuple(first.applied) == m._chain(m._script(None), m.BASELINE_REVISION, HEAD)
    assert second.applied == third.applied == [] and m.describe(third) == ["nothing to do"]
    assert revision(path) == [HEAD] and snapshot(path) == snap


# ----------------------------------------------------------------------------------------- refusals


def test_database_from_a_newer_webmind_is_refused_and_untouched(tmp_path):
    path = restore_0_1(tmp_path / "w.db")
    db = db_at(path)
    m.migrate(db)
    with sqlite3.connect(path) as con:
        con.execute("UPDATE alembic_version SET version_num = '0042_future'")
    before = snapshot(path)
    status = m.schema_status(db)
    assert status.state == "newer" and "newer WebMind" in status.detail
    with pytest.raises(m.DatabaseSchemaError, match="newer WebMind"):
        m.ensure_schema(db, auto_migrate=True)
    with pytest.raises(m.DatabaseSchemaError):
        m.migrate(db)
    db.dispose()
    assert snapshot(path) == before and revision(path) == ["0042_future"]


def test_unrecognized_unversioned_database_is_refused_and_untouched(tmp_path):
    path = tmp_path / "w.db"
    with sqlite3.connect(path) as con:  # WebMind-looking tables that match no known schema
        con.execute("CREATE TABLE resources (id TEXT PRIMARY KEY, uri TEXT)")
        con.execute("INSERT INTO resources VALUES ('r1', 'keep-me.html')")
    db = db_at(path)
    status = m.schema_status(db)
    assert status.state == "incompatible" and "missing table 'chunks'" in status.detail
    with pytest.raises(m.DatabaseSchemaError, match="Nothing was changed"):
        m.ensure_schema(db, auto_migrate=True)
    db.dispose()
    con = sqlite3.connect(path)
    assert [r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")] == ["resources"]
    assert con.execute("SELECT * FROM resources").fetchall() == [("r1", "keep-me.html")]
    con.close()


# ----------------------------------------------------------------------------------------- upgrades


def test_pending_migrations_are_never_applied_silently_at_startup(tmp_path):
    path = restore_0_1(tmp_path / "w.db")
    db = db_at(path)
    m.migrate(db)  # adopt and bring to the bundled head
    before = snapshot(path)
    scripts = scripts_with(tmp_path, ADD_TABLE_AND_RECREATE_RESOURCES)
    status = m.schema_status(db, script_location=scripts)
    assert status.state == "outdated" and status.pending == (TEST_REV,)
    with pytest.raises(m.DatabaseSchemaError, match="webmind migrate"):
        m.ensure_schema(db, script_location=scripts)  # default: refuse, do not touch
    assert snapshot(path) == before and revision(path) == [HEAD]

    after = m.ensure_schema(db, auto_migrate=True, script_location=scripts)  # explicit opt-in
    db.dispose()
    assert after.state == "current" and revision(path) == [TEST_REV]
    backups = list(tmp_path.glob(f"w.db.{HEAD}.*.bak"))
    assert len(backups) == 1 and revision(backups[0]) == [HEAD]
    assert snapshot(backups[0]) == before  # the backup is a complete pre-upgrade copy


def test_upgrade_that_rebuilds_a_table_preserves_all_rows_and_dependents(tmp_path):
    """SQLite batch migrations recreate tables; foreign-key cascades must not delete child rows."""
    path = restore_0_1(tmp_path / "w.db")
    before = snapshot(path)
    db = db_at(path)
    report = m.migrate(db, script_location=scripts_with(tmp_path, ADD_TABLE_AND_RECREATE_RESOURCES))
    db.dispose()
    assert report.adopted and report.applied[-1] == TEST_REV and report.backup is not None
    after = snapshot(path)
    assert after["resources"] == before["resources"]  # same rows in every 0.1 column (added columns are extra)
    for table in BASELINE_TABLES - {"resources"}:
        assert after[table] == before[table], table  # chunks, versions, embeddings... all survive
    assert after["__fts__"] == before["__fts__"]
    assert sqlite3.connect(path).execute("PRAGMA integrity_check").fetchone()[0] == "ok"


def test_migration_that_would_silently_break_keyword_search_is_rolled_back(tmp_path):
    """Rebuilding ``chunks`` on SQLite drops its FTS triggers; committing that would leave search stale."""
    path = restore_0_1(tmp_path / "w.db")
    before = snapshot(path)
    scripts = scripts_with(
        tmp_path,
        """
    with op.batch_alter_table("chunks", recreate="always") as batch:
        batch.add_column(sa.Column("test_flag", sa.Boolean(), nullable=True))
""",
    )
    db = db_at(path)
    with pytest.raises(m.MigrationFailedError, match="keyword index objects missing.*chunks_fts_ad"):
        m.migrate(db, script_location=scripts)
    db.dispose()
    assert snapshot(path) == before and revision(path) == []


def test_failed_migration_rolls_back_completely(tmp_path):
    path = restore_0_1(tmp_path / "w.db")
    before = snapshot(path)
    scripts = scripts_with(
        tmp_path,
        ADD_TABLE_AND_RECREATE_RESOURCES
        + """
    op.execute("INSERT INTO test_extra (id) VALUES (1)")
    raise RuntimeError("simulated failure half-way through a migration")
""",
    )
    db = db_at(path)
    with pytest.raises(m.MigrationFailedError, match="rolled back") as err:
        m.migrate(db, script_location=scripts)
    assert "simulated failure" in str(err.value) and "backup" in str(err.value)
    assert m.schema_status(db, script_location=scripts).state == "unversioned"  # even the adoption rolled back
    db.dispose()
    assert snapshot(path) == before and revision(path) == []
    assert "test_extra" not in {r[0] for r in sqlite3.connect(path).execute("SELECT name FROM sqlite_master")}


def test_killed_migration_process_leaves_the_database_unchanged(tmp_path):
    path = restore_0_1(tmp_path / "w.db")
    before = snapshot(path)
    marker = tmp_path / f"started-{uuid.uuid4().hex}"
    scripts = scripts_with(
        tmp_path,
        ADD_TABLE_AND_RECREATE_RESOURCES
        + f"""
    op.execute("INSERT INTO test_extra (id) VALUES (1)")
    import pathlib, time
    pathlib.Path({str(marker)!r}).write_text("in transaction")
    time.sleep(120)
""",
    )
    code = (
        "import sys; from webmind.storage.database import Database; from webmind.storage import migrate as m; "
        "m.migrate(Database(sys.argv[1]), script_location=sys.argv[2], backup=False)"
    )
    proc = subprocess.Popen([sys.executable, "-c", code, f"sqlite:///{path.as_posix()}", str(scripts)])  # noqa: S603
    try:
        deadline = time.monotonic() + 90
        while not marker.exists():
            assert proc.poll() is None, "migration process exited early"
            assert time.monotonic() < deadline, "migration never reached the transaction"
            time.sleep(0.1)
        proc.kill()  # hard kill mid-transaction (TerminateProcess on Windows, SIGKILL elsewhere)
        proc.wait(timeout=30)
    finally:
        if proc.poll() is None:
            proc.kill()
    assert snapshot(path) == before and revision(path) == []
    assert "test_extra" not in {r[0] for r in sqlite3.connect(path).execute("SELECT name FROM sqlite_master")}
    db = db_at(path)
    report = m.migrate(db, script_location=scripts_with(tmp_path / "ok", ADD_TABLE_AND_RECREATE_RESOURCES))
    db.dispose()
    assert report.after.state == "current"  # the lock was released; a normal migration then succeeds


# ----------------------------------------------------------------------------------------- CLI


def test_cli_migrate_status_upgrade_rerun_and_refusal(tmp_path, capsys):
    path = restore_0_1(tmp_path / "w.db")
    config = tmp_path / "webmind.yaml"
    config.write_text(f"database:\n  url: sqlite:///{path.as_posix()}\nllm:\n  provider: none\n", encoding="utf-8")
    before = snapshot(path)

    assert cli(["migrate", "--status", "-c", str(config)]) == 2
    assert "without migration history" in capsys.readouterr().out
    assert cli(["migrate", "--sql", "-c", str(config)]) == 0
    assert "CREATE TABLE sync_leases" in capsys.readouterr().out  # pending after adoption; nothing applied
    assert cli(["migrate", "-c", str(config)]) == 0
    out = capsys.readouterr().out
    assert "adopted the existing 0.1 database" in out and f"up to date at {HEAD}" in out
    assert cli(["migrate", "-c", str(config)]) == 0 and "nothing to do" in capsys.readouterr().out
    assert cli(["migrate", "--status", "-c", str(config)]) == 0
    capsys.readouterr()
    assert snapshot(path) == before

    with sqlite3.connect(path) as con:
        con.execute("UPDATE alembic_version SET version_num = '0042_future'")
    assert cli(["migrate", "-c", str(config)]) == 1
    assert "newer WebMind" in capsys.readouterr().err
    assert cli(["migrate", "--status", "-c", str(config)]) == 1


# ----------------------------------------------------------------------------------------- PostgreSQL (CI)

PG_URL = os.environ.get("WEBMIND_TEST_POSTGRES_URL")
pg = pytest.mark.skipif(not PG_URL, reason="WEBMIND_TEST_POSTGRES_URL not set")


@pytest.fixture
def pg_db():
    from sqlalchemy import create_engine, text

    schema = f"wm_mig_{uuid.uuid4().hex[:8]}"
    admin = create_engine(PG_URL)
    with admin.begin() as c:
        c.execute(text(f'CREATE SCHEMA "{schema}"'))
    sep = "&" if "?" in PG_URL else "?"
    db = Database(f"{PG_URL}{sep}options=-csearch_path%3D{schema}")
    yield db
    db.dispose()
    with admin.begin() as c:
        c.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
    admin.dispose()


@pytest.mark.postgres
@pg
def test_postgres_fresh_schema_matches_models(pg_db):
    report = m.migrate(pg_db)
    assert report.after.state == "current"
    with pg_db.engine.connect() as conn:
        ctx = MigrationContext.configure(conn, opts={"include_object": _pg_managed})
        assert compare_metadata(ctx, Base.metadata) == []
    assert pg_db.check_fts()
    assert m.migrate(pg_db).applied == []


def _pg_managed(obj, name, type_, reflected, compare_to) -> bool:  # noqa: ANN001
    if type_ == "table" and name == "alembic_version":
        return False
    return not ((type_ == "column" and name == "tsv") or (type_ == "index" and name == "ix_chunks_tsv"))


@pytest.mark.postgres
@pg
def test_postgres_0_1_database_is_adopted_with_its_data(pg_db):
    # A WebMind 0.1 PostgreSQL schema, built from the frozen baseline migration (the 0.1 tables + keyword-index
    # DDL, verified against a real 0.1 database), without its migration bookkeeping. Today's models are not used:
    # later migrations change 0.1 tables (0003 adds resources.native_metadata) and add tables (0002 sync_leases).
    from alembic import command

    rev = m._script(None).get_revision(m.BASELINE_REVISION)
    legacy_tables = rev.module.TABLES
    with pg_db.engine.begin() as conn:
        command.upgrade(m._config(connection=conn), m.BASELINE_REVISION)
        conn.execute(text("DROP TABLE alembic_version"))  # 0.1 had no migration history
    with pg_db.engine.connect() as conn:
        insp = inspect(conn)
        present = set(insp.get_table_names())
        shapes = {t: sorted(c["name"] for c in insp.get_columns(t)) for t in legacy_tables}
        has_tsv = "tsv" in shapes["chunks"]
    assert present == set(legacy_tables), present ^ set(legacy_tables)  # exactly the 0.1 tables
    assert "sync_leases" not in present and "alembic_version" not in present
    assert has_tsv  # the 0.1 keyword-index column
    for name, columns in legacy_tables.items():  # exactly the 0.1 columns (plus the tsv column on chunks)
        assert [c for c in shapes[name] if c != "tsv"] == sorted(columns), name
    with pg_db.engine.begin() as conn:
        conn.execute(text("INSERT INTO tenants (id, name, created_at) VALUES ('default', 'default', now())"))
        conn.execute(
            text(
                "INSERT INTO resources (id, tenant_id, connector_id, uri, kind, status, access, current_version, "
                "first_seen_at, links) VALUES ('r1', 'default', 'docs', 'a.html', 'html', 'active', "
                "'{\"visibility\": \"public\"}', 1, now(), '[]')"
            )
        )
        conn.execute(
            text(
                "INSERT INTO chunks (id, tenant_id, resource_id, version, ordinal, heading_path, text, content_hash, "
                "char_count) VALUES ('c1', 'default', 'r1', 1, 0, '[]', 'admission requirements', 'h', 22)"
            )
        )
    assert m.schema_status(pg_db).state == "unversioned"
    with pytest.raises(m.DatabaseSchemaError, match="pending migration"):
        m.ensure_schema(pg_db)  # adopts at the baseline, then refuses to apply later migrations silently
    adopted = m.schema_status(pg_db)
    assert adopted.state == "outdated" and adopted.current == m.BASELINE_REVISION
    assert "0002_sync_leases" in adopted.pending
    report = m.migrate(pg_db)
    assert report.applied == list(adopted.pending) and report.after.state == "current"
    with pg_db.engine.connect() as conn:
        assert conn.execute(text("SELECT version_num FROM alembic_version")).scalar() == HEAD
        leases = {c["name"] for c in inspect(conn).get_columns("sync_leases")}  # created by 0002, not pre-existing
        assert leases == {c.name for c in Base.metadata.tables["sync_leases"].columns}
        assert conn.execute(text("SELECT count(*) FROM sync_leases")).scalar() == 0
        assert (
            conn.execute(text("SELECT count(*) FROM chunks WHERE tsv @@ to_tsquery('english', 'admission')")).scalar()
            == 1
        )
        assert conn.execute(text("SELECT uri FROM resources")).scalar() == "a.html"
        assert conn.execute(text("SELECT id, name FROM tenants")).all() == [("default", "default")]
        assert conn.execute(text("SELECT id, resource_id, text FROM chunks")).all() == [
            ("c1", "r1", "admission requirements")
        ]
