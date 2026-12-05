"""WebMind runtime: builds and owns every component from a validated configuration.

The same runtime backs the HTTP API, the CLI and the in-process Python SDK, so Docker
and native deployments execute identical code paths.
"""

from __future__ import annotations

import logging
from typing import Any

from sqlalchemy import func, select

from webmind.core.config import WebMindConfig
from webmind.core.errors import ConfigurationError, NotFoundError
from webmind.core.types import Freshness, Principal, RetrievedChunk
from webmind.ingestion.sync import SyncEngine, SyncReport
from webmind.intelligence.analytics import DatasetRegistry
from webmind.intelligence.exports import ExportService
from webmind.intelligence.orchestrator import Orchestrator, create_orchestrator
from webmind.intelligence.retrieval import Retriever, deep_link
from webmind.intelligence.tools import ToolRegistry, default_registry
from webmind.providers.base import EmbeddingProvider, LLMProvider, Reranker
from webmind.providers.embeddings import create_embedder, create_reranker
from webmind.providers.llm import create_llm
from webmind.security.audit import AuditLogger
from webmind.security.governance import GovernanceEngine
from webmind.security.host_authz import HostAuthorizer
from webmind.security.identity import IdentityVerifier
from webmind.security.policy import PolicyEngine
from webmind.storage.database import Database
from webmind.storage.leases import sync_lease_name
from webmind.storage.models import Chunk, Resource, SyncJob, Tenant
from webmind.storage.object_store import ContentStore, LocalObjectStore
from webmind.storage.search import DatabaseVectorStore, PgVectorStore, VectorStore, keyword_index_for

log = logging.getLogger("webmind")


def _health(last_status: str | None, resources_with_errors: int) -> str:
    """Operational health of a source from its last job: ``never_synced``, ``ok``, ``degraded`` (partial, or
    resources whose last fetch failed: their previous content stays indexed) or ``failing`` (failed/abandoned)."""
    if last_status is None:
        return "never_synced"
    if last_status in ("failed", "abandoned", "cancelled"):
        return "failing"
    if last_status == "partial" or resources_with_errors:
        return "degraded"
    return "ok"  # succeeded, or running


