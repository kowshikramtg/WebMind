"""Database source connector: index rows of configured tables as documents.

Each row of a configured table becomes one document (``<table id>/<key>``), rendered as escaped HTML. The
configured title, content and field columns form its text; optional label and ACL columns become WebMind native
metadata (``webmind:label:*``, ``webmind:acl:*``), so G2 conditions and native-ACL narrowing apply per row.

Safety:

- **Read-only connection:** ``storage.readonly.read_only_engine` (SQLite ``mode=ro`` + ``query_only``,
  PostgreSQL/MySQL READ ONLY sessions). Use a read-only database role as well.
- **No SQL text from configuration:** tables and columns are reflected and checked; every query is built with
  SQLAlchemy from those names, and ``where`` filters are equality/IN with bound values.
- **Bounded:** keyset pagination (``page_size``), at most ``max_rows`` rows per table (a truncated listing never
  deletes anything), documents above ``ingestion.max_document_bytes`` are rejected.
- **Credentials:** ``password`` is a secret injected into the URL only when connecting; the URL shown anywhere is
  masked and every error is redacted.

Change tracking:

- **Every sync** compares a hash of each row's configured columns with the stored one, so unchanged rows are not
  re-ingested (``not_modified``).
- **Full sync** (default): every row's key is listed, so deleted rows are detected.
- **Incremental** (``incremental.enabled``, every table has an ``updated`` column): only rows with
  ``updated >= checkpoint - lookback`` are listed. The checkpoint is the largest ``updated`` value seen by the
  last fully successful sync. Rows deleted in the meantime are only detected by the next full sync, which runs
  every ``incremental.full_every`` syncs (and whenever there is no valid checkpoint). Reliable only if ``updated``
  is set on every insert and update; ``lookback_seconds`` absorbs transactions that commit late.
"""

from __future__ import annotations

import asyncio
import hashlib
import html
import json
import re
from collections.abc import AsyncIterator
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Literal
from urllib.parse import quote, unquote

from pydantic import Field, SecretStr, field_validator, model_validator
from sqlalchemy import MetaData, Table, and_, select, true
from sqlalchemy.engine import Engine, make_url

from webmind.core.config import ConfigModel, SourceBase, WebMindConfig
from webmind.core.errors import ConnectorError
from webmind.ingestion.connectors.base import (
    FetchResult,
    HealthCheck,
    PreviousState,
    ResourceRef,
    SourceConnector,
    redact,
)
from webmind.storage.readonly import read_only_engine

_IDENT = r"^[A-Za-z_][A-Za-z0-9_$]{0,62}$"
_TABLE = r"^([A-Za-z_][A-Za-z0-9_$]{0,62}\.)?[A-Za-z_][A-Za-z0-9_$]{0,62}$"
_PLACEHOLDER = re.compile(r"\{([A-Za-z_][A-Za-z0-9_$]*)\}")
_Scalar = str | int | float | bool
_RENDER_VERSION = 1


class DatabaseTable(ConfigModel):
    name: str = Field(pattern=_TABLE, description="[schema.]table")
    id: str | None = Field(default=None, pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_\-]{0,63}$", description="URI prefix")
    key: str = Field(pattern=_IDENT, description="Unique, non-null key column (one document per key)")
    title: str | None = Field(default=None, pattern=_IDENT)
    content: list[str] = Field(min_length=1, description="Text columns forming the document body")
    fields: list[str] = Field(default_factory=list, description="Columns shown as 'name: value' lines")
    updated: str | None = Field(default=None, pattern=_IDENT, description="Last-modified column (incremental)")
    url: str | None = Field(default=None, description="Public URL template, e.g. https://app/x/{id}")
    labels: dict[str, str] = Field(default_factory=dict, description="label key -> column (webmind:label:*)")
    acl_users: str | None = Field(
        default=None, pattern=_IDENT, description="Column listing user ids (row ACL; empty: none)"
    )
    acl_groups: str | None = Field(default=None, pattern=_IDENT, description="Column listing groups (row ACL)")
    where: dict[str, _Scalar | list[_Scalar]] = Field(default_factory=dict, description="Equality/IN filters")
    max_rows: int = Field(default=50_000, ge=1, le=1_000_000)

    @property
    def prefix(self) -> str:
        return self.id or self.name.rpartition(".")[2]

    def columns(self) -> list[str]:
        cols = [self.key, *(c for c in [self.title, self.updated, self.acl_users, self.acl_groups] if c)]
        cols += [*self.content, *self.fields, *self.labels.values(), *self.where]
        cols += _PLACEHOLDER.findall(self.url or "")
        return list(dict.fromkeys(cols))

    @model_validator(mode="after")
    def _check(self) -> DatabaseTable:
        for c in [*self.content, *self.fields, *self.labels.values(), *self.where]:
            if not re.match(_IDENT, c):
                raise ValueError(f"table '{self.name}': invalid column name '{c}'")
        for k in self.labels:
            if not re.match(r"^[a-z0-9_.-]{1,64}$", k):
                raise ValueError(f"table '{self.name}': invalid label key '{k}' (lowercase letters, digits, _.-)")
        if self.url is not None:
            if not re.match(r"^https?://", self.url):
                raise ValueError(f"table '{self.name}': url must start with http:// or https://")
            for c in _PLACEHOLDER.findall(self.url):
                if not re.match(_IDENT, c):
                    raise ValueError(f"table '{self.name}': invalid url placeholder '{c}'")
        return self


