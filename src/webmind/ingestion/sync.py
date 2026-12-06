"""Continuous synchronization engine.

New resource      → extract → normalize → fingerprint → version → chunk → embed → index
Changed resource  → compare fingerprint → new version → re-chunk/re-embed → swap index
Unchanged         → touch sync metadata + re-derive the access rule (no re-fetch/re-index)
Deleted resource  → mark deleted → remove from active retrieval → retention applies
Access policy     → per-source fingerprint; on change, every stored resource's access rule is
                    re-derived from current config at startup and before each sync (no fetch)

Each resource is processed in its own transaction, so an interrupted sync leaves the
index consistent and the next run resumes by fingerprint comparison.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
import time
import traceback
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import delete, func, select, update

from webmind.core import connector_registry
from webmind.core.config import SourceConfig, WebMindConfig
from webmind.core.errors import ConnectorError
from webmind.ingestion.chunking import chunk_document, embedding_text
from webmind.ingestion.connectors.base import FetchResult, PreviousState, ResourceRef, SourceConnector, redact
from webmind.ingestion.connectors.boundary import (
    FETCH_TIMEOUT_SECONDS,
    clean_checkpoint,
    clean_diagnostics,
    uri_problem,
    vet_result,
)
from webmind.ingestion.parsers import detect_kind, parse_document
from webmind.providers.base import EmbeddingProvider
from webmind.storage.database import Database
from webmind.storage.leases import Lease, LeaseLostError, LeaseStore, sync_lease_name
from webmind.storage.models import (
    Chunk,
    Connector,
    Document,
    EmbeddingCache,
    Resource,
    ResourceVersion,
    SyncJob,
    new_id,
    utcnow,
)
from webmind.storage.object_store import ContentStore, sha256_hex
from webmind.storage.search import VectorStore, normalize, pack_vector, unpack_vector

log = logging.getLogger("webmind.sync")

# Execution limits. A hung connector or parser must not hold a source's lease (it is renewed by a heartbeat thread
# for as long as the process lives): every await on connector or parser output is bounded, and so is the whole run
# (``synchronization.max_runtime_seconds``). Fetches are bounded by ``FETCH_TIMEOUT_SECONDS`` (boundary.py).
DISCOVER_STEP_TIMEOUT_SECONDS = 300.0  # one step of the listing (the next resource, or the end of the listing)
PARSE_TIMEOUT_SECONDS = 300.0  # parsing one document; a thread cannot be killed, but its result is discarded


@dataclass
class SyncReport:
    source_id: str
    job_id: str
    status: str = "running"
    discovered: int = 0
    new: int = 0
    changed: int = 0
    unchanged: int = 0
    not_modified: int = 0
    deleted: int = 0
    skipped: int = 0
    errors: int = 0
    duration_ms: float = 0.0
    error_samples: list[str] = field(default_factory=list)
    skipped_reason: str | None = None
    mode: str = "full"  # "full" or "incremental" (change-tracked listing; deletions wait for a full sync)
    diagnostics: dict[str, Any] | None = None  # connector progress details (never credentials)
    checkpoint: dict[str, Any] | None = None  # stored only when the whole sync succeeded under its lease
    warnings: list[str] = field(default_factory=list)  # partial extraction (a page or sheet skipped ...); still indexed
    warning_count: int = 0

    def as_dict(self) -> dict[str, Any]:
        return {k: v for k, v in self.__dict__.items()}


def build_connector(cfg: WebMindConfig, source: SourceConfig) -> SourceConnector:
    """The connector for ``source``, built by its type's registered factory (``core/connector_registry.py``)."""
    spec = connector_registry.get(source.type)
    if spec is None:  # pragma: no cover - configuration validation rejects unknown types
        raise ConnectorError(f"unsupported source type: {source.type}")
    return spec.build(cfg, source)


