"""Schema migrations for the WebMind metadata database (Alembic, bundled with the package).

States of a database, as seen by :func:`schema_status`:

``empty``         no WebMind tables: the schema is created at start-up (nothing to lose).
``unversioned``   a WebMind 0.1 database without migration history. After verifying every 0.1 table,
                  column and the keyword index, it is *adopted* at the baseline revision: only the
                  ``alembic_version`` bookkeeping row is written, no table or row is touched.
``current``       at the newest revision this WebMind knows.
``outdated``      older revision: pending migrations are applied only by ``webmind migrate`` or with
                  ``database.auto_migrate: true``, never silently.
``newer``         written by a newer WebMind: refused (upgrade WebMind or restore a backup).
``incompatible``  tables that look like WebMind's but do not match any known schema: refused, untouched.

Every change runs in one transaction holding a lock (SQLite ``BEGIN IMMEDIATE``; PostgreSQL advisory
transaction lock): all pending revisions apply, or none do, and concurrent migrators serialize.
File-based SQLite databases with data are copied with the SQLite backup API before an upgrade.
"""

from __future__ import annotations

import contextlib
import io
import logging
import sqlite3
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING

from alembic import command
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import Connection, inspect

from webmind.core.errors import ConfigurationError
from webmind.version import __version__

if TYPE_CHECKING:
    from webmind.storage.database import Database

log = logging.getLogger("webmind.migrate")

MIGRATIONS_DIR = Path(__file__).with_name("migrations")
BASELINE_REVISION = "0001_baseline"
_PG_LOCK_ID = 0x5745424D  # "WEBM": serializes concurrent migrators on PostgreSQL


class DatabaseSchemaError(ConfigurationError):
    """The database schema cannot be used as it is (outdated, newer than this WebMind, or unrecognized)."""


class MigrationFailedError(DatabaseSchemaError):
    """A migration raised; its transaction was rolled back."""


@dataclass(frozen=True)
class SchemaStatus:
    state: str  # empty | unversioned | current | outdated | newer | incompatible
    current: str | None
    head: str
    pending: tuple[str, ...] = ()
    detail: str = ""

    def summary(self) -> str:
        if self.state == "empty":
            return f"empty database: the schema will be created at {self.head}"
        if self.state == "unversioned":
            more = f"; then {len(self.pending)} pending migration(s)" if self.pending else ""
            return f"WebMind 0.1 database without migration history: will be adopted at {BASELINE_REVISION}{more}"
        if self.state == "current":
            return f"up to date at {self.current}"
        if self.state == "outdated":
            return f"at {self.current}; {len(self.pending)} pending migration(s): {', '.join(self.pending)}"
        return self.detail


@dataclass
class MigrationReport:
    before: SchemaStatus
    after: SchemaStatus
    adopted: bool = False
    applied: list[str] = field(default_factory=list)
    backup: Path | None = None


# --------------------------------------------------------------------------- internals


def _script(script_location: str | Path | None) -> ScriptDirectory:
    return ScriptDirectory(str(script_location or MIGRATIONS_DIR))


def _config(
    *,
    connection: Connection | None = None,
    script_location: str | Path | None = None,
    url: str | None = None,
    output: io.StringIO | None = None,
) -> Config:
    cfg = Config(output_buffer=output) if output is not None else Config()
    cfg.set_main_option("script_location", str(script_location or MIGRATIONS_DIR).replace("%", "%%"))
    if url:
        cfg.set_main_option("sqlalchemy.url", url.replace("%", "%%"))
    cfg.attributes["connection"] = connection
    return cfg


def _baseline_tables(script: ScriptDirectory) -> dict[str, list[str]]:
    rev = script.get_revision(BASELINE_REVISION)
    assert rev is not None
    return rev.module.TABLES


def _chain(script: ScriptDirectory, base: str | None, head: str) -> tuple[str, ...]:
    """Revisions after ``base`` up to and including ``head``, in the order they apply."""
    revs = [r.revision for r in script.iterate_revisions(head, base) if r.revision != base]
    return tuple(reversed(revs))


