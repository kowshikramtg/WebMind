"""Controlled structured-data access ("semantic layer" Text-to-SQL).

Language models never write SQL here. A model (or the deterministic planner) proposes a
typed query *specification*; this module validates it against the dataset allowlist,
appends mandatory policy filters (tenant, row-level, date window), compiles it to a
parameterized ``SELECT`` with SQLAlchemy Core, and executes it on a read-only connection
with a timeout and row limit. All numbers come from the database, never from the model.
"""

from __future__ import annotations

import asyncio
import math
import statistics
import threading
import time
from collections.abc import Iterable, Sequence
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import (
    Boolean,
    Column,
    Date,
    DateTime,
    Float,
    Integer,
    MetaData,
    String,
    Table,
    and_,
    cast,
    create_engine,
    event,
    false,
    func,
    literal,
    select,
    text,
    true,
)
from sqlalchemy.engine import Engine, make_url
from sqlalchemy.sql import ColumnElement, Select

from webmind.core.config import DatasetConfig, WebMindConfig, parse_iso_date
from webmind.core.errors import AuthorizationError, ConfigurationError, QueryValidationError
from webmind.core.types import ChartSeries, ChartSpec, Principal, TableResult
from webmind.security.governance import GovDecision, GovernanceEngine
from webmind.security.host_authz import HostAuthorizer, HostItem
from webmind.security.policy import Decision, PolicyEngine

# ----------------------------------------------------------------- query specs

FilterOp = Literal["eq", "neq", "in", "gt", "gte", "lt", "lte", "contains"]
MetricFn = Literal["count", "sum", "avg", "min", "max"]
TimeBucket = Literal["day", "week", "month", "quarter", "year"]