def checkpoint_of(db: Database, source: SourceConfig, tenant: str) -> dict[str, Any] | None:
    """The checkpoint of the source's latest fully successful sync that recorded one (targeted webhook syncs record
    none), if it was taken with the current source configuration. A configuration change (tables, filters,
    columns, ...) invalidates it, so the next sync is a full one. Checkpoints are written with the job's fenced
    completion (``LeaseStore.finish_job``): a sync that failed, was interrupted or lost its lease never stores one."""
    cfg_hash = sha256_hex(source.model_dump_json().encode())
    with db.session() as s:
        rows = s.execute(
            select(SyncJob.stats)
            .where(SyncJob.tenant_id == tenant, SyncJob.connector_id == source.id, SyncJob.status == "succeeded")
            .order_by(SyncJob.started_at.desc())
            .limit(50)
        ).scalars()
        for stats in rows:
            cp = stats.get("checkpoint") if isinstance(stats, dict) else None
            if isinstance(cp, dict):
                if cp.get("config_hash") != cfg_hash or not isinstance(cp.get("state"), dict):
                    return None
                return cp["state"]
    return None


def access_rule_for(source: SourceConfig, uri: str, public_url: str | None) -> tuple[dict[str, Any], str]:
    """The access rule for a resource and where it comes from: the first matching path rule, else the
    source default. This is the only implementation of path-rule matching (``access_for`` uses it)."""
    for i, rule in enumerate(source.path_rules):
        rx = re.compile(rule.pattern)
        if rx.search(uri) or (public_url and rx.search(public_url)):
            return rule.access.model_dump(), f"sources[{source.id}].path_rules[{i}] (pattern {rule.pattern!r})"
    return source.access.model_dump(), f"sources[{source.id}].access (source default)"


def access_for(source: SourceConfig, uri: str, public_url: str | None) -> dict[str, Any]:
    """Resolve the access rule for a resource: first matching path rule, else source default."""
    return access_rule_for(source, uri, public_url)[0]


# Bump when ``access_for`` semantics change, so stored rules are re-derived everywhere.
ACCESS_POLICY_VERSION = 1


def access_policy_fingerprint(source: SourceConfig, tenant: str) -> str:
    """Hash of every input ``access_for`` uses besides the resource's own uri/public_url."""
    material = {
        "v": ACCESS_POLICY_VERSION,
        "tenant": tenant,
        "access": source.access.model_dump(mode="json"),
        "path_rules": [r.model_dump(mode="json") for r in source.path_rules],
    }
    return sha256_hex(json.dumps(material, sort_keys=True, separators=(",", ":")).encode())


def _declared_metadata(source: SourceConfig, native: dict[str, Any]) -> dict[str, Any]:
    """What a document says about itself that the source lets it say (``document_metadata`` of file sources). The
    ACL can only narrow access; labels can feed policy conditions, so a source may refuse them or all of it."""
    mode = getattr(source, "document_metadata", "trust")
    if mode == "ignore":
        return {}
    if mode == "narrow":
        return {k: v for k, v in native.items() if k == "acl"}
    return native


def _access_policy_key(tenant: str, source_id: str) -> str:
    # Hashed: tenant and source ids are up to 64 chars each (no "/" allowed); the key column holds 128.
    return "access_policy:" + sha256_hex(f"{tenant}/{source_id}".encode())[:40]


