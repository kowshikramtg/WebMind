"""Database-backed leases: at most one live owner per name, across processes and servers.

Used for source syncs (``sync:<tenant>:<source>``) and for the scheduler leader (``scheduler:leader``).

Acquisition is a single conditional ``UPDATE ... WHERE owner IS NULL OR expires_at < now`` (or an
``INSERT`` for a name never seen before, decided by the primary key), so exactly one contender wins on
SQLite (one writer at a time; ``BEGIN IMMEDIATE``) and PostgreSQL (row lock; the loser's ``WHERE`` is
re-evaluated against the committed row). Every acquisition increases ``generation`` (a fencing token).

A held lease is kept alive by a heartbeat *thread* (independent of a busy event loop). Renewal requires
the same owner and generation and an unexpired lease: once a lease has expired, its former holder can
never renew, release, or complete work under it, even if nobody has taken it yet. Expiry is what makes
crashes, kills and hangs safe: nothing stays locked longer than the TTL.

Timestamps come from the application clock (UTC). Hosts sharing a database must keep their clocks
synchronized (NTP); skew must stay well below ``ttl - heartbeat interval``.
"""

from __future__ import annotations

import asyncio
import logging
import os
import socket
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any

from sqlalchemy import and_, exists, insert, or_, select, update
from sqlalchemy.exc import IntegrityError

from webmind.core.errors import WebMindError
from webmind.storage.models import SyncJob, SyncLease, utcnow

if TYPE_CHECKING:
    from webmind.storage.database import Database

log = logging.getLogger("webmind.leases")

SCHEDULER_LEASE = "scheduler:leader"


class LeaseLostError(WebMindError):
    """The lease expired or was taken over; the holder must stop working under it."""


class _NotHeld(Exception):
    pass


def sync_lease_name(tenant_id: str, source_id: str) -> str:
    return f"sync:{tenant_id}:{source_id}"


def new_owner_id() -> str:
    """Unique per acquisition attempt: host, process and a random suffix."""
    return f"{socket.gethostname()[:60]}:{os.getpid()}:{uuid.uuid4().hex[:12]}"


def _aware(value: datetime | None) -> datetime | None:
    if value is not None and value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value


@dataclass(frozen=True)
class LeaseHolder:
    name: str
    owner: str | None
    generation: int
    job_id: str | None
    acquired_at: datetime | None
    heartbeat_at: datetime | None
    expires_at: datetime | None

    def live(self, now: datetime | None = None) -> bool:
        now = now or utcnow()
        return self.owner is not None and self.expires_at is not None and self.expires_at >= now


class Lease:
    """A lease this process holds. Not reusable after :meth:`release`."""

    def __init__(self, store: LeaseStore, name: str, owner: str, generation: int, ttl: float) -> None:
        self.store = store
        self.name = name
        self.owner = owner
        self.generation = generation
        self.ttl = ttl
        self._lost = threading.Event()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    # -- conditions ------------------------------------------------------------------------
    def _mine(self) -> Any:
        return and_(SyncLease.name == self.name, SyncLease.owner == self.owner, SyncLease.generation == self.generation)

    def held_clause(self, now: datetime) -> Any:
        """SQL condition that is true only while this lease is live and still ours (for guarded writes)."""
        return exists().where(self._mine(), SyncLease.expires_at >= now)

    def assert_held(self, session: Any) -> None:
        """Fence: raise :class:`LeaseLostError` unless this lease is live and still ours, *inside* ``session``'s
        transaction. Call it first in every write transaction that must not outlive the lease (use
        ``Database.write_session``). On PostgreSQL the lease row is share-locked until the transaction ends, so a
        takeover waits for the write instead of racing it; on SQLite the transaction already holds the write lock.
        Unlike :meth:`check`, this reads the database, so it also catches a lease that expired without the
        heartbeat noticing (a stalled process, a database outage)."""
        row = session.execute(
            select(SyncLease.generation)
            .where(self._mine(), SyncLease.expires_at >= utcnow())
            .with_for_update(read=True)
        ).first()
        if row is None:
            self._lost.set()
            raise LeaseLostError(f"lease '{self.name}' (generation {self.generation}) is no longer held; write refused")

    # -- lifecycle -------------------------------------------------------------------------
    @property
    def lost(self) -> bool:
        return self._lost.is_set()

    def check(self) -> None:
        if self._lost.is_set():
            raise LeaseLostError(f"lease '{self.name}' was lost (expired or taken over); stopping")

    def renew(self) -> bool:
        if self._lost.is_set():
            return False
        now = utcnow()
        with self.store.db.write_engine.begin() as conn:
            n = conn.execute(
                update(SyncLease)
                .where(self._mine(), SyncLease.expires_at >= now)
                .values(heartbeat_at=now, expires_at=now + timedelta(seconds=self.ttl))
            ).rowcount
        if n != 1:
            self._lost.set()
            log.warning("lease %s lost (generation %s): it expired or was taken over", self.name, self.generation)
            return False
        return True

    def start_heartbeat(self, interval: float | None = None) -> None:
        every = interval if interval is not None else max(self.ttl / 3, 0.05)

        def beat() -> None:
            while not self._stop.wait(every):
                try:
                    if not self.renew():
                        return
                except Exception:  # transient DB error: retry next beat; expiry still bounds the damage
                    log.exception("lease %s heartbeat failed", self.name)

        self._thread = threading.Thread(target=beat, name=f"lease-heartbeat:{self.name}", daemon=True)
        self._thread.start()

    def stop_heartbeat(self) -> None:
        self._stop.set()
        if self._thread is not None and self._thread is not threading.current_thread():
            self._thread.join(timeout=10)

    def release(self) -> None:
        """Give the lease up. Only clears the row if it is still this owner's (never someone else's)."""
        self.stop_heartbeat()
        now = utcnow()
        try:
            with self.store.db.write_engine.begin() as conn:
                conn.execute(update(SyncLease).where(self._mine()).values(owner=None, job_id=None, expires_at=now))
        except Exception:  # the lease simply expires instead
            log.exception("could not release lease %s; it will expire after %ss", self.name, self.ttl)
        self._lost.set()


