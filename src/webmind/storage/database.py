"""Metadata database runtime (engine, sessions, schema management via ``webmind.storage.migrate``)."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from sqlalchemy import create_engine, event, select, text
from sqlalchemy.engine import Engine, make_url
from sqlalchemy.orm import Session, sessionmaker

from webmind.core.errors import ConfigurationError
from webmind.storage.models import IndexSetting


def _resolve_sqlite_url(url: str, base_dir: str | Path) -> str:
    u = make_url(url)
    db = u.database
    if db and db != ":memory:" and not db.startswith("file:"):
        p = Path(db)
        if not p.is_absolute():
            p = (Path(base_dir) / p).resolve()
        p.parent.mkdir(parents=True, exist_ok=True)
        u = u.set(database=str(p))
    return u.render_as_string(hide_password=False)


class Database:
    def __init__(self, url: str, *, base_dir: str | Path = ".", echo: bool = False) -> None:
        self.url = url
        backend = make_url(url).get_backend_name()
        if backend not in ("sqlite", "postgresql"):
            raise ConfigurationError(f"unsupported metadata database '{backend}' (supported: sqlite, postgresql)")
        self.dialect = backend
        kwargs: dict = {"echo": echo, "future": True}
        if backend == "sqlite":
            url = _resolve_sqlite_url(url, base_dir)
            kwargs["connect_args"] = {"check_same_thread": False, "timeout": 30}
        else:
            kwargs["pool_pre_ping"] = True
        self.engine: Engine = create_engine(url, **kwargs)
        self.sqlite_path: Path | None = None
        if backend == "sqlite":
            event.listen(self.engine, "connect", self._sqlite_pragmas)
            database = make_url(url).database
            if database and database != ":memory:" and not database.startswith("file:"):
                self.sqlite_path = Path(database)
        self._sessions = sessionmaker(self.engine, expire_on_commit=False)
        self._write_engine: Engine | None = None
        self._write_sessions: sessionmaker | None = None

    @staticmethod
    def _sqlite_pragmas(dbapi_conn, _record) -> None:  # noqa: ANN001
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA foreign_keys=ON")
        cur.execute("PRAGMA journal_mode=WAL")
        cur.execute("PRAGMA synchronous=NORMAL")
        cur.close()

    @property
    def display_url(self) -> str:
        """Human-readable location (password hidden; SQLite shown as its plain file path)."""
        if self.sqlite_path is not None:
            return f"sqlite:///{self.sqlite_path}"
        return self.engine.url.render_as_string(hide_password=True)

    def prepare_schema(self, *, auto_migrate: bool = False) -> None:
        """Start-up schema check: create a new database's schema, adopt a 0.1 database, refuse anything
        else that would need a migration unless ``auto_migrate`` (see :mod:`webmind.storage.migrate`)."""
        from webmind.storage.migrate import ensure_schema

        ensure_schema(self, auto_migrate=auto_migrate)

    def create_schema(self) -> None:
        """Backward-compatible alias of :meth:`prepare_schema` (never applies pending migrations)."""
        self.prepare_schema(auto_migrate=False)

    def migration_engine(self) -> tuple[Engine, bool]:
        """Engine for schema changes, and whether the caller must dispose of it.

        pysqlite does not wrap DDL in a transaction by default, so file-based SQLite gets a dedicated engine
        that issues ``BEGIN IMMEDIATE``: migrations become atomic and take the write lock up front."""
        if self.sqlite_path is None:
            return self.engine, False
        engine = create_engine(self.engine.url, connect_args={"timeout": 30})

        @event.listens_for(engine, "connect")
        def _manual_transactions(dbapi_conn, _record) -> None:  # noqa: ANN001
            dbapi_conn.isolation_level = None
            # Table rebuilds (Alembic batch mode) rename a copy into place; modern SQLite would re-validate
            # triggers that reference the table mid-rebuild and fail. Foreign keys stay OFF (the default on
            # this engine), so dropping the old copy never cascades into child rows.
            dbapi_conn.execute("PRAGMA legacy_alter_table=ON")

        @event.listens_for(engine, "begin")
        def _begin_immediate(conn) -> None:  # noqa: ANN001
            conn.exec_driver_sql("BEGIN IMMEDIATE")

        return engine, True

    @property
    def write_engine(self) -> Engine:
        """Engine for short coordination writes (leases, job state) that must not fail spuriously.

        In SQLite WAL mode a deferred transaction can fail at once with "database is locked" when its
        read snapshot cannot be upgraded to a write; ``BEGIN IMMEDIATE`` takes the write lock first and
        waits (busy timeout) instead. Other databases use the main engine."""
        if self.sqlite_path is None:
            return self.engine
        if self._write_engine is None:
            engine = create_engine(self.engine.url, connect_args={"check_same_thread": False, "timeout": 30})

            @event.listens_for(engine, "connect")
            def _connect(dbapi_conn, record) -> None:  # noqa: ANN001
                self._sqlite_pragmas(dbapi_conn, record)
                dbapi_conn.isolation_level = None

            @event.listens_for(engine, "begin")
            def _begin_immediate(conn) -> None:  # noqa: ANN001
                conn.exec_driver_sql("BEGIN IMMEDIATE")

            self._write_engine = engine
        return self._write_engine

    def check_fts(self) -> bool:
        try:
            with self.engine.connect() as conn:
                if self.dialect == "sqlite":
                    conn.execute(text("SELECT count(*) FROM chunks_fts"))
                else:
                    conn.execute(text("SELECT to_tsvector('english', 'ok')"))
            return True
        except Exception:
            return False

    @contextmanager
    def session(self) -> Iterator[Session]:
        s = self._sessions()
        try:
            yield s
            s.commit()
        except BaseException:
            s.rollback()
            raise
        finally:
            s.close()

    @contextmanager
    def write_session(self) -> Iterator[Session]:
        """A session whose transaction takes the write lock before its first statement (SQLite: ``BEGIN IMMEDIATE``).

        Used for writes that are guarded by a lease check (``Lease.assert_held``): the check and the writes that
        depend on it are then one atomic unit, so a takeover cannot slip in between them."""
        if self._write_sessions is None:
            self._write_sessions = sessionmaker(self.write_engine, expire_on_commit=False)
        s = self._write_sessions()
        try:
            yield s
            s.commit()
        except BaseException:
            s.rollback()
            raise
        finally:
            s.close()

    # -- small key/value settings ---------------------------------------------
    def get_setting(self, key: str) -> str | None:
        with self.session() as s:
            row = s.get(IndexSetting, key)
            return row.value if row else None

    def set_setting(self, key: str, value: str) -> None:
        with self.session() as s:
            row = s.get(IndexSetting, key)
            if row:
                row.value = value
            else:
                s.add(IndexSetting(key=key, value=value))

    def bump_generation(self, tenant_id: str) -> None:
        key = f"index_generation:{tenant_id}"
        with self.session() as s:
            row = s.execute(select(IndexSetting).where(IndexSetting.key == key)).scalar_one_or_none()
            if row:
                row.value = str(int(row.value) + 1)
            else:
                s.add(IndexSetting(key=key, value="1"))

    def generation(self, tenant_id: str) -> int:
        v = self.get_setting(f"index_generation:{tenant_id}")
        return int(v) if v else 0

    def dispose(self) -> None:
        if self._write_engine is not None:
            self._write_engine.dispose()
        self.engine.dispose()