class SyncEngine:
    def __init__(
        self,
        cfg: WebMindConfig,
        db: Database,
        cas: ContentStore,
        embedder: EmbeddingProvider,
        vectors: VectorStore,
    ) -> None:
        self.cfg = cfg
        self.db = db
        self.cas = cas
        self.embedder = embedder
        self.vectors = vectors
        self.leases = LeaseStore(db)

    # ------------------------------------------------------------- embeddings
    async def embed_chunks(self, texts: list[str], hashes: list[str]) -> list[list[float]]:
        """Embed with a content-keyed cache so unchanged chunk text is never re-embedded."""
        model_id = self.embedder.model_id
        with self.db.session() as s:
            rows = s.execute(
                select(EmbeddingCache.content_hash, EmbeddingCache.vector).where(
                    EmbeddingCache.model_id == model_id, EmbeddingCache.content_hash.in_(set(hashes))
                )
            ).all()
        cached = {h: unpack_vector(v) for h, v in rows}
        missing = [i for i, h in enumerate(hashes) if h not in cached]
        if missing:
            fresh = await self.embedder.embed_documents([texts[i] for i in missing])
            with self.db.session() as s:
                for i, vec in zip(missing, fresh, strict=True):
                    h = hashes[i]
                    if h not in cached:
                        cached[h] = vec
                        s.merge(EmbeddingCache(content_hash=h, model_id=model_id, vector=pack_vector(normalize(vec))))
        return [cached[h] for h in hashes]

    # ----------------------------------------------------------------- public
    async def sync_source(
        self,
        source: SourceConfig,
        *,
        trigger: str = "manual",
        uris: list[str] | None = None,
        rebuild: bool = False,
        connector: SourceConnector | None = None,
        wait_seconds: float = 0.0,
        skip_if_synced_within: float | None = None,
    ) -> SyncReport:
        """Synchronize one source while holding its database lease (one sync per source at a time,
        across processes and servers). If another sync holds it, wait up to ``wait_seconds`` and otherwise
        return a ``skipped`` report. ``skip_if_synced_within`` (seconds) is re-checked under the lease, so a
        scheduler never re-runs a source another process has just synced."""
        tenant = self.cfg.tenant_of(source)
        started = time.perf_counter()
        with self.db.session() as s:
            conn_row = s.get(Connector, source.id)
            cfg_hash = sha256_hex(source.model_dump_json().encode())
            if conn_row is None:
                s.add(Connector(id=source.id, tenant_id=tenant, type=source.type, config_hash=cfg_hash))
            else:
                if conn_row.tenant_id != tenant:
                    raise ConnectorError(f"source '{source.id}' already belongs to tenant '{conn_row.tenant_id}'")
                conn_row.config_hash = cfg_hash
        self.ensure_access_current([source])
        self.leases.recover_abandoned_jobs()

        name = sync_lease_name(tenant, source.id)
        lease = await self.leases.acquire(name, self.cfg.synchronization.lease_ttl_seconds, wait_seconds=wait_seconds)
        if lease is None:
            holder = self.leases.holder(name)
            until = holder.expires_at.strftime("%H:%M:%S UTC") if holder and holder.expires_at else "unknown"
            return SyncReport(
                source_id=source.id,
                job_id=(holder.job_id if holder else None) or "",
                status="skipped",
                skipped_reason=f"another sync of '{source.id}' is running (its lease is held until {until})",
            )
        try:
            if skip_if_synced_within is not None and self._synced_within(source.id, skip_if_synced_within):
                return SyncReport(
                    source_id=source.id, job_id="", status="skipped", skipped_reason="already synced recently"
                )
            job = SyncJob(id=new_id(), tenant_id=tenant, connector_id=source.id, trigger=trigger, started_at=utcnow())
            if not self.leases.start_job(lease, job):
                return SyncReport(
                    source_id=source.id, job_id="", status="skipped", skipped_reason="sync lease lost before start"
                )
            lease.start_heartbeat()
            return await self._run(source, tenant, job, lease, trigger, uris, rebuild, connector, started)
        finally:
            lease.release()

    def _synced_within(self, source_id: str, seconds: float) -> bool:
        with self.db.session() as s:
            row = s.get(Connector, source_id)
            last = row.last_sync_at if row else None
        if last is None:
            return False
        if last.tzinfo is None:
            last = last.replace(tzinfo=timezone.utc)
        return (utcnow() - last).total_seconds() < seconds

    async def _run(
        self,
        source: SourceConfig,
        tenant: str,
        job: SyncJob,
        lease: Lease,
        trigger: str,
        uris: list[str] | None,
        rebuild: bool,
        connector: SourceConnector | None,
        started: float,
    ) -> SyncReport:
        report = SyncReport(source_id=source.id, job_id=job.id)
        own_connector = connector is None
        connector = connector or build_connector(self.cfg, source)
        try:
            with self.db.session() as s:
                existing = {
                    r.uri: r
                    for r in s.execute(
                        select(Resource).where(Resource.tenant_id == tenant, Resource.connector_id == source.id)
                    ).scalars()
                }
            previous = {
                uri: PreviousState(
                    etag=r.etag,
                    last_modified=r.last_modified,
                    change_hint=r.change_hint,
                    content_hash=r.content_hash,
                    links=list(r.links or []),
                )
                for uri, r in existing.items()
                # native IS NULL: indexed before native metadata existed; fetch once unconditionally to extract it
                if r.status == "active" and not rebuild and r.native is not None
            }
            connector.prepare(previous)
            connector.resume(None if (rebuild or uris) else checkpoint_of(self.db, source, tenant))
            deadline = time.monotonic() + self.cfg.synchronization.max_runtime_seconds

            def alive() -> None:
                """Stop as soon as the lease is lost or the run is too long: never write under someone else's sync."""
                lease.check()
                if time.monotonic() > deadline:
                    raise ConnectorError(
                        f"the sync ran longer than synchronization.max_runtime_seconds "
                        f"({self.cfg.synchronization.max_runtime_seconds:g}s) and was stopped"
                    )

            seen: set[str] = set()
            if uris:  # targeted (webhook) sync
                refs = [ResourceRef(uri=u) for u in uris]
                for ref in refs:
                    alive()
                    seen.add(ref.uri)
                    await self._handle(connector, source, tenant, ref, previous.get(ref.uri), report, rebuild, lease)
            else:
                listing = connector.discover().__aiter__()
                try:
                    while True:
                        try:
                            ref = await asyncio.wait_for(listing.__anext__(), DISCOVER_STEP_TIMEOUT_SECONDS)
                        except StopAsyncIteration:
                            break
                        except asyncio.TimeoutError:
                            raise ConnectorError(
                                f"the listing stalled: no result within {DISCOVER_STEP_TIMEOUT_SECONDS:g}s"
                            ) from None
                        alive()
                        report.discovered += 1
                        if (problem := uri_problem(getattr(ref, "uri", None))) is not None:
                            report.errors += 1  # untrusted connector output: skipped, never stored
                            if len(report.error_samples) < 10:
                                report.error_samples.append(redact(source, problem)[:200])
                            continue
                        seen.add(ref.uri)
                        await self._handle(
                            connector, source, tenant, ref, previous.get(ref.uri), report, rebuild, lease
                        )
                finally:
                    aclose = getattr(listing, "aclose", None)
                    if aclose is not None:  # an abandoned listing releases its own resources
                        with contextlib.suppress(Exception):
                            await aclose()
                report.mode = "incremental" if connector.changes_only else "full"
                # Resources that disappeared from the source (not after a change-tracked listing: there, unlisted
                # resources are unchanged; the next full sync reconciles deletions).
                for uri, res in [] if connector.changes_only else existing.items():
                    if uri in seen or res.status != "active":
                        continue
                    alive()
                    gone = connector.discovery_complete or await connector.confirm_missing(uri)
                    if gone:
                        self._mark_deleted(res.id, tenant, lease)
                        report.deleted += 1
            report.status = "partial" if report.errors else "succeeded"
            if report.status == "succeeded" and not uris:
                state, why = clean_checkpoint(connector.checkpoint())
                if why:  # not stored: the next sync is a full one
                    log.warning("source %s: %s; the checkpoint is not stored", source.id, redact(source, why))
                if state is not None:
                    report.checkpoint = {"config_hash": sha256_hex(source.model_dump_json().encode()), "state": state}
        except Exception as exc:
            report.status = "failed"
            report.checkpoint = None
            report.errors += 1
            report.error_samples.append(redact(source, f"{type(exc).__name__}: {exc}")[:500])
            # Everything logged is redacted, the traceback too: a connector (possibly a third-party plugin) may put a
            # credential in an exception message. Connector errors are credential-free by contract: no traceback.
            detail = redact(source, f"{type(exc).__name__}: {exc}")[:500]
            if isinstance(exc, (ConnectorError, LeaseLostError)):
                log.error("sync of source %s failed: %s", source.id, detail)
            else:
                trace = redact(source, "".join(traceback.format_exception(exc)))[-4000:]
                log.error("sync of source %s failed: %s\n%s", source.id, detail, trace)
        finally:
            if report.status == "running":  # cancelled (shutdown) before finishing
                report.status = "cancelled"
            try:
                report.diagnostics = clean_diagnostics(source, connector.diagnostics())
            except Exception:  # diagnostics must never fail a sync
                log.debug("diagnostics unavailable for source %s", source.id)
            if own_connector:
                await connector.aclose()
            report.duration_ms = round((time.perf_counter() - started) * 1000, 1)
            lease.stop_heartbeat()
            # Only the lease owner may complete its job; a sync that lost its lease leaves the job to recovery.
            recorded = self.leases.finish_job(
                lease,
                job.id,
                status=report.status,
                stats=report.as_dict(),
                error="; ".join(report.error_samples) or None,
            )
            if not recorded:
                # The database is authoritative: a run whose completion it refused (lease expired or taken over,
                # job already recovered as abandoned) must not report success or hand out a checkpoint.
                log.warning("sync %s of source %s lost its lease; its outcome was not recorded", job.id, source.id)
                if report.status != "failed":
                    report.status = "failed"
                report.checkpoint = None
                note = "the sync lease was lost before the outcome could be recorded: the outcome was not recorded"
                if note not in report.error_samples and len(report.error_samples) < 10:
                    report.error_samples.append(note)
            elif report.status not in ("failed", "cancelled"):
                with self.db.session() as s:
                    conn_row = s.get(Connector, source.id)
                    if conn_row is not None:
                        conn_row.last_sync_at = utcnow()
            self.db.bump_generation(tenant)
        return report

    # ---------------------------------------------------------------- internals
    async def _handle(
        self,
        connector: SourceConnector,
        source: SourceConfig,
        tenant: str,
        ref: ResourceRef,
        previous: PreviousState | None,
        report: SyncReport,
        rebuild: bool,
        lease: Lease,
    ) -> None:
        try:
            result = await asyncio.wait_for(connector.fetch(ref, previous), FETCH_TIMEOUT_SECONDS)
            result = vet_result(ref, result, max_bytes=self.cfg.ingestion.max_document_bytes)
        except asyncio.TimeoutError:
            result = FetchResult(
                status="error", uri=ref.uri, error=f"fetch took longer than {FETCH_TIMEOUT_SECONDS:g}s"
            )
        except Exception as exc:  # connector bug — record and continue
            result = FetchResult(status="error", uri=ref.uri, error=f"{type(exc).__name__}: {exc}")
        if result.status == "not_modified":
            self._touch(source, tenant, ref.uri, result, lease)
            report.not_modified += 1
            return
        if result.status == "gone":
            res_id = self._resource_id(tenant, source.id, ref.uri)
            if res_id:
                self._mark_deleted(res_id, tenant, lease)
                report.deleted += 1
            return
        if result.status == "error":
            report.errors += 1
            if len(report.error_samples) < 10:
                report.error_samples.append(redact(source, f"{ref.uri}: {result.error}"))
            self._record_error(tenant, source.id, ref.uri, redact(source, result.error or "error"), lease)
            return
        try:
            outcome = await self._ingest(source, tenant, result, rebuild=rebuild, report=report, lease=lease)
        except LeaseLostError:
            raise  # not a problem of this resource: the whole run is over
        except Exception as exc:
            log.exception("failed to ingest %s", ref.uri)
            report.errors += 1
            if len(report.error_samples) < 10:
                report.error_samples.append(redact(source, f"{ref.uri}: {type(exc).__name__}: {exc}")[:500])
            self._record_error(tenant, source.id, ref.uri, redact(source, f"{type(exc).__name__}: {exc}"), lease)
            return
        setattr(report, outcome, getattr(report, outcome) + 1)

    def _resource_id(self, tenant: str, source_id: str, uri: str) -> str | None:
        with self.db.session() as s:
            return s.execute(
                select(Resource.id).where(
                    Resource.tenant_id == tenant, Resource.connector_id == source_id, Resource.uri == uri
                )
            ).scalar_one_or_none()

    def _touch(self, source: SourceConfig, tenant: str, uri: str, result: FetchResult, lease: Lease) -> None:
        with self.db.write_session() as s:
            lease.assert_held(s)
            res = s.execute(
                select(Resource).where(
                    Resource.tenant_id == tenant, Resource.connector_id == source.id, Resource.uri == uri
                )
            ).scalar_one_or_none()
            if res:
                res.last_synced_at = utcnow()
                res.error = None
                # Unchanged content still gets the *current* rule: a policy edit must not wait for an edit
                # of the content. Uses the stored public_url (not-modified responses carry none).
                res.access = access_for(source, res.uri, res.public_url)

    # ---------------------------------------------------------------- access policy
    def ensure_access_current(self, sources: Iterable[SourceConfig] | None = None) -> dict[str, int]:
        """Apply access-policy changes to already-indexed resources, without fetching anything.

        Called at runtime start-up and before every sync. When nothing changed this is one settings
        lookup per source. Returns ``{source_id: resources_whose_rule_changed}`` for refreshed sources.
        """
        refreshed: dict[str, int] = {}
        for source in self.cfg.sources if sources is None else sources:
            tenant = self.cfg.tenant_of(source)
            if self.db.get_setting(_access_policy_key(tenant, source.id)) == access_policy_fingerprint(source, tenant):
                continue
            refreshed[source.id] = n = self.refresh_access(source)
            if n:
                log.info("access policy of source %s changed: updated %d resource rule(s)", source.id, n)
        return refreshed

    def refresh_access(self, source: SourceConfig) -> int:
        """Re-derive the stored access rule of every resource of ``source`` (in its tenant only) from the
        current configuration, using stored metadata (uri, public_url). Returns how many changed."""
        tenant = self.cfg.tenant_of(source)
        changed = 0
        with self.db.session() as s:
            rows = s.execute(
                select(Resource.id, Resource.uri, Resource.public_url, Resource.access).where(
                    Resource.tenant_id == tenant, Resource.connector_id == source.id
                )
            ).all()
            for rid, uri, public_url, current in rows:
                access = access_for(source, uri, public_url)
                if access != current:
                    s.execute(update(Resource).where(Resource.id == rid).values(access=access))
                    changed += 1
        # Recorded only after the rules are committed: a crash in between just repeats the refresh.
        self.db.set_setting(_access_policy_key(tenant, source.id), access_policy_fingerprint(source, tenant))
        return changed

    def _record_error(self, tenant: str, source_id: str, uri: str, error: str, lease: Lease) -> None:
        # Errors never delete or hide existing indexed content; we only annotate it.
        with self.db.write_session() as s:
            lease.assert_held(s)
            res = s.execute(
                select(Resource).where(
                    Resource.tenant_id == tenant, Resource.connector_id == source_id, Resource.uri == uri
                )
            ).scalar_one_or_none()
            if res:
                res.error = error[:2000]

    async def purge_source(self, tenant: str, source_id: str, *, wait_seconds: float = 0.0) -> int | None:
        """Delete the indexed content of one source of one tenant (``connectors remove --purge``), under the source's
        sync lease so it cannot race a sync. Resources are marked deleted and their chunks and vectors removed,
        exactly as when the source itself deletes them. Returns the number purged, or ``None`` if the source is
        syncing elsewhere."""
        lease = await self.leases.acquire(
            sync_lease_name(tenant, source_id), self.cfg.synchronization.lease_ttl_seconds, wait_seconds=wait_seconds
        )
        if lease is None:
            return None
        try:
            with self.db.session() as s:
                ids = list(
                    s.execute(
                        select(Resource.id).where(
                            Resource.tenant_id == tenant,
                            Resource.connector_id == source_id,
                            Resource.status != "deleted",
                        )
                    ).scalars()
                )
            for rid in ids:
                lease.check()
                self._mark_deleted(rid, tenant, lease)
            self.db.bump_generation(tenant)
            return len(ids)
        finally:
            lease.release()

    def _mark_deleted(self, resource_id: str, tenant: str, lease: Lease) -> None:
        with self.db.write_session() as s:
            lease.assert_held(s)  # a worker that lost its lease must not delete what a newer sync may have restored
            res = s.get(Resource, resource_id)
            if res is None or res.tenant_id != tenant:
                return
            chunk_ids = list(s.execute(select(Chunk.id).where(Chunk.resource_id == resource_id)).scalars())
            s.execute(delete(Chunk).where(Chunk.resource_id == resource_id))
            res.status = "deleted"
            res.deleted_at = utcnow()
            res.last_synced_at = utcnow()
        self.vectors.delete(chunk_ids)

    async def _ingest(
        self,
        source: SourceConfig,
        tenant: str,
        result: FetchResult,
        *,
        rebuild: bool,
        report: SyncReport | None = None,
        lease: Lease,
    ) -> str:
        assert result.content is not None
        uri = result.uri
        # Parsing is CPU-bound and runs on untrusted files: keep the event loop (leases, other syncs) responsive,
        # and bound it. A thread cannot be killed, but once the wait is abandoned its result is discarded and it
        # can write nothing (parsers are pure functions).
        try:
            doc = await asyncio.wait_for(
                asyncio.to_thread(parse_document, result.content, content_type=result.content_type, uri=uri),
                PARSE_TIMEOUT_SECONDS,
            )
        except asyncio.TimeoutError:
            raise ConnectorError(f"parsing took longer than {PARSE_TIMEOUT_SECONDS:g}s; the file was skipped") from None
        if doc is None:
            return "skipped"
        if report is not None and doc.warnings:
            report.warning_count += len(doc.warnings)
            for w in doc.warnings:
                if len(report.warnings) < 20:
                    report.warnings.append(redact(source, f"{uri}: {w}")[:300])
        native = _declared_metadata(source, doc.native)
        with self.db.session() as s:
            res = s.execute(
                select(Resource).where(
                    Resource.tenant_id == tenant, Resource.connector_id == source.id, Resource.uri == uri
                )
            ).scalar_one_or_none()
            res_id = res.id if res else None
            res_status = res.status if res else None
            res_hash = res.content_hash if res else None
        if doc.noindex:
            if res_id and res_status == "active":
                self._mark_deleted(res_id, tenant, lease)
                return "deleted"
            return "skipped"

        title = doc.title or uri.rsplit("/", 1)[-1] or uri
        normalized = f"{title}\n\n{doc.text}"
        text_hash = sha256_hex(normalized.encode("utf-8"))
        access = access_for(source, uri, result.public_url)
        links = doc.links[:1000] if detect_kind(result.content_type, uri) == "html" else []

        if res_id and res_status == "active" and res_hash == text_hash and not rebuild:
            with self.db.write_session() as s:
                lease.assert_held(s)
                r = s.get(Resource, res_id)
                assert r is not None
                r.last_synced_at = utcnow()
                r.etag, r.last_modified, r.change_hint = result.etag, result.last_modified, result.change_hint
                r.access = access  # current rule; never re-index just to change permissions
                r.links = links
                r.native = native  # native ACL/labels can change without a text change
                r.error = None
            return "unchanged"

        # --- new or changed content: build the new representation first -------
        drafts = chunk_document(doc, size=self.cfg.ingestion.chunk_size, overlap=self.cfg.ingestion.chunk_overlap)
        embed_inputs = [embedding_text(title, d) for d in drafts]
        hashes = [sha256_hex(t.encode("utf-8")) for t in embed_inputs]
        vectors = await self.embed_chunks(embed_inputs, hashes) if drafts else []

        original = self.cas.put(result.content) if self.cfg.ingestion.store_originals else None
        self.cas.put(normalized.encode("utf-8"))
        now = utcnow()
        is_new = res_id is None
        with self.db.write_session() as s:
            lease.assert_held(s)  # the check and every write below are one transaction: nothing lands after takeover
            if res_id is None:
                r = Resource(tenant_id=tenant, connector_id=source.id, uri=uri, first_seen_at=now)
                s.add(r)
                s.flush()
            else:
                r = s.get(Resource, res_id)
                assert r is not None
            old_chunks = list(s.execute(select(Chunk.id).where(Chunk.resource_id == r.id)).scalars())
            s.execute(delete(Chunk).where(Chunk.resource_id == r.id))
            version_no = (r.current_version or 0) + 1
            ver = ResourceVersion(
                resource_id=r.id,
                version=version_no,
                content_hash=text_hash,
                original_hash=original.sha256 if original else None,
                original_size=len(result.content),
                content_type=result.content_type,
            )
            s.add(ver)
            s.flush()
            s.add(
                Document(
                    version_id=ver.id,
                    title=title,
                    description=doc.description,
                    text_hash=text_hash,
                    section_count=len(doc.sections),
                    char_count=len(doc.text),
                )
            )
            new_chunks: list[Chunk] = []
            for d, h in zip(drafts, hashes, strict=True):
                c = Chunk(
                    tenant_id=tenant,
                    resource_id=r.id,
                    version=version_no,
                    ordinal=d.ordinal,
                    heading=d.heading,
                    heading_path=d.heading_path,
                    anchor=d.anchor,
                    page=d.page,
                    text=d.text,
                    content_hash=h,
                    char_count=len(d.text),
                )
                new_chunks.append(c)
            # Update the title before chunk inserts so the FTS trigger indexes it.
            r.title = title[:1024]
            s.flush()
            s.add_all(new_chunks)
            s.flush()
            r.kind = detect_kind(result.content_type, uri) or "text"
            r.public_url = result.public_url
            r.status = "active"
            r.deleted_at = None
            r.access = access
            r.current_version = version_no
            r.content_hash = text_hash
            r.etag, r.last_modified, r.change_hint = result.etag, result.last_modified, result.change_hint
            r.sync_method = source.type
            r.last_synced_at = now
            r.last_changed_at = now
            r.last_indexed_at = now
            r.links = links
            r.native = native
            r.error = None
            items = [(c.id, tenant, r.id, v) for c, v in zip(new_chunks, vectors, strict=True)]
            resource_id = r.id
        self.vectors.delete(old_chunks)
        self.vectors.upsert(items, self.embedder.model_id)
        self._apply_retention(resource_id)
        return "new" if is_new else "changed"

    def _apply_retention(self, resource_id: str) -> None:
        keep = self.cfg.retention.keep_versions
        with self.db.session() as s:
            versions = list(
                s.execute(
                    select(ResourceVersion)
                    .where(ResourceVersion.resource_id == resource_id)
                    .order_by(ResourceVersion.version.desc())
                ).scalars()
            )
            stale = versions[keep:]
            hashes: set[str] = set()
            for v in stale:
                if v.original_hash:
                    hashes.add(v.original_hash)
                s.delete(v)
        # Garbage-collect blobs no longer referenced by any version (dedup-aware).
        for h in hashes:
            with self.db.session() as s:
                refs = s.execute(
                    select(func.count()).select_from(ResourceVersion).where(ResourceVersion.original_hash == h)
                ).scalar_one()
            if refs == 0:
                self.cas.delete(h)

    # ------------------------------------------------------- re-embedding
    async def reembed_all(self, tenant_id: str | None = None) -> int:
        """Re-embed every active chunk with the current embedding model (no re-fetch needed)."""
        with self.db.session() as s:
            q = (
                select(Chunk, Resource.title)
                .join(Resource, Resource.id == Chunk.resource_id)
                .where(Resource.status == "active")
            )
            if tenant_id:
                q = q.where(Chunk.tenant_id == tenant_id)
            rows = [(c.id, c.tenant_id, c.resource_id, c.text, c.heading_path, t) for c, t in s.execute(q).all()]
        from webmind.ingestion.chunking import ChunkDraft

        total = 0
        tenants: set[str] = set()
        for i in range(0, len(rows), 256):
            batch = rows[i : i + 256]
            texts = [
                embedding_text(t, ChunkDraft(ordinal=0, text=txt, heading=None, heading_path=list(hp or [])))
                for _, _, _, txt, hp, t in batch
            ]
            hashes = [sha256_hex(t.encode("utf-8")) for t in texts]
            vecs = await self.embed_chunks(texts, hashes)
            self.vectors.upsert(
                [(cid, ten, rid, v) for (cid, ten, rid, _, _, _), v in zip(batch, vecs, strict=True)],
                self.embedder.model_id,
            )
            tenants.update(ten for _, ten, *_ in batch)
            total += len(batch)
        for t in tenants:
            self.db.bump_generation(t)
        self.db.set_setting("embedding_model", self.embedder.model_id)
        return total


def now_utc() -> datetime:
    return datetime.now(timezone.utc)
