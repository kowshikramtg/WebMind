"""Operations view: one place that answers "is WebMind healthy, and if not, what do I do?".

Composes what already exists and adds no new state: the schema status, ``WebMindRuntime.sync_status`` (source health
and the last job per source), the resource and chunk tables, ``QueryMetric`` (latency per answered question) and the
audit log. Used by ``webmind status``, ``GET /v1/admin/status`` and ``GET /v1/admin/metrics`` so the three can never
disagree. Nothing here returns credentials, document text or user questions.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any

from sqlalchemy import func, select, text

from webmind.storage.models import AuditEvent, Chunk, QueryMetric, Resource, SyncJob, utcnow
from webmind.version import __version__

if TYPE_CHECKING:
    from webmind.runtime import WebMindRuntime

_SEVERITY = {"error": 2, "warning": 1, "info": 0}


def _percentile(values: list[float], q: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    return round(ordered[min(len(ordered) - 1, int(q * len(ordered)))], 1)


def overview(rt: WebMindRuntime, *, window_hours: int = 24) -> dict[str, Any]:
    """The operational state right now. ``status`` is ``ok``, ``degraded`` or ``failing``; ``attention`` lists what to
    do, most severe first. Reads only (it never migrates, syncs or writes)."""
    from webmind.storage.migrate import schema_status

    cfg = rt.cfg
    attention: list[dict[str, str]] = []

    def flag(severity: str, message: str, fix: str = "") -> None:
        attention.append({"severity": severity, "message": message, "fix": fix})

    out: dict[str, Any] = {
        "version": __version__,
        "environment": cfg.app.environment,
        "time": utcnow().isoformat(),
        "window_hours": window_hours,
    }
    # -- database and schema ---------------------------------------------------------------------------------
    db: dict[str, Any] = {"dialect": rt.db.dialect, "reachable": False}
    try:
        with rt.db.engine.connect() as conn:
            conn.execute(text("SELECT 1"))
        db["reachable"] = True
        schema = schema_status(rt.db)
        db["schema"] = {"state": schema.state, "current": schema.current, "head": schema.head}
        if schema.state == "outdated":
            flag(
                "error",
                f"database schema is behind ({schema.summary()})",
                "back up the database, then `webmind migrate`",
            )
        elif schema.state == "newer":
            flag("error", "the database is from a newer WebMind", "upgrade WebMind before using this database")
    except Exception as exc:  # unreachable database: everything below is unknowable
        db["error"] = type(exc).__name__
        flag(
            "error", f"the metadata database is unreachable ({type(exc).__name__})", "check database.url and the server"
        )
    out["database"] = db
    state = db.get("schema", {}).get("state")
    if state in ("empty", "unversioned"):
        flag(
            "warning",
            "the database has no WebMind tables yet"
            if state == "empty"
            else "the database is not under migration control yet",
            "run `webmind index` (creates the schema and indexes your sources)"
            if state == "empty"
            else "run `webmind migrate`",
        )
    if not db["reachable"] or state != "current":
        out["status"] = (
            "failing" if any(a["severity"] == "error" for a in attention) or not db["reachable"] else "degraded"
        )
        out["attention"] = sorted(attention, key=lambda a: -_SEVERITY[a["severity"]])
        return out

    # -- index -----------------------------------------------------------------------------------------------
    with rt.db.session() as s:
        by_status = dict(s.execute(select(Resource.status, func.count()).group_by(Resource.status)).all())
        chunks = int(s.execute(select(func.count()).select_from(Chunk)).scalar() or 0)
    out["index"] = {
        "resources": by_status,
        "chunks": chunks,
        "keyword_index": bool(rt.db.check_fts()),
        "embedding_model": rt.embedder.model_id,
        "needs_reindex": bool(rt.needs_reindex),
    }
    if not out["index"]["keyword_index"]:
        flag(
            "error",
            "the keyword index is unavailable",
            "run `webmind doctor`; on PostgreSQL check the text-search setup",
        )
    if rt.needs_reindex:
        flag("error", "the embedding model changed since indexing", "run `webmind index --reembed`")
    if cfg.sources and not by_status.get("active"):
        flag("warning", "nothing is indexed yet", "run `webmind index`")
    out["models"] = {
        "llm": {"provider": cfg.llm.provider, "model": cfg.llm.model} if cfg.llm.provider != "none" else None,
        "embeddings": {"provider": cfg.embeddings.provider, "model": rt.embedder.model_id},
    }

    # -- sources ---------------------------------------------------------------------------------------------
    sources: list[dict[str, Any]] = []
    for tenant in sorted({cfg.tenant_of(s) for s in cfg.sources}):
        for item in rt.sync_status(tenant)["sources"]:
            job = item.get("last_job") or {}
            sources.append(
                {
                    "id": item["id"],
                    "type": item["type"],
                    "tenant": tenant,
                    "health": item["health"],
                    "running": item["running"] is not None,
                    "resources": item["resources"],
                    "last_success_at": item["last_success_at"],
                    "last_job": {k: job.get(k) for k in ("status", "mode", "finished_at")} if job else None,
                    "error": (job.get("error") or "")[:300] or None,
                }
            )
            sid = item["id"]
            if item["health"] == "failing":
                flag(
                    "error",
                    f"source '{sid}' is failing" + (f": {(job.get('error') or '')[:120]}" if job.get("error") else ""),
                    f"`webmind connectors diagnose --id {sid}`",
                )
            elif item["health"] == "degraded":
                flag(
                    "warning",
                    f"source '{sid}' is degraded (some documents have errors)",
                    f"`webmind connectors status --id {sid}`",
                )
            elif item["health"] == "never_synced":
                flag("warning", f"source '{sid}' has never been synchronized", f"`webmind connectors sync --id {sid}`")
    out["sources"] = sources

    # -- activity in the window: latency and access decisions --------------------------------------------------
    since = utcnow() - timedelta(hours=window_hours)
    with rt.db.session() as s:
        rows = s.execute(
            select(QueryMetric.total_ms, QueryMetric.intent).where(QueryMetric.ts >= since).limit(50000)
        ).all()
        decisions = dict(
            s.execute(
                select(AuditEvent.decision, func.count()).where(AuditEvent.ts >= since).group_by(AuditEvent.decision)
            ).all()
        )
        jobs = dict(
            s.execute(
                select(SyncJob.status, func.count()).where(SyncJob.started_at >= since).group_by(SyncJob.status)
            ).all()
        )
    totals = [float(r[0]) for r in rows]
    intents: dict[str, int] = {}
    for _ms, intent in rows:
        intents[intent] = intents.get(intent, 0) + 1
    out["activity"] = {
        "questions": len(totals),
        "latency_ms": {
            "p50": _percentile(totals, 0.5),
            "p95": _percentile(totals, 0.95),
            "max": round(max(totals), 1) if totals else None,
        },
        "by_intent": intents,
        "audit": decisions,
        "sync_jobs": jobs,
    }
    denied = int(decisions.get("deny", 0))
    if denied and denied >= max(20, 0.5 * sum(decisions.values())):
        flag(
            "warning",
            f"{denied} access denials in the last {window_hours} h",
            "`webmind audit --decision deny` shows who and why",
        )

    # -- configuration facts an operator should know -----------------------------------------------------------
    if cfg.server.admin_api_key is None:
        flag("info", "server.admin_api_key is not set: the admin API (including this status) is disabled over HTTP")
    out["attention"] = sorted(attention, key=lambda a: -_SEVERITY[a["severity"]])
    worst = max((_SEVERITY[a["severity"]] for a in attention), default=0)
    out["status"] = {2: "failing", 1: "degraded"}.get(worst, "ok")
    return out


def audit_events(
    rt: WebMindRuntime,
    *,
    limit: int = 100,
    decision: str | None = None,
    action: str | None = None,
    since_hours: float | None = None,
) -> list[dict[str, Any]]:
    """Recent audit events, newest first."""
    limit = max(1, min(limit, 1000))
    with rt.db.session() as s:
        q = select(AuditEvent).order_by(AuditEvent.ts.desc()).limit(limit)
        if decision:
            q = q.where(AuditEvent.decision == decision)
        if action:
            q = q.where(AuditEvent.action == action)
        if since_hours:
            q = q.where(AuditEvent.ts >= utcnow() - timedelta(hours=since_hours))
        return [
            {
                "ts": e.ts.isoformat(),
                "tenant": e.tenant_id,
                "user": e.user_key,
                "action": e.action,
                "target": e.target,
                "decision": e.decision,
                "reason": e.reason,
            }
            for e in s.execute(q).scalars()
        ]


def _label(value: Any) -> str:
    return str(value).replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ")


def prometheus(rt: WebMindRuntime) -> str:
    """The same numbers as ``overview`` in the Prometheus text exposition format (version 0.0.4)."""
    o = overview(rt, window_hours=1)
    lines: list[str] = []

    def metric(name: str, help_: str, kind: str, samples: list[tuple[dict[str, Any], float]]) -> None:
        lines.append(f"# HELP {name} {help_}")
        lines.append(f"# TYPE {name} {kind}")
        for labels, value in samples:
            tag = "{" + ",".join(f'{k}="{_label(v)}"' for k, v in labels.items()) + "}" if labels else ""
            lines.append(f"{name}{tag} {value}")

    metric(
        "webmind_info",
        "WebMind build information.",
        "gauge",
        [({"version": o["version"], "environment": o["environment"]}, 1)],
    )
    metric(
        "webmind_up",
        "1 when the metadata database is reachable and its schema is usable.",
        "gauge",
        [({}, 1 if "index" in o else 0)],
    )
    metric(
        "webmind_status",
        "Overall status: 0 ok, 1 degraded, 2 failing.",
        "gauge",
        [({}, {"ok": 0, "degraded": 1, "failing": 2}[o["status"]])],
    )
    if "index" in o:
        idx = o["index"]
        metric(
            "webmind_resources",
            "Indexed resources by status.",
            "gauge",
            [({"status": k}, v) for k, v in sorted(idx["resources"].items())] or [({"status": "active"}, 0)],
        )
        metric("webmind_chunks", "Indexed text chunks.", "gauge", [({}, idx["chunks"])])
        metric(
            "webmind_needs_reindex",
            "1 when the embedding model changed since indexing.",
            "gauge",
            [({}, int(idx["needs_reindex"]))],
        )
        health = {"ok": 0, "never_synced": 1, "degraded": 2, "failing": 3}
        metric(
            "webmind_source_health",
            "Source health: 0 ok, 1 never synced, 2 degraded, 3 failing.",
            "gauge",
            [
                ({"source": s["id"], "tenant": s["tenant"], "type": s["type"]}, health.get(s["health"], 3))
                for s in o["sources"]
            ],
        )
        metric(
            "webmind_source_running",
            "1 while a synchronization holds the source's lease.",
            "gauge",
            [({"source": s["id"], "tenant": s["tenant"]}, int(s["running"])) for s in o["sources"]],
        )
        stamps = []
        for s in o["sources"]:
            if s["last_success_at"]:
                ts = datetime.fromisoformat(s["last_success_at"])
                stamps.append(
                    (
                        {"source": s["id"], "tenant": s["tenant"]},
                        round((ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)).timestamp(), 3),
                    )
                )
        metric(
            "webmind_source_last_success_timestamp_seconds", "Unix time of the last successful sync.", "gauge", stamps
        )
        act = o["activity"]
        metric("webmind_questions_last_hour", "Questions answered in the last hour.", "gauge", [({}, act["questions"])])
        lat = act["latency_ms"]
        metric(
            "webmind_question_latency_ms",
            "Answer latency over the last hour.",
            "gauge",
            [({"quantile": q}, lat[k]) for q, k in (("0.5", "p50"), ("0.95", "p95")) if lat[k] is not None],
        )
        metric(
            "webmind_audit_events_last_hour",
            "Audit decisions in the last hour.",
            "gauge",
            [({"decision": k}, v) for k, v in sorted(act["audit"].items())],
        )
        metric(
            "webmind_sync_jobs_last_hour",
            "Synchronization jobs started in the last hour, by outcome.",
            "gauge",
            [({"status": k}, v) for k, v in sorted(act["sync_jobs"].items())],
        )
    return "\n".join(lines) + "\n"