def _release_unwanted(attempt: asyncio.Future) -> None:
    if not attempt.cancelled() and attempt.exception() is None and (lease := attempt.result()) is not None:
        lease.release()


class LeaseStore:
    def __init__(self, db: Database) -> None:
        self.db = db

    # -- acquisition -----------------------------------------------------------------------
    def try_acquire(self, name: str, ttl: float, *, owner: str | None = None) -> Lease | None:
        me = owner or new_owner_id()
        now = utcnow()
        expires = now + timedelta(seconds=ttl)
        with self.db.write_engine.begin() as conn:
            taken = conn.execute(
                update(SyncLease)
                .where(SyncLease.name == name, or_(SyncLease.owner.is_(None), SyncLease.expires_at < now))
                .values(
                    owner=me,
                    generation=SyncLease.generation + 1,
                    job_id=None,
                    acquired_at=now,
                    heartbeat_at=now,
                    expires_at=expires,
                )
            ).rowcount
            if taken == 1:
                generation = conn.execute(select(SyncLease.generation).where(SyncLease.name == name)).scalar_one()
                return Lease(self, name, me, generation, ttl)
        try:  # the name has never been leased: the primary key decides between racing inserters
            with self.db.write_engine.begin() as conn:
                conn.execute(
                    insert(SyncLease).values(
                        name=name,
                        owner=me,
                        generation=1,
                        acquired_at=now,
                        heartbeat_at=now,
                        expires_at=expires,
                    )
                )
            return Lease(self, name, me, 1, ttl)
        except IntegrityError:
            return None  # the row exists and is held by a live owner

    async def acquire(self, name: str, ttl: float, *, wait_seconds: float = 0.0, poll: float = 1.0) -> Lease | None:
        """Try until acquired or ``wait_seconds`` elapse (0 = a single attempt)."""
        deadline = time.monotonic() + max(wait_seconds, 0.0)
        while True:
            attempt = asyncio.ensure_future(asyncio.to_thread(self.try_acquire, name, ttl))
            try:
                lease = await asyncio.shield(attempt)
            except asyncio.CancelledError:
                # The attempt is already running in a thread and cannot be stopped: if it wins, give the lease
                # straight back instead of leaving it held (and never renewed) until it expires.
                attempt.add_done_callback(_release_unwanted)
                raise
            if lease is not None:
                return lease
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            await asyncio.sleep(min(poll, remaining))

    def holder(self, name: str) -> LeaseHolder | None:
        with self.db.engine.connect() as conn:
            row = conn.execute(select(SyncLease).where(SyncLease.name == name)).mappings().first()
        if row is None:
            return None
        return LeaseHolder(
            name=row["name"],
            owner=row["owner"],
            generation=row["generation"],
            job_id=row["job_id"],
            acquired_at=_aware(row["acquired_at"]),
            heartbeat_at=_aware(row["heartbeat_at"]),
            expires_at=_aware(row["expires_at"]),
        )

    # -- jobs under a lease ----------------------------------------------------------------
    def start_job(self, lease: Lease, job: SyncJob) -> bool:
        """Insert ``job`` and bind it to ``lease`` atomically; False (nothing written) if the lease is gone."""
        now = utcnow()
        try:
            with self.db.write_engine.begin() as conn:
                conn.execute(
                    insert(SyncJob).values(
                        id=job.id,
                        tenant_id=job.tenant_id,
                        connector_id=job.connector_id,
                        trigger=job.trigger,
                        status="running",
                        started_at=job.started_at,
                        stats={},
                    )
                )
                bound = conn.execute(
                    update(SyncLease).where(lease._mine(), SyncLease.expires_at >= now).values(job_id=job.id)
                ).rowcount
                if bound != 1:
                    raise _NotHeld  # rolls the job insert back with the transaction
        except _NotHeld:
            lease._lost.set()
            return False
        return True

    def finish_job(self, lease: Lease, job_id: str, **values: Any) -> bool:
        """Record the job's outcome only if ``lease`` is still live and ours, and the job is still running."""
        now = utcnow()
        with self.db.write_engine.begin() as conn:
            n = conn.execute(
                update(SyncJob)
                .where(SyncJob.id == job_id, SyncJob.status == "running", lease.held_clause(now))
                .values(finished_at=now, **values)
            ).rowcount
        return n == 1

    def recover_abandoned_jobs(self) -> int:
        """Mark ``running`` jobs whose lease is no longer live as ``abandoned`` (crash, kill, hang, or a
        pre-lease 0.1 job). Jobs of live, heartbeating leases are never touched."""
        now = utcnow()
        live = exists().where(SyncLease.job_id == SyncJob.id, SyncLease.owner.is_not(None), SyncLease.expires_at >= now)
        with self.db.write_engine.begin() as conn:
            n = conn.execute(
                update(SyncJob)
                .where(SyncJob.status == "running", ~live)
                .values(
                    status="abandoned",
                    finished_at=now,
                    error="abandoned: its sync lease expired (process crashed, was killed or stalled)",
                )
            ).rowcount
        if n:
            log.warning("recovered %d abandoned sync job(s)", n)
        return n