class DatabaseIncremental(ConfigModel):
    enabled: bool = False
    lookback_seconds: int = Field(default=300, ge=0, le=86_400)
    full_every: int = Field(default=24, ge=1, le=10_000, description="Every Nth sync is a full reconciliation")


class DatabaseSourceConfig(SourceBase):
    type: Literal["database"]
    connection: str = Field(description="SQLAlchemy URL (sqlite, postgresql, mysql); use a read-only role")
    password: SecretStr | None = Field(default=None, description="Injected into the URL only when connecting")
    tables: list[DatabaseTable] = Field(min_length=1)
    page_size: int = Field(default=500, ge=10, le=5000)
    connect_timeout_seconds: int = Field(default=10, ge=1, le=300, description="PostgreSQL/MySQL connect timeout")
    incremental: DatabaseIncremental = Field(default_factory=DatabaseIncremental)

    @field_validator("connection")
    @classmethod
    def _url(cls, v: str) -> str:
        try:
            u = make_url(v)
        except Exception as exc:
            raise ValueError("connection is not a valid SQLAlchemy URL") from exc
        backend = u.get_backend_name()
        if backend not in ("sqlite", "postgresql", "mysql", "mariadb"):
            raise ValueError(f"unsupported database backend '{backend}' (sqlite, postgresql, mysql)")
        if backend == "sqlite" and (not u.database or u.database == ":memory:"):
            raise ValueError("sqlite connections must point at a database file")
        return v

    @model_validator(mode="after")
    def _check(self) -> DatabaseSourceConfig:
        ids = [t.prefix for t in self.tables]
        if len(set(ids)) != len(ids):
            raise ValueError("table ids (URI prefixes) must be unique; set `id` for tables with the same name")
        if self.incremental.enabled:
            missing = [t.name for t in self.tables if t.updated is None]
            if missing:
                raise ValueError(f"incremental sync needs an `updated` column on every table (missing: {missing})")
        return self


def check_config(cfg: WebMindConfig, source: DatabaseSourceConfig) -> None:
    """Whole-configuration checks: row ACL columns are enforced by policy model 2 only; under model 1 they would
    be silently ignored (widening access), so they are rejected."""
    if cfg.policy_model == 1 and any(t.acl_users or t.acl_groups for t in source.tables):
        raise ValueError(
            f"source '{source.id}': acl_users/acl_groups need `policy_model: 2` (policy model 1 ignores native ACLs)"
        )


def _jsonable(v: Any) -> Any:
    if isinstance(v, (datetime, date)):
        return v.isoformat()
    if isinstance(v, Decimal):
        return str(v)
    if isinstance(v, (bytes, bytearray, memoryview)):
        return f"(binary, {len(bytes(v))} bytes)"
    return v


def _text(v: Any) -> str:
    v = _jsonable(v)
    return "" if v is None else str(v)


def _list(v: Any) -> list[str]:
    if v is None:
        return []
    if isinstance(v, (list, tuple)):
        return [str(x).strip() for x in v if str(x).strip()]
    return [x.strip() for x in str(v).split(",") if x.strip()]