def _baseline_problems(conn: Connection, script: ScriptDirectory) -> list[str]:
    insp = inspect(conn)
    present = set(insp.get_table_names())
    problems: list[str] = []
    for table, columns in _baseline_tables(script).items():
        if table not in present:
            problems.append(f"missing table '{table}'")
            continue
        have = {c["name"] for c in insp.get_columns(table)}
        missing = sorted(set(columns) - have)
        if missing:
            problems.append(f"table '{table}' lacks column(s) {', '.join(missing)}")
    if conn.dialect.name == "sqlite" and "chunks_fts" not in present:
        problems.append("missing keyword index 'chunks_fts'")
    if conn.dialect.name == "postgresql" and "chunks" in present:
        if "tsv" not in {c["name"] for c in insp.get_columns("chunks")}:
            problems.append("missing keyword index column 'chunks.tsv'")
    return problems


def _status(conn: Connection, script: ScriptDirectory) -> SchemaStatus:
    head = script.get_current_head()
    assert head is not None
    heads = MigrationContext.configure(conn).get_current_heads()
    if not heads:
        ours = set(inspect(conn).get_table_names()) & set(_baseline_tables(script))
        if not ours:
            return SchemaStatus("empty", None, head, _chain(script, None, head))
        problems = _baseline_problems(conn, script)
        if problems:
            return SchemaStatus(
                "incompatible",
                None,
                head,
                detail="the database has WebMind tables but no migration history, and does not match the "
                "WebMind 0.1 schema (" + "; ".join(problems) + "). Nothing was changed.",
            )
        return SchemaStatus("unversioned", None, head, _chain(script, BASELINE_REVISION, head))
    if len(heads) > 1:
        return SchemaStatus("incompatible", ", ".join(heads), head, detail=f"multiple schema heads recorded: {heads}")
    current = heads[0]
    try:
        known = script.get_revision(current) is not None
    except Exception:  # alembic raises when the revision id is not in this package
        known = False
    if not known:
        return SchemaStatus(
            "newer",
            current,
            head,
            detail=f"the database schema '{current}' was written by a newer WebMind than this one ({__version__}, "
            f"schema {head}). Upgrade WebMind, or restore a backup made with this version. Nothing was changed.",
        )
    if current == head:
        return SchemaStatus("current", current, head)
    try:
        pending = _chain(script, current, head)
    except Exception as exc:  # pragma: no cover - a revision outside the main line
        return SchemaStatus(
            "incompatible", current, head, detail=f"schema '{current}' is not on the path to {head}: {exc}"
        )
    return SchemaStatus("outdated", current, head, pending)


def _check_invariants(conn: Connection) -> None:
    """Objects a migration must never lose silently. SQLite table rebuilds (batch mode) drop the triggers of
    the rebuilt table, which would leave keyword search silently stale; such a migration must recreate them.
    Update this check together with any migration that deliberately redesigns the keyword index."""
    if conn.dialect.name == "sqlite":
        names = {
            r[0] for r in conn.exec_driver_sql("SELECT name FROM sqlite_master WHERE type IN ('table', 'trigger')")
        }
        missing = sorted({"chunks_fts", "chunks_fts_ai", "chunks_fts_ad"} - names)
    elif conn.dialect.name == "postgresql":
        cols = {c["name"] for c in inspect(conn).get_columns("chunks")}
        missing = [] if "tsv" in cols else ["chunks.tsv"]
    else:  # pragma: no cover - unsupported dialects are rejected by Database
        missing = []
    if missing:
        raise RuntimeError(f"keyword index objects missing after migration: {', '.join(missing)}")


def _refuse(status: SchemaStatus) -> None:
    if status.state in ("newer", "incompatible"):
        raise DatabaseSchemaError(status.detail)


@contextlib.contextmanager
def _locked(db: Database) -> Iterator[Connection]:
    engine, owned = db.migration_engine()
    try:
        with engine.begin() as conn:  # SQLite: BEGIN IMMEDIATE (see Database.migration_engine)
            if conn.dialect.name == "postgresql":
                conn.exec_driver_sql(f"SELECT pg_advisory_xact_lock({_PG_LOCK_ID})")
            yield conn
    finally:
        if owned:
            engine.dispose()


def _backup(db: Database, status: SchemaStatus) -> Path | None:
    path = db.sqlite_path
    if path is None or not path.exists():
        return None
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    dest = path.with_name(f"{path.name}.{status.current or 'v0.1'}.{stamp}.bak")
    src, dst = sqlite3.connect(path), sqlite3.connect(dest)
    try:
        with dst:
            src.backup(dst)
    finally:
        src.close()
        dst.close()
    return dest


# --------------------------------------------------------------------------- public API