class WebMindRuntime:
    def __init__(
        self,
        cfg: WebMindConfig,
        *,
        llm: LLMProvider | None | bool = True,
        embedder: EmbeddingProvider | None = None,
        reranker: Reranker | None | bool = True,
    ) -> None:
        """Build components. ``llm``/``embedder``/``reranker`` may be injected (tests, embedding
        apps); by default they are created from configuration."""
        self.cfg = cfg
        self.db = Database(cfg.database.url, base_dir=cfg.base_dir, echo=cfg.database.echo)
        self.store = LocalObjectStore(cfg.resolve_path(cfg.object_store.path))
        self.cas = ContentStore(self.store)
        self.policy = PolicyEngine(cfg.security)
        self.identity = IdentityVerifier(
            cfg.security.authentication,
            self.policy,
            default_tenant=cfg.app.default_tenant,
            base_dir=cfg.base_dir,
            tenants=frozenset(cfg.known_tenants()) if cfg.policy_model == 2 and cfg.tenant_mode else None,
            providers=cfg.identity_providers(),
            shared_key_tenants_denied=[
                t
                for t, b in cfg.security.tenants.items()
                if b.identity is not None and b.identity.providers and not b.identity.allow_shared_secret
            ],
        )
        self.audit = AuditLogger(self.db)
        self.embedder: EmbeddingProvider = embedder or create_embedder(cfg.embeddings)
        self.llm: LLMProvider | None = create_llm(cfg.llm) if llm is True else (llm or None)
        self.reranker: Reranker | None = (
            create_reranker(cfg.retrieval.reranking) if reranker is True else (reranker or None)
        )
        self.vectors: VectorStore = (
            PgVectorStore(self.db) if cfg.vector_store.provider == "pgvector" else DatabaseVectorStore(self.db)
        )
        self.keyword = keyword_index_for(self.db)
        # Policy model 2: the governance engine and (optionally) the host authorization callback.
        self.governance: GovernanceEngine | None = GovernanceEngine(cfg, self.policy) if cfg.policy_model == 2 else None
        self.host_authz: HostAuthorizer | None = (
            HostAuthorizer(cfg.security.host_authorization, audit=self.audit)
            if self.governance is not None and cfg.security.host_authorization is not None
            else None
        )
        self.retriever = Retriever(
            cfg,
            self.db,
            self.policy,
            self.embedder,
            self.vectors,
            self.keyword,
            self.reranker,
            governance=self.governance,
            host=self.host_authz,
        )
        self.sync_engine = SyncEngine(cfg, self.db, self.cas, self.embedder, self.vectors)
        self.datasets = DatasetRegistry(cfg, self.policy, governance=self.governance, host=self.host_authz)
        self.exports = ExportService(cfg, self.db, self.store)
        self.tools: ToolRegistry = default_registry()
        self.orchestrator: Orchestrator = create_orchestrator(self)
        self.needs_reindex = False
        self._initialized = False

    async def initialize(self) -> None:
        if self._initialized:
            return
        self.db.prepare_schema(auto_migrate=self.cfg.database.auto_migrate)
        try:
            dims = self.embedder.dimensions
        except Exception:
            dims = len(await self.embedder.embed_query("dimension probe"))
        self.vectors.initialize(dims)
        stored = self.db.get_setting("embedding_model")
        if stored is None:
            self.db.set_setting("embedding_model", self.embedder.model_id)
        elif stored != self.embedder.model_id:
            self.needs_reindex = True
            log.warning(
                "embedding model changed (%s → %s); run `webmind index --rebuild` to re-embed",
                stored,
                self.embedder.model_id,
            )
        tenants = (
            {self.cfg.app.default_tenant}
            | {self.cfg.tenant_of(s) for s in self.cfg.sources}
            | {self.cfg.tenant_of(d) for d in self.cfg.datasets}
        )
        with self.db.session() as s:
            for t in tenants:
                if s.get(Tenant, t) is None:
                    s.add(Tenant(id=t, name=t))
        # Access-policy edits take effect on restart, before any request is served, even without a sync.
        self.sync_engine.ensure_access_current()
        self._warn_unconfigured_sources()
        # Jobs left "running" by a crashed or killed process (their lease expired) are marked abandoned;
        # jobs of live, heartbeating syncs in other processes are untouched.
        self.sync_engine.leases.recover_abandoned_jobs()
        self._initialized = True

    def _warn_unconfigured_sources(self) -> None:
        """Indexed content of sources no longer configured (for their tenant) is hidden from every
        retrieval path (see ``Retriever.accessible_resource_ids``); say so, since it still uses disk."""
        configured = {(self.cfg.tenant_of(s), s.id) for s in self.cfg.sources}
        with self.db.session() as s:
            indexed = s.execute(
                select(Resource.tenant_id, Resource.connector_id, func.count())
                .where(Resource.status == "active")
                .group_by(Resource.tenant_id, Resource.connector_id)
            ).all()
        for tenant, source_id, n in indexed:
            if (tenant, source_id) not in configured:
                log.warning(
                    "source '%s' (tenant '%s') is not configured: its %d indexed resource(s) are hidden from "
                    "retrieval and kept on disk; re-add the source to restore them",
                    source_id,
                    tenant,
                    n,
                )

    async def close(self) -> None:
        for comp in (self.llm, self.embedder):
            if comp is not None:
                try:
                    await comp.aclose()
                except Exception:  # noqa: S110 - best-effort cleanup
                    pass
        self.datasets.dispose()
        self.db.dispose()

    # ------------------------------------------------------------- sync
    async def sync(
        self,
        source_id: str | None = None,
        *,
        trigger: str = "manual",
        rebuild: bool = False,
        uris: list[str] | None = None,
        wait_seconds: float = 0.0,
        skip_if_synced_within: float | None = None,
    ) -> list[SyncReport]:
        """Sync sources, each under its database lease (see ``SyncEngine.sync_source``)."""
        await self.initialize()
        if not self.cfg.sources:
            raise ConfigurationError("no sources configured")
        sources = [self.cfg.source(source_id)] if source_id else list(self.cfg.sources)
        reports = []
        for src in sources:
            reports.append(
                await self.sync_engine.sync_source(
                    src,
                    trigger=trigger,
                    rebuild=rebuild,
                    uris=uris,
                    wait_seconds=wait_seconds,
                    skip_if_synced_within=skip_if_synced_within,
                )
            )
        if rebuild:
            self.db.set_setting("embedding_model", self.embedder.model_id)
            self.needs_reindex = False
        return reports

    async def reembed(self) -> int:
        await self.initialize()
        n = await self.sync_engine.reembed_all()
        self.needs_reindex = False
        return n

    async def check_source(self, source_id: str) -> list[dict[str, Any]]:
        """Read-only health check of one configured source through its connector (``connectors test``, doctor).
        Results are redacted: they never contain the source's credentials."""
        from webmind.ingestion.connectors.base import redact
        from webmind.ingestion.sync import build_connector

        src = self.cfg.source(source_id)
        try:
            connector = build_connector(self.cfg, src)
        except Exception as exc:
            return [{"name": "configuration", "ok": False, "detail": redact(src, f"{type(exc).__name__}: {exc}")}]
        try:
            checks = await connector.check()
        except Exception as exc:
            return [{"name": "check", "ok": False, "detail": redact(src, f"{type(exc).__name__}: {exc}")}]
        finally:
            await connector.aclose()
        return [{"name": c.name, "ok": c.ok, "detail": redact(src, c.detail)} for c in checks]

    def sync_status(self, tenant_id: str) -> dict[str, Any]:
        with self.db.session() as s:
            counts = dict(
                s.execute(
                    select(Resource.status, func.count())
                    .where(Resource.tenant_id == tenant_id)
                    .group_by(Resource.status)
                ).all()
            )
            sources = []
            for src in self.cfg.sources:
                if self.cfg.tenant_of(src) != tenant_id:
                    continue
                job = s.execute(
                    select(SyncJob)
                    .where(SyncJob.tenant_id == tenant_id, SyncJob.connector_id == src.id)
                    .order_by(SyncJob.started_at.desc())
                    .limit(1)
                ).scalar_one_or_none()
                last_ok = s.execute(
                    select(SyncJob.finished_at)
                    .where(
                        SyncJob.tenant_id == tenant_id, SyncJob.connector_id == src.id, SyncJob.status == "succeeded"
                    )
                    .order_by(SyncJob.started_at.desc())
                    .limit(1)
                ).scalar_one_or_none()
                per_status = dict(
                    s.execute(
                        select(Resource.status, func.count())
                        .where(Resource.tenant_id == tenant_id, Resource.connector_id == src.id)
                        .group_by(Resource.status)
                    ).all()
                )
                with_errors = s.execute(
                    select(func.count()).where(
                        Resource.tenant_id == tenant_id,
                        Resource.connector_id == src.id,
                        Resource.status == "active",
                        Resource.error.is_not(None),
                    )
                ).scalar_one()
                holder = self.sync_engine.leases.holder(sync_lease_name(tenant_id, src.id))
                running = (
                    {
                        "job_id": holder.job_id,
                        "since": holder.acquired_at.isoformat() if holder.acquired_at else None,
                        "heartbeat_at": holder.heartbeat_at.isoformat() if holder.heartbeat_at else None,
                        "lease_expires_at": holder.expires_at.isoformat() if holder.expires_at else None,
                    }
                    if holder is not None and holder.live()
                    else None
                )
                sources.append(
                    {
                        "id": src.id,
                        "type": src.type,
                        "running": running,
                        "resources": {**per_status, "with_errors": with_errors},
                        "last_success_at": last_ok.isoformat() if last_ok else None,
                        "health": _health(job.status if job else None, with_errors),
                        "last_job": None
                        if job is None
                        else {
                            "status": job.status,
                            "trigger": job.trigger,
                            "started_at": job.started_at.isoformat() if job.started_at else None,
                            "finished_at": job.finished_at.isoformat() if job.finished_at else None,
                            "mode": (job.stats or {}).get("mode", "full"),
                            "stats": {k: v for k, v in (job.stats or {}).items() if k != "checkpoint"},
                            "error": job.error,
                        },
                    }
                )
        return {
            "resources": counts,
            "sources": sources,
            "embedding_model": self.embedder.model_id,
            "needs_reindex": self.needs_reindex,
        }

    # ------------------------------------------------------------- resources
    def list_resources(self, principal: Principal, limit: int = 200, offset: int = 0) -> list[dict[str, Any]]:
        allowed = set(self.retriever.accessible_resource_ids(principal))
        with self.db.session() as s:
            rows = (
                s.execute(
                    select(Resource)
                    .where(Resource.tenant_id == principal.tenant_id, Resource.status == "active")
                    .order_by(Resource.uri)
                )
                .scalars()
                .all()
            )
            visible = [r for r in rows if r.id in allowed][offset : offset + limit]
            return [
                {
                    "id": r.id,
                    "title": r.title,
                    "url": r.public_url,
                    "kind": r.kind,
                    "source": r.connector_id,
                    "version": r.current_version,
                    "last_synced_at": r.last_synced_at.isoformat() if r.last_synced_at else None,
                    "last_changed_at": r.last_changed_at.isoformat() if r.last_changed_at else None,
                }
                for r in visible
            ]

    def resource_chunks(self, principal: Principal, resource_id: str, limit: int = 20) -> list[RetrievedChunk]:
        with self.db.session() as s:
            res = s.get(Resource, resource_id)
            if res is None or not self.retriever.resource_decision(
                principal,
                tenant_id=res.tenant_id,
                source_id=res.connector_id,
                status=res.status,
                access=res.access,
                uri=res.uri,
                public_url=res.public_url,
                native=res.native,
                host=True,
            ):
                raise NotFoundError("resource not found")
            chunks = (
                s.execute(
                    select(Chunk)
                    .where(Chunk.resource_id == res.id, Chunk.version == res.current_version)
                    .order_by(Chunk.ordinal)
                    .limit(limit)
                )
                .scalars()
                .all()
            )
            fresh = Freshness(
                last_synced_at=res.last_synced_at, source_changed_at=res.last_changed_at, sync_method=res.sync_method
            )
            return [
                RetrievedChunk(
                    chunk_id=c.id,
                    resource_id=res.id,
                    text=c.text,
                    title=res.title,
                    heading=c.heading,
                    url=res.public_url,
                    anchor_url=deep_link(res.public_url, res.kind, c.anchor, c.heading, c.page),
                    version=c.version,
                    freshness=fresh,
                )
                for c in chunks
            ]