class DatabaseConnector(SourceConnector):
    type = "database"

    @classmethod
    def from_config(cls, cfg: WebMindConfig, source: DatabaseSourceConfig) -> DatabaseConnector:
        return cls(source, base_dir=cfg.base_dir, max_bytes=cfg.ingestion.max_document_bytes)

    def __init__(self, cfg: DatabaseSourceConfig, *, base_dir: str = ".", max_bytes: int = 10_000_000) -> None:
        super().__init__(cfg.id)
        self.cfg = cfg
        self.base_dir = base_dir
        self.max_bytes = max_bytes
        self._engine_obj: Engine | None = None
        self._tables: dict[str, Table] = {}
        self._rows: dict[str, dict[str, Any]] = {}  # rows of the page being processed (discover -> fetch)
        self._resume: dict[str, Any] | None = None
        self._next: dict[str, Any] | None = None
        self.mode: Literal["full", "incremental"] = "full"

    # -- connection --------------------------------------------------------------------------------
    def _engine(self) -> Engine:
        if self._engine_obj is None:
            url = make_url(self.cfg.connection)
            if self.cfg.password is not None:
                url = url.set(password=self.cfg.password.get_secret_value())
            try:
                self._engine_obj = read_only_engine(
                    url.render_as_string(hide_password=False),
                    self.base_dir,
                    what="database source",
                    connect_timeout=self.cfg.connect_timeout_seconds,
                )
            except Exception as exc:
                raise ConnectorError(self._clean(f"cannot open the database: {exc}")) from None
        return self._engine_obj

    def _clean(self, text: str) -> str:
        return redact(self.cfg, text)

    def _table(self, t: Any) -> Table:
        if t.prefix not in self._tables:
            schema, _, name = t.name.rpartition(".")
            try:
                table = Table(name, MetaData(), schema=schema or None, autoload_with=self._engine())
            except Exception as exc:
                raise ConnectorError(self._clean(f"table '{t.name}': {type(exc).__name__}: {exc}")) from None
            missing = [c for c in t.columns() if c not in table.c]
            if missing:
                raise ConnectorError(f"table '{t.name}' has no column(s) {', '.join(missing)}")
            self._tables[t.prefix] = table
        return self._tables[t.prefix]

    def _filters(self, t: Any, table: Table) -> list[Any]:
        out = []
        for col, want in t.where.items():
            out.append(table.c[col].in_(want) if isinstance(want, list) else table.c[col] == want)
        return out

    # -- checkpoints -----------------------------------------------------------------------------
    def resume(self, checkpoint: dict[str, Any] | None) -> None:
        self._resume = checkpoint

    def checkpoint(self) -> dict[str, Any] | None:
        return self._next if self.cfg.incremental.enabled else None

    def _incremental_since(self, t: Any) -> Any | None:
        cp = self._resume or {}
        entry = (cp.get("tables") or {}).get(t.prefix)
        if not isinstance(entry, dict):
            return None
        kind, value = entry.get("kind"), entry.get("value")
        if kind == "datetime" and isinstance(value, str):
            return datetime.fromisoformat(value) - timedelta(seconds=self.cfg.incremental.lookback_seconds)
        if kind == "number" and isinstance(value, (int, float)):
            return value  # version counters: inclusive bound (boundary rows are re-read, unchanged rows skipped)
        return None

    def _plan_mode(self) -> None:
        inc = self.cfg.incremental
        cp = self._resume or {}
        since_full = cp.get("since_full")
        usable = (
            inc.enabled
            and isinstance(since_full, int)
            and since_full + 1 < inc.full_every
            and all(self._incremental_since(t) is not None for t in self.cfg.tables)
        )
        self.mode = "incremental" if usable else "full"
        self._next = {"tables": {}, "since_full": (since_full + 1) if usable else 0}

    def _track(self, t: Any, value: Any) -> None:
        if value is None or self._next is None:
            return
        tables = self._next["tables"]
        if isinstance(value, datetime):
            entry = {"kind": "datetime", "value": value.isoformat()}
            prev = tables.get(t.prefix)
            if prev is None or datetime.fromisoformat(prev["value"]) < value:
                tables[t.prefix] = entry
        elif isinstance(value, (int, float)) and not isinstance(value, bool):
            prev = tables.get(t.prefix)
            if prev is None or prev["value"] < value:
                tables[t.prefix] = {"kind": "number", "value": value}

    # -- discovery and fetch ---------------------------------------------------------------------
    def _uri(self, t: Any, key: Any) -> str:
        return f"{t.prefix}/{quote(str(key), safe='')}"

    def _hint(self, t: Any, row: dict[str, Any]) -> str:
        # The render version makes a change of the document format re-ingest unchanged rows.
        material = {"_render": _RENDER_VERSION, **{c: _jsonable(row.get(c)) for c in t.columns()}}
        return hashlib.sha256(json.dumps(material, sort_keys=True, default=str).encode()).hexdigest()[:32]

    def _page(self, t: Any, after: Any, since: Any) -> list[dict[str, Any]]:
        table = self._table(t)
        key = table.c[t.key]
        cond = self._filters(t, table)
        if after is not None:
            cond.append(key > after)
        if since is not None:
            cond.append(table.c[t.updated] >= since)
        stmt = select(*[table.c[c] for c in t.columns()]).where(and_(*cond) if cond else true())
        stmt = stmt.order_by(key).limit(self.cfg.page_size)
        with self._engine().connect() as conn:
            return [dict(r._mapping) for r in conn.execute(stmt)]

    async def discover(self) -> AsyncIterator[ResourceRef]:
        self.discovery_complete = False
        self.changes_only = False
        self._plan_mode()
        truncated = False
        for t in self.cfg.tables:
            since = self._incremental_since(t) if self.mode == "incremental" else None
            if self.mode == "incremental" and t.updated is not None:
                # Keep the previous high-water mark if nothing changed in this table.
                prev = ((self._resume or {}).get("tables") or {}).get(t.prefix)
                if prev is not None and self._next is not None:
                    self._next["tables"][t.prefix] = prev
            after: Any = None
            count = 0
            while True:
                try:
                    rows = await asyncio.to_thread(self._page, t, after, since)
                except ConnectorError:
                    raise
                except Exception as exc:
                    raise ConnectorError(self._clean(f"table '{t.name}': {type(exc).__name__}: {exc}")) from None
                if not rows:
                    break
                for row in rows:
                    key = row[t.key]
                    if key is None:
                        continue
                    if count >= t.max_rows:
                        truncated = True
                        break
                    count += 1
                    uri = self._uri(t, key)
                    self._rows = {uri: row}  # only the current row is held: fetch() follows each yield
                    if t.updated is not None:
                        self._track(t, row.get(t.updated))
                    yield ResourceRef(
                        uri=uri, title=_text(row.get(t.title)) if t.title else None, change_hint=self._hint(t, row)
                    )
                if truncated or len(rows) < self.cfg.page_size:
                    break
                after = rows[-1][t.key]
        self._rows = {}
        if self.mode == "incremental":
            self.changes_only = True  # unlisted rows are unchanged; deletions wait for the next full sync
        else:
            self.discovery_complete = not truncated  # truncated: missing rows are confirmed one by one

    def _locate(self, uri: str) -> tuple[Any, Any] | None:
        prefix, _, raw = uri.partition("/")
        for t in self.cfg.tables:
            if t.prefix == prefix and raw:
                table = self._table(t)
                key = unquote(raw)
                try:
                    pytype = table.c[t.key].type.python_type
                    value = pytype(key) if pytype in (int, float) else key
                except (NotImplementedError, ValueError):
                    value = key
                return t, value
        return None

    def _load_one(self, uri: str) -> tuple[Any, dict[str, Any] | None] | None:
        located = self._locate(uri)
        if located is None:
            return None
        t, key = located
        table = self._table(t)
        cond = [table.c[t.key] == key, *self._filters(t, table)]
        stmt = select(*[table.c[c] for c in t.columns()]).where(and_(*cond)).limit(1)
        with self._engine().connect() as conn:
            row = conn.execute(stmt).first()
        return t, (dict(row._mapping) if row is not None else None)

    async def fetch(self, ref: ResourceRef, previous: PreviousState | None = None) -> FetchResult:
        now = datetime.now(timezone.utc)
        row = self._rows.pop(ref.uri, None)
        t = next((x for x in self.cfg.tables if ref.uri.startswith(f"{x.prefix}/")), None)
        if row is None:
            try:
                loaded = await asyncio.to_thread(self._load_one, ref.uri)
            except Exception as exc:
                return FetchResult(status="error", uri=ref.uri, error=self._clean(f"{type(exc).__name__}: {exc}"))
            if loaded is None:
                return FetchResult(status="error", uri=ref.uri, error="not a resource of this source", fetched_at=now)
            t, row = loaded
            if row is None:
                return FetchResult(status="gone", uri=ref.uri, fetched_at=now)
        assert t is not None
        hint = self._hint(t, row)
        if previous is not None and previous.change_hint == hint:
            return FetchResult(status="not_modified", uri=ref.uri, change_hint=hint, fetched_at=now)
        content = self._render(t, row).encode("utf-8")
        if len(content) > self.max_bytes:
            return FetchResult(status="error", uri=ref.uri, error=f"row exceeds {self.max_bytes} bytes", fetched_at=now)
        return FetchResult(
            status="ok",
            uri=ref.uri,
            content=content,
            content_type="text/html",
            change_hint=hint,
            public_url=self._public_url(t, row),
            fetched_at=now,
        )

    async def confirm_missing(self, uri: str) -> bool:
        try:
            loaded = await asyncio.to_thread(self._load_one, uri)
        except Exception:
            return False  # cannot tell: keep it
        return loaded is not None and loaded[1] is None

    def _public_url(self, t: Any, row: dict[str, Any]) -> str | None:
        if t.url is None:
            return None
        return _PLACEHOLDER.sub(lambda m: quote(_text(row.get(m.group(1))), safe=""), t.url)

    def _render(self, t: Any, row: dict[str, Any]) -> str:
        esc = html.escape
        title = _text(row.get(t.title)) if t.title else f"{t.prefix} {_text(row.get(t.key))}"
        head = [f"<title>{esc(title)}</title>"]
        # A NULL or empty ACL column means "no row-level restriction" (the source's access rules still apply);
        # a non-empty one narrows access to the listed users/groups.
        for kind, col in (("users", t.acl_users), ("groups", t.acl_groups)):
            values = _list(row.get(col)) if col else []
            if values:
                head.append(f'<meta name="webmind:acl:{kind}" content="{esc(",".join(values))}">')
        for label, col in sorted(t.labels.items()):
            head.append(f'<meta name="webmind:label:{label}" content="{esc(_text(row.get(col)))}">')
        body = [f"<h1>{esc(title)}</h1>"]
        if t.fields:
            items = "".join(f"<li>{esc(c)}: {esc(_text(row.get(c)))}</li>" for c in t.fields)
            body.append(f"<ul>{items}</ul>")
        for c in t.content:
            text = _text(row.get(c))
            if text:
                paragraphs = "".join(f"<p>{esc(p)}</p>" for p in re.split(r"\n\s*\n", text) if p.strip())
                body.append(f"<section>{paragraphs}</section>")
        return f"<!doctype html><html><head>{''.join(head)}</head><body>{''.join(body)}</body></html>"

    # -- health ---------------------------------------------------------------------------------
    async def check(self) -> list[HealthCheck]:
        checks: list[HealthCheck] = []
        try:
            await asyncio.to_thread(self._engine)
            await asyncio.to_thread(lambda: self._engine().connect().close())
            checks.append(HealthCheck("connection", True, "connected (read-only session)"))
        except Exception as exc:
            return [HealthCheck("connection", False, self._clean(f"{type(exc).__name__}: {exc}"))]
        for t in self.cfg.tables:
            try:
                await asyncio.to_thread(self._table, t)
                rows = await asyncio.to_thread(self._page, t, None, None)
                checks.append(
                    HealthCheck(f"table {t.name}", True, f"columns present; {'rows' if rows else 'no rows'} readable")
                )
            except Exception as exc:
                checks.append(HealthCheck(f"table {t.name}", False, self._clean(str(exc))))
        return checks

    async def aclose(self) -> None:
        if self._engine_obj is not None:
            self._engine_obj.dispose()
            self._engine_obj = None