def schema_status(db: Database, *, script_location: str | Path | None = None) -> SchemaStatus:
    with db.engine.connect() as conn:
        return _status(conn, _script(script_location))


def migrate(
    db: Database,
    *,
    upgrade: bool = True,
    backup: bool = True,
    script_location: str | Path | None = None,
) -> MigrationReport:
    """Create (empty), adopt (unversioned 0.1) and, when ``upgrade``, apply pending revisions. Atomic."""
    script = _script(script_location)
    before = schema_status(db, script_location=script_location)
    _refuse(before)
    will_change_data_schema = upgrade and bool(before.pending) and before.state in ("outdated", "unversioned")
    backup_path = _backup(db, before) if backup and will_change_data_schema else None
    adopted = False
    applied: list[str] = []
    try:
        with _locked(db) as conn:
            now = _status(conn, script)  # re-check under the lock: another process may have migrated
            _refuse(now)
            cfg = _config(connection=conn, script_location=script_location)
            if now.state == "unversioned":
                command.stamp(cfg, BASELINE_REVISION)  # bookkeeping row only; no table or data changes
                adopted = True
            if now.state == "empty" or (upgrade and now.pending):
                command.upgrade(cfg, "head")
                _check_invariants(conn)  # still inside the transaction: a violation rolls everything back
                applied = list(now.pending)
    except DatabaseSchemaError:
        raise
    except Exception as exc:
        where = before.current or ("no schema" if before.state == "empty" else "WebMind 0.1 (unversioned)")
        saved = f" A backup was written to {backup_path}." if backup_path else ""
        raise MigrationFailedError(
            f"migration failed ({type(exc).__name__}: {exc}). The transaction was rolled back; the database "
            f"remains at {where}.{saved}"
        ) from exc
    return MigrationReport(
        before=before,
        after=schema_status(db, script_location=script_location),
        adopted=adopted,
        applied=applied,
        backup=backup_path,
    )


def ensure_schema(
    db: Database, *, auto_migrate: bool = False, script_location: str | Path | None = None
) -> SchemaStatus:
    """Start-up check. Creates an empty database's schema and adopts a 0.1 database (both without touching
    any data). Pending migrations are applied only when ``auto_migrate`` is set; otherwise this refuses to
    start with instructions, so a schema never changes silently under existing data."""
    status = schema_status(db, script_location=script_location)
    if status.state == "current":
        return status
    _refuse(status)
    report = migrate(db, upgrade=auto_migrate or status.state == "empty", script_location=script_location)
    if status.state == "empty":
        log.info("created the WebMind database schema at %s", report.after.current)
    if report.adopted:
        log.warning(
            "existing WebMind 0.1 database adopted at schema %s (verified; no tables or rows were changed)",
            BASELINE_REVISION,
        )
    if report.applied and status.state != "empty":
        log.warning("applied database migration(s) %s (backup: %s)", ", ".join(report.applied), report.backup)
    after = report.after
    if after.state == "outdated":
        raise DatabaseSchemaError(
            f"the database schema is at {after.current} but this WebMind ({__version__}) needs {after.head}: "
            f"{len(after.pending)} pending migration(s) ({', '.join(after.pending)}). Back up the database and "
            "run `webmind migrate`, or set `database.auto_migrate: true`."
        )
    return after


def render_sql(url: str, *, from_revision: str | None = None, script_location: str | Path | None = None) -> str:
    """SQL that ``migrate`` would run, rendered for review (offline; nothing is executed)."""
    out = io.StringIO()
    cfg = _config(url=url, script_location=script_location, output=out)
    command.upgrade(cfg, f"{from_revision}:head" if from_revision else "head", sql=True)
    return out.getvalue()


def describe(report: MigrationReport) -> list[str]:
    lines: list[str] = []
    if report.before.state == "empty":
        lines.append(f"created schema at {report.after.current}")
    if report.adopted:
        lines.append(f"adopted the existing 0.1 database at {BASELINE_REVISION} (verified; no data changed)")
    if report.applied and report.before.state != "empty":
        lines.append(f"applied: {', '.join(report.applied)}")
    if report.backup:
        lines.append(f"backup: {report.backup}")
    if not lines:
        lines.append("nothing to do")
    return lines


__all__ = [
    "BASELINE_REVISION",
    "DatabaseSchemaError",
    "MigrationFailedError",
    "MigrationReport",
    "SchemaStatus",
    "describe",
    "ensure_schema",
    "migrate",
    "render_sql",
    "schema_status",
]