class _Spec(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Filter(_Spec):
    column: str = Field(max_length=63)
    op: FilterOp = "eq"
    value: str | int | float | bool | list[str | int | float] | None = None


class Metric(_Spec):
    fn: MetricFn
    column: str | None = Field(default=None, max_length=63)

    @property
    def alias(self) -> str:
        return f"{self.fn}_{self.column or 'records'}"


class RecordQuery(_Spec):
    dataset: str = Field(max_length=64)
    columns: list[str] | None = Field(default=None, max_length=50)
    filters: list[Filter] = Field(default_factory=list, max_length=10)
    date_from: date | None = None
    date_to: date | None = None
    order_by: str | None = None
    descending: bool = False
    limit: int | None = Field(default=None, ge=1, le=100_000)


class AggregateQuery(_Spec):
    dataset: str = Field(max_length=64)
    metrics: list[Metric] = Field(min_length=1, max_length=8)
    group_by: list[str] = Field(default_factory=list, max_length=3)
    time_bucket: TimeBucket | None = None
    filters: list[Filter] = Field(default_factory=list, max_length=10)
    date_from: date | None = None
    date_to: date | None = None
    order_by: str | None = None
    descending: bool = False
    limit: int | None = Field(default=None, ge=1, le=10_000)

    @field_validator("metrics")
    @classmethod
    def _unique(cls, v: list[Metric]) -> list[Metric]:
        aliases = [m.alias for m in v]
        if len(set(aliases)) != len(aliases):
            raise ValueError("duplicate metrics")
        return v


# ------------------------------------------------------------------- engines

_TYPES = {
    "string": String,
    "integer": Integer,
    "number": Float,
    "date": Date,
    "datetime": DateTime,
    "boolean": Boolean,
}


def _read_only_engine(url: str, base_dir: str | Path) -> Engine:
    u = make_url(url)
    backend = u.get_backend_name()
    if backend == "sqlite":
        db = u.database or ""
        if not db or db == ":memory:":
            raise ConfigurationError("dataset sqlite connections must point at a database file")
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
        engine = create_engine(url, pool_pre_ping=True)

        @event.listens_for(engine, "connect")
        def _ro_pg(dbapi_conn, _rec):  # noqa: ANN001
            cur = dbapi_conn.cursor()
            cur.execute("SET SESSION CHARACTERISTICS AS TRANSACTION READ ONLY")
            cur.close()
            # Commit so a later pool reset (ROLLBACK) cannot revert the session setting.
            dbapi_conn.commit()

        return engine
    if backend in ("mysql", "mariadb"):
        engine = create_engine(url, pool_pre_ping=True)

        @event.listens_for(engine, "connect")
        def _ro_my(dbapi_conn, _rec):  # noqa: ANN001
            cur = dbapi_conn.cursor()
            cur.execute("SET SESSION TRANSACTION READ ONLY")
            cur.close()
            dbapi_conn.commit()

        return engine
    raise ConfigurationError(f"unsupported dataset backend '{backend}' (sqlite, postgresql, mysql)")


def _bucket(col: ColumnElement, bucket: TimeBucket, dialect: str) -> ColumnElement:
    if dialect == "sqlite":
        fmt = {"day": "%Y-%m-%d", "week": "%Y-W%W", "month": "%Y-%m", "year": "%Y"}
        if bucket == "quarter":
            return (
                func.strftime("%Y", col)
                + literal("-Q")
                + cast((cast(func.strftime("%m", col), Integer) + 2) / 3, String)
            )
        return func.strftime(fmt[bucket], col)
    if dialect == "postgresql":
        fmt = {"day": "YYYY-MM-DD", "week": 'IYYY-"W"IW', "month": "YYYY-MM", "quarter": 'YYYY-"Q"Q', "year": "YYYY"}
        return func.to_char(col, fmt[bucket])
    fmt = {"day": "%Y-%m-%d", "week": "%x-W%v", "month": "%Y-%m", "year": "%Y"}
    if bucket == "quarter":
        return func.concat(func.year(col), "-Q", func.quarter(col))
    return func.date_format(col, fmt[bucket])


def _jsonable(v: Any) -> Any:
    if isinstance(v, (datetime, date)):
        return v.isoformat()
    if isinstance(v, Decimal):
        return float(v)
    if isinstance(v, float) and (math.isnan(v) or math.isinf(v)):
        return None
    return v


class DatasetRegistry:
    """Owns dataset definitions, read-only engines, query compilation and execution."""

    def __init__(
        self,
        cfg: WebMindConfig,
        policy: PolicyEngine,
        *,
        governance: GovernanceEngine | None = None,
        host: HostAuthorizer | None = None,
    ) -> None:
        self.cfg = cfg
        self.policy = policy
        self.governance = governance  # set when policy_model: 2
        self.host = host
        self._engines: dict[str, Engine] = {}
        self._tables: dict[str, Table] = {}
        self._lock = threading.Lock()

    # -- metadata -----------------------------------------------------------------
    def get(self, dataset_id: str, principal: Principal | None = None) -> DatasetConfig:
        """Under tenant governance, datasets resolve within the principal's tenant only: another tenant's dataset is
        "unknown", exactly like one that does not exist (audit S14), so its existence is never confirmed."""
        try:
            ds = self.cfg.dataset(dataset_id)
        except KeyError as exc:
            raise QueryValidationError(f"unknown dataset '{dataset_id}'") from exc
        if principal is not None and self.cfg.tenant_mode and self.cfg.tenant_of(ds) != principal.tenant_id:
            raise QueryValidationError(f"unknown dataset '{dataset_id}'")
        return ds

    def accessible(self, principal: Principal) -> list[DatasetConfig]:
        if self.governance is not None:
            return [d for d in self.cfg.datasets if self.governance.dataset(principal, d, "analytics")]
        return [
            d for d in self.cfg.datasets if self.policy.can_access(principal, d.access, tenant_id=self.cfg.tenant_of(d))
        ]

    def dataset_decision(self, principal: Principal, ds: DatasetConfig, capability: str) -> Decision | GovDecision:
        """The dataset-level decision ``authorize`` enforces (also used by ``webmind policy explain``)."""
        if self.governance is not None:
            return self.governance.dataset(principal, ds, capability)
        return self.policy.can_access(principal, ds.access, tenant_id=self.cfg.tenant_of(ds))

    def column_decision(self, principal: Principal, ds: DatasetConfig, name: str) -> Decision | GovDecision:
        """The field-level decision every query part (select, filter, group, aggregate, order, dates) uses."""
        if self.governance is not None:
            return self.governance.column(principal, ds, name, None)
        col = ds.column(name)
        if col is None:
            return Decision(False, f"unknown field '{name}'")
        if col.access is None:
            return Decision(True, "unprotected field")
        return self.policy.can_access(principal, col.access, tenant_id=self.cfg.tenant_of(ds))

    def _exempt(self, principal: Principal, roles: list[str]) -> bool:
        # Exemptions remove a restriction, so they match assigned roles only in both policy models: inheriting
        # an exempt role (e.g. reviewer -> employee) must not silently widen row access.
        return self.policy.exempt(principal, roles)

    # -- field-level policy ---------------------------------------------------------
    def column_allowed(self, principal: Principal, ds: DatasetConfig, name: str) -> bool:
        """May ``principal`` reference column ``name`` in any part of a query?"""
        if ds.column(name) is None:
            return False
        return bool(self.column_decision(principal, ds, name))

    def require_column(self, principal: Principal, ds: DatasetConfig, name: str) -> None:
        if ds.column(name) is not None and not self.column_allowed(principal, ds, name):
            raise AuthorizationError(
                f"field '{name}' of dataset '{ds.id}' is not available to this user", action="field", resource=ds.id
            )

    def view_for(self, principal: Principal, ds: DatasetConfig) -> DatasetConfig:
        """Copy of ``ds`` without the columns ``principal`` cannot use (e.g. for LLM planning prompts)."""
        return ds.model_copy(update={"columns": [c for c in ds.columns if self.column_allowed(principal, ds, c.name)]})

    @staticmethod
    def _sql_text(stmt: Select, engine: Engine) -> str:
        try:
            return str(stmt.compile(dialect=engine.dialect, compile_kwargs={"literal_binds": True}))
        except Exception:  # literal rendering is best-effort; never fail a query over audit text
            return str(stmt)

    def _engine(self, ds: DatasetConfig) -> Engine:
        with self._lock:
            if ds.connection not in self._engines:
                self._engines[ds.connection] = _read_only_engine(ds.connection, self.cfg.base_dir)
            return self._engines[ds.connection]

    def _table(self, ds: DatasetConfig) -> Table:
        with self._lock:
            if ds.id not in self._tables:
                schema, _, name = ds.table.rpartition(".")
                self._tables[ds.id] = Table(
                    name,
                    MetaData(),
                    *[Column(c.name, _TYPES[c.type]()) for c in ds.columns],
                    schema=schema or None,
                )
            return self._tables[ds.id]

    # -- authorization & scoping --------------------------------------------------
    def authorize(self, principal: Principal, ds: DatasetConfig, capability: str, *, host: bool = True) -> None:
        self.policy.require_capability(principal, capability)
        decision = self.dataset_decision(principal, ds, capability)
        if not decision:
            raise AuthorizationError(
                f"access to dataset '{ds.id}' denied ({decision.reason})", action=capability, resource=ds.id
            )
        if host and self.governance is not None and self.host is not None and self.host.applies_to_dataset(ds.id):
            result = self.host.check(principal, [HostItem("dataset", ds.id)], capability)
            if not (result.decisions and result.decisions[0]):
                why = (
                    "the host application denied it"
                    if result.outcome == "ok"
                    else (f"host authorization failed ({result.outcome}); denied (fail closed)")
                )
                raise AuthorizationError(
                    f"access to dataset '{ds.id}' denied ({why})", action=capability, resource=ds.id
                )

    def _scope(
        self,
        ds: DatasetConfig,
        table: Table,
        principal: Principal,
        date_from: date | None,
        date_to: date | None,
        used: Iterable[str] = (),
        raw: bool = True,
    ) -> tuple[list[ColumnElement], list[str]]:
        """Mandatory policy filters + the effective date range. Never optional.

        ``used`` are the columns the query reads; ``raw`` marks queries that return individual rows.
        A policy declared ``applies_to: protected_fields`` is skipped only for aggregate queries
        that read no column carrying its own access rule."""
        protected = raw or any((c := ds.column(n)) is not None and c.access is not None for n in used)
        conds: list[ColumnElement] = []
        notes: list[str] = []
        if ds.tenant_column:
            conds.append(table.c[ds.tenant_column] == principal.tenant_id)
            notes.append(f"tenant = {principal.tenant_id}")
        for rf in ds.row_filters:
            if self._exempt(principal, rf.unless_roles) or (rf.applies_to == "protected_fields" and not protected):
                continue
            val = principal.attributes.get(rf.equals_attribute)
            if val is None or val == [] or val == "":
                conds.append(false())
                notes.append(f"{rf.column}: no '{rf.equals_attribute}' attribute → no rows")
            elif isinstance(val, list):
                conds.append(table.c[rf.column].in_([str(v) for v in val]))
                notes.append(f"{rf.column} in your {rf.equals_attribute}s")
            else:
                conds.append(table.c[rf.column] == str(val))
                notes.append(f"{rf.column} = {val} (your {rf.equals_attribute})")

        if (date_from or date_to) and ds.date_column:
            self.require_column(principal, ds, ds.date_column)
        eff_from, eff_to = date_from, date_to
        dw = ds.date_window
        if (
            dw
            and not self._exempt(principal, dw.unless_roles)
            and not (dw.applies_to == "protected_fields" and not protected)
        ):
            for attr, is_from in ((dw.from_attribute, True), (dw.to_attribute, False)):
                if not attr:
                    continue
                bound = parse_iso_date(principal.attributes.get(attr))
                if bound is None:
                    conds.append(false())
                    notes.append(f"date window: missing '{attr}' attribute → no rows")
                    continue
                if is_from:
                    eff_from = max(eff_from, bound) if eff_from else bound
                else:
                    eff_to = min(eff_to, bound) if eff_to else bound
            if eff_from != date_from or eff_to != date_to:
                if eff_from and eff_to and eff_from > eff_to:
                    notes.append("the requested dates fall outside your permitted window, so no rows can match")
                else:
                    notes.append(f"date range limited to your permitted window ({eff_from} → {eff_to})")
        if (eff_from or eff_to) and not ds.date_column:
            raise QueryValidationError(f"dataset '{ds.id}' has no date column; date ranges are not supported")
        if ds.date_column:
            col = table.c[ds.date_column]
            if eff_from:
                conds.append(col >= eff_from)
            if eff_to:
                if next(c for c in ds.columns if c.name == ds.date_column).type == "datetime":
                    conds.append(func.date(col) <= eff_to)
                else:
                    conds.append(col <= eff_to)
        if eff_from or eff_to:
            notes.append(f"{ds.date_column} between {eff_from or '…'} and {eff_to or '…'}")
        if self.governance is not None:  # statements' row scopes (rules and row_filters above still apply)
            more, more_notes = self.governance.row_scope(principal, ds, table, None)
            conds.extend(more)
            notes.extend(more_notes)
        return conds, notes

    def _user_filters(
        self, principal: Principal, ds: DatasetConfig, table: Table, filters: Sequence[Filter]
    ) -> tuple[list, list[str]]:
        conds: list[ColumnElement] = []
        notes: list[str] = []
        for f in filters:
            col_cfg = ds.column(f.column)
            if col_cfg is None or not col_cfg.filterable:
                raise QueryValidationError(f"column '{f.column}' is not filterable in dataset '{ds.id}'")
            self.require_column(principal, ds, f.column)  # a filter on a hidden field is an inference oracle
            col = table.c[f.column]

            def coerce(v: Any, ctype: str = col_cfg.type, column: str = f.column) -> Any:
                if v is None:
                    raise QueryValidationError(f"filter on '{column}' needs a value")
                try:
                    if ctype in ("date", "datetime"):
                        d = parse_iso_date(v)
                        if d is None:
                            raise ValueError
                        return d
                    if ctype == "integer":
                        return int(v)
                    if ctype == "number":
                        return float(v)
                    if ctype == "boolean":
                        return v if isinstance(v, bool) else str(v).lower() in ("1", "true", "yes")
                    return str(v)
                except (TypeError, ValueError) as exc:
                    raise QueryValidationError(f"invalid value for '{column}': {v!r}") from exc

            if f.op == "in":
                vals = f.value if isinstance(f.value, list) else [f.value]
                if not 1 <= len(vals) <= 50:
                    raise QueryValidationError("'in' filters accept 1–50 values")
                conds.append(col.in_([coerce(v) for v in vals]))
            elif f.op == "contains":
                if col_cfg.type != "string":
                    raise QueryValidationError("'contains' only applies to text columns")
                conds.append(col.contains(str(f.value), autoescape=True))
            else:
                if isinstance(f.value, list):
                    raise QueryValidationError(f"operator '{f.op}' takes a single value")
                v = coerce(f.value)
                ops = {"eq": col == v, "neq": col != v, "gt": col > v, "gte": col >= v, "lt": col < v, "lte": col <= v}
                conds.append(ops[f.op])
            notes.append(f"{f.column} {f.op} {f.value}")
        return conds, notes

    # -- compilation --------------------------------------------------------------
    def compile_records(self, principal: Principal, q: RecordQuery) -> tuple[Select, DatasetConfig, int, list[str]]:
        ds = self.get(q.dataset, principal)
        table = self._table(ds)
        cols = q.columns or [c.name for c in ds.columns]
        for c in cols:
            if ds.column(c) is None:
                raise QueryValidationError(f"unknown column '{c}' in dataset '{ds.id}'")
        if q.columns is None:
            # Default projection: only what the caller may see (hidden fields are omitted, not errors).
            cols = [c for c in cols if self.column_allowed(principal, ds, c)]
            if ds.tenant_column:
                cols = [c for c in cols if c != ds.tenant_column]
        else:
            for c in cols:  # explicitly requested hidden fields are denied (and audited)
                self.require_column(principal, ds, c)
        if not cols:
            raise AuthorizationError(f"no fields of dataset '{ds.id}' are available to this user", resource=ds.id)
        scope, notes = self._scope(ds, table, principal, q.date_from, q.date_to, used=cols, raw=True)
        user, unotes = self._user_filters(principal, ds, table, q.filters)
        limit = min(q.limit or ds.max_rows, ds.max_rows)
        stmt = select(*[table.c[c] for c in cols]).where(and_(true(), *scope, *user))
        order = q.order_by or ds.date_column
        if order:
            if ds.column(order) is None:
                raise QueryValidationError(f"cannot order by unknown column '{order}'")
            if q.order_by:
                self.require_column(principal, ds, order)
            elif not self.column_allowed(principal, ds, order):
                order = None
            if order:
                stmt = stmt.order_by(table.c[order].desc() if q.descending else table.c[order].asc())
        return stmt.limit(limit + 1), ds, limit, notes + unotes

    def compile_aggregate(
        self, principal: Principal, q: AggregateQuery
    ) -> tuple[Select, DatasetConfig, int, list[str], list[str]]:
        ds = self.get(q.dataset, principal)
        table = self._table(ds)
        dialect = self._engine(ds).dialect.name
        dims: list[ColumnElement] = []
        dim_names: list[str] = []
        if q.time_bucket:
            if not ds.date_column:
                raise QueryValidationError(f"dataset '{ds.id}' has no date column for time buckets")
            self.require_column(principal, ds, ds.date_column)
            dims.append(_bucket(table.c[ds.date_column], q.time_bucket, dialect).label("period"))
            dim_names.append("period")
        for g in q.group_by:
            cc = ds.column(g)
            if cc is None or not cc.groupable:
                raise QueryValidationError(f"column '{g}' cannot be used for grouping in '{ds.id}'")
            self.require_column(principal, ds, g)
            dims.append(table.c[g].label(g))
            dim_names.append(g)
        measures: list[ColumnElement] = []
        for m in q.metrics:
            if m.column is None:
                if m.fn != "count":
                    raise QueryValidationError(f"metric '{m.fn}' needs a column")
                measures.append(func.count().label(m.alias))
                continue
            cc = ds.column(m.column)
            if cc is None:
                raise QueryValidationError(f"unknown column '{m.column}' in dataset '{ds.id}'")
            self.require_column(principal, ds, m.column)
            if m.fn != "count" and not cc.aggregatable:
                raise QueryValidationError(f"column '{m.column}' cannot be aggregated with {m.fn}")
            fn = {"count": func.count, "sum": func.sum, "avg": func.avg, "min": func.min, "max": func.max}[m.fn]
            measures.append(fn(table.c[m.column]).label(m.alias))
        used = {*q.group_by, *(m.column for m in q.metrics if m.column), *(f.column for f in q.filters)}
        scope, notes = self._scope(ds, table, principal, q.date_from, q.date_to, used=used, raw=False)
        user, unotes = self._user_filters(principal, ds, table, q.filters)
        limit = min(q.limit or ds.max_rows, ds.max_rows)
        stmt = select(*dims, *measures).where(and_(true(), *scope, *user))
        if dims:
            stmt = stmt.group_by(*[text(n) if n == "period" else table.c[n] for n in dim_names])
        aliases = dim_names + [m.alias for m in q.metrics]
        if q.order_by:
            if q.order_by not in aliases:
                raise QueryValidationError(f"cannot order by '{q.order_by}'")
            col = text(q.order_by)
            stmt = stmt.order_by(col.desc() if q.descending else col)
        elif dims:
            stmt = stmt.order_by(*[text(n) for n in dim_names])
        return stmt.limit(limit + 1), ds, limit, notes + unotes, dim_names

    # -- execution ------------------------------------------------------------------
    def _execute(self, ds: DatasetConfig, stmt: Select) -> list[dict[str, Any]]:
        engine = self._engine(ds)
        deadline = time.monotonic() + ds.timeout_seconds
        with engine.connect() as conn:
            dialect = engine.dialect.name
            raw = conn.connection.dbapi_connection
            if dialect == "sqlite":
                raw.set_progress_handler(lambda: 1 if time.monotonic() > deadline else 0, 10_000)  # type: ignore[union-attr]
            elif dialect == "postgresql":
                conn.execute(text(f"SET LOCAL statement_timeout = {int(ds.timeout_seconds * 1000)}"))
            elif dialect in ("mysql", "mariadb"):
                conn.execute(text(f"SET SESSION MAX_EXECUTION_TIME = {int(ds.timeout_seconds * 1000)}"))
            try:
                rows = conn.execute(stmt).mappings().all()
            finally:
                if dialect == "sqlite":
                    raw.set_progress_handler(None, 0)  # type: ignore[union-attr]
                conn.rollback()
        return [{k: _jsonable(v) for k, v in r.items()} for r in rows]

    async def query_records(
        self, principal: Principal, q: RecordQuery, *, capability: str = "records:read"
    ) -> TableResult:
        ds = self.get(q.dataset, principal)
        self.authorize(principal, ds, capability)
        stmt, ds, limit, notes = self.compile_records(principal, q)
        rows = await asyncio.to_thread(self._execute, ds, stmt)
        truncated = len(rows) > limit
        rows = rows[:limit]
        return TableResult(
            columns=list(rows[0].keys()) if rows else [c.name for c in stmt.selected_columns],
            rows=rows,
            total_rows=len(rows),
            truncated=truncated,
            dataset=ds.id,
            applied_filters=notes,
            executed_sql=self._sql_text(stmt, self._engine(ds)),
        )

    async def aggregate(self, principal: Principal, q: AggregateQuery) -> tuple[TableResult, list[str]]:
        ds = self.get(q.dataset, principal)
        self.authorize(principal, ds, "analytics")
        stmt, ds, limit, notes, dims = self.compile_aggregate(principal, q)
        rows = await asyncio.to_thread(self._execute, ds, stmt)
        truncated = len(rows) > limit
        rows = rows[:limit]
        cols = dims + [m.alias for m in q.metrics]
        return TableResult(
            columns=cols,
            rows=rows,
            total_rows=len(rows),
            truncated=truncated,
            dataset=ds.id,
            applied_filters=notes,
            executed_sql=self._sql_text(stmt, self._engine(ds)),
        ), dims

    def dispose(self) -> None:
        for e in self._engines.values():
            e.dispose()


# --------------------------------------------------------------- statistics


def describe(values: Sequence[float]) -> dict[str, float | int | None]:
    vals = [float(v) for v in values if v is not None]
    if not vals:
        return {"count": 0}
    return {
        "count": len(vals),
        "sum": round(sum(vals), 6),
        "mean": round(statistics.fmean(vals), 6),
        "median": round(statistics.median(vals), 6),
        "stdev": round(statistics.stdev(vals), 6) if len(vals) > 1 else 0.0,
        "min": min(vals),
        "max": max(vals),
    }


def pearson(xs: Sequence[float], ys: Sequence[float]) -> float | None:
    if len(xs) != len(ys) or len(xs) < 3:
        return None
    try:
        return round(statistics.correlation([float(x) for x in xs], [float(y) for y in ys]), 4)
    except statistics.StatisticsError:
        return None


def compare_periods(a: TableResult, b: TableResult, dims: list[str], metric: str) -> list[dict[str, Any]]:
    """Join two aggregate results on their dimensions and compute deltas deterministically."""

    def key(row: dict[str, Any]) -> tuple:
        return tuple(row.get(d) for d in dims)

    left = {key(r): r.get(metric) for r in a.rows}
    right = {key(r): r.get(metric) for r in b.rows}
    out = []
    for k in sorted(set(left) | set(right), key=lambda t: tuple(str(x) for x in t)):
        va, vb = left.get(k), right.get(k)
        row = {d: v for d, v in zip(dims, k, strict=True)}
        row.update({"period_a": va, "period_b": vb})
        if va is not None and vb is not None:
            row["change"] = round(float(vb) - float(va), 6)
            row["change_pct"] = round((float(vb) - float(va)) / float(va) * 100, 2) if float(va) != 0 else None
        out.append(row)
    return out


# --------------------------------------------------------------------- charts


def _label(name: str) -> str:
    return name.replace("_", " ").strip().capitalize()


def chart_from_aggregate(
    table: TableResult, dims: list[str], metrics: list[str], chart_type: str, title: str
) -> ChartSpec:
    rows = table.rows
    if chart_type == "pie" and dims:
        return ChartSpec(
            type="pie",
            title=title,
            x_key=dims[-1],
            series=[ChartSeries(key=metrics[0], label=_label(metrics[0]))],
            data=[{dims[-1]: str(r.get(dims[-1])), metrics[0]: r.get(metrics[0])} for r in rows],
            source={"dataset": table.dataset, "filters": table.applied_filters},
        )
    if len(dims) >= 2:
        # Pivot: first dim on the x axis, one series per value of the second dim.
        x, s = dims[0], dims[1]
        metric = metrics[0]
        series_keys: list[str] = []
        pivot: dict[Any, dict[str, Any]] = {}
        for r in rows:
            sk = str(r.get(s))
            if sk not in series_keys:
                series_keys.append(sk)
            pivot.setdefault(r.get(x), {x: r.get(x)})[sk] = r.get(metric)
        data = [pivot[k] for k in sorted(pivot, key=lambda v: str(v))]
        return ChartSpec(
            type=chart_type if chart_type != "pie" else "bar",
            title=title,
            x_key=x,
            x_label=_label(x),
            y_label=_label(metric),
            series=[ChartSeries(key=k, label=k) for k in series_keys],
            data=data,
            source={"dataset": table.dataset, "filters": table.applied_filters},
        )
    x = dims[0] if dims else "label"
    data = rows if dims else [{"label": "total", **r} for r in rows]
    return ChartSpec(
        type=chart_type if chart_type != "pie" else "bar",
        title=title,
        x_key=x,
        x_label=_label(x),
        y_label=_label(metrics[0]) if len(metrics) == 1 else None,
        series=[ChartSeries(key=m, label=_label(m)) for m in metrics],
        data=data,
        source={"dataset": table.dataset, "filters": table.applied_filters},
    )


def histogram(values: Sequence[float], column: str, title: str, bins: int | None = None) -> ChartSpec:
    vals = sorted(float(v) for v in values if v is not None)
    if not vals:
        return ChartSpec(type="histogram", title=title, x_key="bin", series=[], data=[])
    bins = bins or max(1, min(30, math.ceil(math.log2(len(vals)) + 1)))  # Sturges' rule
    lo, hi = vals[0], vals[-1]
    width = (hi - lo) / bins or 1.0
    counts = [0] * bins
    for v in vals:
        counts[min(int((v - lo) / width), bins - 1)] += 1
    data = [{"bin": f"{lo + i * width:.4g}–{lo + (i + 1) * width:.4g}", "count": c} for i, c in enumerate(counts)]
    return ChartSpec(
        type="histogram",
        title=title,
        x_key="bin",
        x_label=_label(column),
        y_label="Count",
        series=[ChartSeries(key="count", label="Count")],
        data=data,
    )
