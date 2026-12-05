"""Read-only database engines for external databases (datasets and database sources)."""

from __future__ import annotations

from pathlib import Path

from sqlalchemy import create_engine, event
from sqlalchemy.engine import Engine, make_url

from webmind.core.errors import ConfigurationError


def read_only_engine(
    url: str, base_dir: str | Path, *, what: str = "dataset", connect_timeout: int | None = None
) -> Engine:
    """An engine that cannot write: SQLite opened ``mode=ro`` plus ``query_only``; PostgreSQL and MySQL sessions
    set to READ ONLY. Shared by datasets (live queries) and database sources (indexing). Still use a read-only
    database role: these settings are defence in depth, not a substitute. ``connect_timeout`` (seconds) bounds
    connection attempts to PostgreSQL and MySQL servers."""
    network_args = {"connect_timeout": connect_timeout} if connect_timeout else {}
    u = make_url(url)
    backend = u.get_backend_name()
    if backend == "sqlite":
        db = u.database or ""
        if not db or db == ":memory:":
            raise ConfigurationError(f"{what} sqlite connections must point at a database file")
        p = Path(db)
        if not p.is_absolute():
            p = (Path(base_dir) / p).resolve()
        # mode=ro: the SQLite library itself refuses writes; query_only is a second guard.
        engine = create_engine(
            f"sqlite:///file:{p.as_posix()}?mode=ro&uri=true",
            connect_args={"check_same_thread": False},
        )

        @event.listens_for(engine, "connect")
        def _ro(dbapi_conn, _rec):  # noqa: ANN001
            dbapi_conn.execute("PRAGMA query_only = ON")

        return engine
    if backend == "postgresql":
        engine = create_engine(url, pool_pre_ping=True, connect_args=network_args)

        @event.listens_for(engine, "connect")
        def _ro_pg(dbapi_conn, _rec):  # noqa: ANN001
            cur = dbapi_conn.cursor()
            cur.execute("SET SESSION CHARACTERISTICS AS TRANSACTION READ ONLY")
            cur.close()
            # Commit so a later pool reset (ROLLBACK) cannot revert the session setting.
            dbapi_conn.commit()

        return engine
    if backend in ("mysql", "mariadb"):
        engine = create_engine(url, pool_pre_ping=True, connect_args=network_args)

        @event.listens_for(engine, "connect")
        def _ro_my(dbapi_conn, _rec):  # noqa: ANN001
            cur = dbapi_conn.cursor()
            cur.execute("SET SESSION TRANSACTION READ ONLY")
            cur.close()
            dbapi_conn.commit()

        return engine
    raise ConfigurationError(f"unsupported {what} backend '{backend}' (sqlite, postgresql, mysql)")
