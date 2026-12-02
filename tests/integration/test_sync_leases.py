"""P0-2: database-backed sync leases, ownership, expiry, heartbeat, crash recovery and duplicate scheduling.

Concurrency is exercised with separate ``Database`` instances (separate engines and connections) and with
separate OS processes. Backend-independent tests run on SQLite always and on PostgreSQL when
``WEBMIND_TEST_POSTGRES_URL`` is set (the CI ``postgres`` job).
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import textwrap
import threading
import time
import uuid
from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy import create_engine, select, text, update

from webmind.api import app as api
from webmind.core.config import config_from_dict
from webmind.ingestion.connectors.filesystem import FilesystemConnector
from webmind.runtime import WebMindRuntime
from webmind.storage import migrate as m
from webmind.storage.database import Database
from webmind.storage.leases import SCHEDULER_LEASE, LeaseStore, sync_lease_name
from webmind.storage.models import Chunk, Connector, SyncJob, SyncLease, new_id, utcnow

PG_URL = os.environ.get("WEBMIND_TEST_POSTGRES_URL")
NAME = sync_lease_name("default", "docs")


# ----------------------------------------------------------------------------------------- backends


class Backend:
    """Opens independent Database instances (own engine + connection pool) on one shared database."""

    def __init__(self, url: str) -> None:
        self.url = url
        self.opened: list[Database] = []

    def open(self) -> Database:
        db = Database(self.url)
        self.opened.append(db)
        return db

    def close(self) -> None:
        for db in self.opened:
            db.dispose()


@pytest.fixture(
    params=[
        "sqlite",
        pytest.param("postgres", marks=[pytest.mark.postgres, pytest.mark.skipif(not PG_URL, reason="no PG")]),
    ]
)
def backend(request, tmp_path):
    if request.param == "sqlite":
        b = Backend(f"sqlite:///{(tmp_path / 'leases.db').as_posix()}")
        m.migrate(b.open())
        yield b
        b.close()
        return
    schema = f"wm_lease_{uuid.uuid4().hex[:8]}"
    admin = create_engine(PG_URL)
    with admin.begin() as c:
        c.execute(text(f'CREATE SCHEMA "{schema}"'))
    sep = "&" if "?" in PG_URL else "?"
    b = Backend(f"{PG_URL}{sep}options=-csearch_path%3D{schema}")
    m.migrate(b.open())
    yield b
    b.close()
    with admin.begin() as c:
        c.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
    admin.dispose()


def _job(db: Database, store: LeaseStore, lease) -> str:  # noqa: ANN001
    job = SyncJob(id=new_id(), tenant_id="default", connector_id="docs", trigger="test", started_at=utcnow())
    assert store.start_job(lease, job)
    return job.id


def _status(db: Database, job_id: str) -> str:
    with db.session() as s:
        return s.get(SyncJob, job_id).status


# ----------------------------------------------------------------------------------------- atomic acquisition


def test_exactly_one_of_many_concurrent_acquirers_wins(backend):
    stores = [LeaseStore(backend.open()) for _ in range(12)]
    barrier = threading.Barrier(len(stores))
    won: list = []

    def contend(store: LeaseStore) -> None:
        barrier.wait()
        lease = store.try_acquire(NAME, 30)
        if lease is not None:
            won.append(lease)

    threads = [threading.Thread(target=contend, args=(s,)) for s in stores]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    assert len(won) == 1, f"{len(won)} owners"
    assert stores[0].holder(NAME).owner == won[0].owner


def test_exactly_one_of_many_concurrent_takeovers_of_an_expired_lease_wins(backend):
    first = LeaseStore(backend.open()).try_acquire(NAME, 0.2)
    time.sleep(0.4)  # expired, never released
    stores = [LeaseStore(backend.open()) for _ in range(10)]
    barrier = threading.Barrier(len(stores))
    won: list = []

    def contend(store: LeaseStore) -> None:
        barrier.wait()
        lease = store.try_acquire(NAME, 30)
        if lease is not None:
            won.append(lease)

    threads = [threading.Thread(target=contend, args=(s,)) for s in stores]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    assert len(won) == 1 and won[0].generation == first.generation + 1


def test_exactly_one_of_several_processes_wins(tmp_path):
    url = f"sqlite:///{(tmp_path / 'leases.db').as_posix()}"
    m.migrate(Database(url))
    go = tmp_path / "go"
    code = textwrap.dedent(
        """
        import pathlib, sys, time
        from webmind.storage.database import Database
        from webmind.storage.leases import LeaseStore
        url, go, ready = sys.argv[1], pathlib.Path(sys.argv[2]), pathlib.Path(sys.argv[3])
        store = LeaseStore(Database(url))
        ready.write_text("ready")
        while not go.exists():
            time.sleep(0.005)
        print("WON" if store.try_acquire("sync:default:docs", 30) else "LOST", flush=True)
        """
    )
    procs = [
        subprocess.Popen(  # noqa: S603
            [sys.executable, "-c", code, url, str(go), str(tmp_path / f"ready{i}")], stdout=subprocess.PIPE, text=True
        )
        for i in range(6)
    ]
    deadline = time.monotonic() + 120
    while not all((tmp_path / f"ready{i}").exists() for i in range(6)):
        assert time.monotonic() < deadline, "processes did not start"
        time.sleep(0.05)
    go.write_text("go")
    outputs = [p.communicate(timeout=120)[0].strip() for p in procs]
    assert all(p.returncode == 0 for p in procs), outputs
    assert sorted(outputs) == ["LOST"] * 5 + ["WON"]


# ----------------------------------------------------------------------------------------- expiry, renewal, ownership


def test_expired_lease_is_taken_over_and_the_old_owner_is_fenced(backend):
    a_store, b_store = LeaseStore(backend.open()), LeaseStore(backend.open())
    a = a_store.try_acquire(NAME, 0.3)
    assert b_store.try_acquire(NAME, 30) is None  # live: refused
    time.sleep(0.5)
    b = b_store.try_acquire(NAME, 30)
    assert b is not None and b.generation == a.generation + 1
    assert a.renew() is False and a.lost  # expired: cannot renew
    a.release()  # must not release someone else's lease
    holder = b_store.holder(NAME)
    assert holder.owner == b.owner and holder.live()
    job = SyncJob(id=new_id(), tenant_id="default", connector_id="docs", trigger="t", started_at=utcnow())
    assert a_store.start_job(a, job) is False  # cannot start work under a lost lease...
    with b_store.db.session() as s:
        assert s.get(SyncJob, job.id) is None  # ...and nothing was written


def test_an_expired_owner_cannot_renew_even_if_nobody_took_over(backend):
    lease = LeaseStore(backend.open()).try_acquire(NAME, 0.2)
    time.sleep(0.4)
    assert lease.renew() is False and lease.lost


def test_renewal_extends_the_lease(backend):
    store = LeaseStore(backend.open())
    lease = store.try_acquire(NAME, 0.6)
    for _ in range(4):  # 1.2 s in total, twice the TTL
        time.sleep(0.3)
        assert lease.renew()
    assert LeaseStore(backend.open()).try_acquire(NAME, 30) is None


def test_only_the_lease_owner_can_complete_its_job(backend):
    a_store, b_store = LeaseStore(backend.open()), LeaseStore(backend.open())
    a = a_store.try_acquire(NAME, 0.3)
    job_id = _job(a_store.db, a_store, a)
    time.sleep(0.5)
    b = b_store.try_acquire(NAME, 30)
    assert b is not None
    assert a_store.finish_job(a, job_id, status="succeeded") is False  # fenced
    assert _status(b_store.db, job_id) == "running"
    assert b_store.recover_abandoned_jobs() == 1  # a's job has no live lease any more
    assert _status(b_store.db, job_id) == "abandoned"
    b_job = _job(b_store.db, b_store, b)
    assert b_store.finish_job(b, b_job, status="succeeded") is True
    assert b_store.finish_job(b, b_job, status="failed") is False  # completes exactly once


def test_release_frees_the_lease_immediately(backend):
    store = LeaseStore(backend.open())
    store.try_acquire(NAME, 300).release()
    assert LeaseStore(backend.open()).try_acquire(NAME, 30) is not None


# ----------------------------------------------------------------------------------------- heartbeat and recovery


def test_heartbeat_keeps_a_long_job_alive_and_recovery_leaves_it_alone(backend):
    owner_store, other = LeaseStore(backend.open()), LeaseStore(backend.open())
    lease = owner_store.try_acquire(NAME, 0.6)
    job_id = _job(owner_store.db, owner_store, lease)
    lease.start_heartbeat(0.15)
    try:
        deadline = time.monotonic() + 2.0  # more than three TTLs
        while time.monotonic() < deadline:
            assert other.recover_abandoned_jobs() == 0
            assert other.try_acquire(NAME, 30) is None
            time.sleep(0.1)
        assert _status(other.db, job_id) == "running" and not lease.lost
    finally:
        lease.release()
    assert other.try_acquire(NAME, 30) is not None


def test_recovery_marks_only_jobs_without_a_live_lease(backend):
    store = LeaseStore(backend.open())
    live = store.try_acquire(sync_lease_name("default", "live"), 300)
    live_job = _job(store.db, store, live)
    dead = store.try_acquire(sync_lease_name("default", "dead"), 0.2)
    dead_job = _job(store.db, store, dead)
    orphan = new_id()  # a 0.1-era job left "running" by a crash: no lease at all
    with store.db.session() as s:
        s.add(SyncJob(id=orphan, tenant_id="default", connector_id="old", trigger="cli", status="running"))
    time.sleep(0.4)
    assert LeaseStore(backend.open()).recover_abandoned_jobs() == 2
    assert _status(store.db, live_job) == "running"
    assert _status(store.db, dead_job) == "abandoned" and _status(store.db, orphan) == "abandoned"


def test_a_killed_process_never_leaves_a_permanent_lock(tmp_path):
    url = f"sqlite:///{(tmp_path / 'leases.db').as_posix()}"
    m.migrate(Database(url))
    marker = tmp_path / "holding"
    code = textwrap.dedent(
        """
        import pathlib, sys, time
        from webmind.storage.database import Database
        from webmind.storage.leases import LeaseStore
        from webmind.storage.models import SyncJob, new_id, utcnow
        store = LeaseStore(Database(sys.argv[1]))
        lease = store.try_acquire("sync:default:docs", 1.0)
        job = SyncJob(id=new_id(), tenant_id="default", connector_id="docs", trigger="cli", started_at=utcnow())
        assert store.start_job(lease, job)
        lease.start_heartbeat(0.2)
        pathlib.Path(sys.argv[2]).write_text(job.id)
        time.sleep(120)
        """
    )
    proc = subprocess.Popen([sys.executable, "-c", code, url, str(marker)])  # noqa: S603
    try:
        deadline = time.monotonic() + 90
        while not marker.exists():
            assert proc.poll() is None and time.monotonic() < deadline
            time.sleep(0.05)
        time.sleep(1.5)  # the heartbeat keeps it alive past its TTL while the process lives
        store = LeaseStore(Database(url))
        assert store.try_acquire(NAME, 30) is None and store.recover_abandoned_jobs() == 0
        proc.kill()  # crash: no release, no finally blocks
        proc.wait(timeout=30)
    finally:
        if proc.poll() is None:
            proc.kill()
    job_id = marker.read_text()
    time.sleep(1.3)  # one TTL after the last heartbeat
    assert store.recover_abandoned_jobs() == 1
    assert _status(store.db, job_id) == "abandoned"
    assert store.try_acquire(NAME, 30) is not None  # the source can sync again


# ----------------------------------------------------------------------------------------- syncs through the runtime


def _site(base: Path, pages: int = 6) -> None:
    (base / "site").mkdir(parents=True, exist_ok=True)
    for i in range(pages):
        (base / "site" / f"page{i}.md").write_text(
            f"# Page {i}\n\nContent number {i} about leases.\n", encoding="utf-8"
        )


def _cfg(base: Path, **sync):
    return config_from_dict(
        {
            "database": {"url": "sqlite:///./data/webmind.db"},
            "object_store": {"path": "./data/objects"},
            "llm": {"provider": "none"},
            "synchronization": {"lease_ttl_seconds": 1, **sync},
            "sources": [
                {
                    "id": "docs",
                    "type": "filesystem",
                    "path": "./site",
                    "patterns": ["**/*.md"],
                    "access": {"visibility": "public"},
                    "sync": {"interval_minutes": 60},
                }
            ],
        },
        base_dir=base,
    )


class SlowConnector(FilesystemConnector):
    """A filesystem connector that takes ``delay`` seconds per fetch (a slow site)."""

    delay = 0.3

    async def fetch(self, ref, previous=None):  # noqa: ANN001, ANN201
        await asyncio.sleep(self.delay)
        return await super().fetch(ref, previous)


def _slow(rt: WebMindRuntime) -> SlowConnector:
    src = rt.cfg.source("docs")
    return SlowConnector(src, rt.cfg.resolve_path(src.path), rt.cfg.ingestion.max_document_bytes)


async def _runtime(base: Path, **sync) -> WebMindRuntime:
    rt = WebMindRuntime(_cfg(base, **sync), llm=False, reranker=False)
    await rt.initialize()
    return rt


async def _wait_for_holder(rt: WebMindRuntime) -> None:
    for _ in range(200):
        h = rt.sync_engine.leases.holder(NAME)
        if h and h.live() and h.job_id:
            return
        await asyncio.sleep(0.02)
    raise AssertionError("first sync never took the lease")


async def test_concurrent_syncs_of_one_source_run_once(tmp_path):
    _site(tmp_path)
    one, two = await _runtime(tmp_path), await _runtime(tmp_path)  # two "server processes" on one database
    try:
        first = asyncio.create_task(one.sync_engine.sync_source(one.cfg.source("docs"), connector=_slow(one)))
        await _wait_for_holder(one)
        status = two.sync_status("default")["sources"][0]
        assert status["running"] and status["running"]["job_id"]  # visible while it runs
        (second,) = await two.sync("docs")  # scheduled-style: no waiting
        report = await first
    finally:
        await one.close()
        await two.close()
    assert second.status == "skipped" and "another sync of 'docs' is running" in second.skipped_reason
    assert report.status == "succeeded" and report.new == 6
    rt = await _runtime(tmp_path)
    try:
        with rt.db.session() as s:
            jobs = s.execute(select(SyncJob.status)).scalars().all()
            chunks = s.execute(select(Chunk.id)).scalars().all()
        assert jobs == ["succeeded"] and len(chunks) == 6  # exactly one run's worth of data
        assert rt.sync_status("default")["sources"][0]["running"] is None
    finally:
        await rt.close()


async def test_webhook_admin_and_cli_style_syncs_wait_for_the_running_one(tmp_path):
    _site(tmp_path)
    one, two = await _runtime(tmp_path), await _runtime(tmp_path)
    try:
        first = asyncio.create_task(one.sync_engine.sync_source(one.cfg.source("docs"), connector=_slow(one)))
        await _wait_for_holder(one)
        (waited,) = await two.sync("docs", trigger="webhook", wait_seconds=30)
        assert (await first).status == "succeeded"
    finally:
        await one.close()
        await two.close()
    assert waited.status == "succeeded" and waited.new == 0  # ran after the first, found nothing new


async def test_a_sync_that_loses_its_lease_stops_and_does_not_record_success(tmp_path):
    _site(tmp_path, pages=10)
    one = await _runtime(tmp_path)
    thief = LeaseStore(one.db)
    try:
        task = asyncio.create_task(one.sync_engine.sync_source(one.cfg.source("docs"), connector=_slow(one)))
        await _wait_for_holder(one)
        holder = thief.holder(NAME)
        with one.db.write_engine.begin() as conn:  # simulate a stall long enough for the lease to expire...
            conn.execute(
                update(SyncLease).where(SyncLease.name == NAME).values(expires_at=utcnow() - timedelta(seconds=1))
            )
        stolen = thief.try_acquire(NAME, 30)  # ...and another process taking over
        assert stolen is not None and stolen.generation == holder.generation + 1
        report = await task
        assert report.status == "failed" and any("LeaseLostError" in e for e in report.error_samples)
        assert report.new < 10  # it stopped part-way instead of continuing under someone else's lease
        with one.db.session() as s:
            assert s.get(SyncJob, holder.job_id).status == "running"  # not recorded by a non-owner
            assert s.get(Connector, "docs").last_sync_at is None
        assert thief.holder(NAME).owner == stolen.owner  # its release did not free the thief's lease
        assert thief.recover_abandoned_jobs() == 1
    finally:
        await one.close()


async def test_startup_recovers_jobs_left_running_by_a_crash(tmp_path):
    _site(tmp_path)
    rt = await _runtime(tmp_path)
    stale = new_id()
    with rt.db.session() as s:
        s.add(SyncJob(id=stale, tenant_id="default", connector_id="docs", trigger="cli", status="running"))
    await rt.close()
    rt = await _runtime(tmp_path)  # restart
    try:
        with rt.db.session() as s:
            row = s.get(SyncJob, stale)
            assert row.status == "abandoned" and "lease expired" in row.error
    finally:
        await rt.close()


# ----------------------------------------------------------------------------------------- scheduling


async def test_one_scheduler_leader_and_one_scheduled_run_across_processes(tmp_path, monkeypatch):
    monkeypatch.setattr(api, "SCHEDULER_TICK_SECONDS", 0.2)  # leader lease TTL = max(1, 0.6) s
    _site(tmp_path)
    runtimes = [await _runtime(tmp_path) for _ in range(3)]
    leaders: list = [None] * 3
    try:
        for _ in range(4):  # four rounds; every process ticks concurrently each round
            results = await asyncio.gather(*(api.scheduler_tick(rt, leaders[i]) for i, rt in enumerate(runtimes)))
            leaders = [leader for leader, _ in results]
            assert sum(1 for leader in leaders if leader is not None) == 1
        with runtimes[0].db.session() as s:
            scheduled = s.execute(select(SyncJob).where(SyncJob.trigger == "schedule")).scalars().all()
        assert len(scheduled) == 1 and scheduled[0].status == "succeeded"

        # Leader crash (heartbeat stops, lease never released): another process takes over after expiry.
        idx = next(i for i, leader in enumerate(leaders) if leader is not None)
        leaders[idx].stop_heartbeat()
        await asyncio.sleep(1.2)
        others = [i for i in range(3) if i != idx]
        new_leader, _ = await api.scheduler_tick(runtimes[others[0]], None)
        assert new_leader is not None and new_leader.generation == leaders[idx].generation + 1
        new_leader.release()
    finally:
        for leader in leaders:
            if leader is not None:
                leader.release()
        for rt in runtimes:
            await rt.close()


async def test_a_due_check_is_repeated_under_the_source_lease(tmp_path):
    _site(tmp_path)
    rt = await _runtime(tmp_path)
    try:
        assert (await rt.sync("docs", trigger="schedule", skip_if_synced_within=3600))[0].status == "succeeded"
        (again,) = await rt.sync("docs", trigger="schedule", skip_if_synced_within=3600)  # stale "due" decision
        assert again.status == "skipped" and again.skipped_reason == "already synced recently"
        with rt.db.session() as s:
            assert len(s.execute(select(SyncJob)).scalars().all()) == 1
    finally:
        await rt.close()


def test_scheduler_leader_lease_name_is_distinct_from_source_leases():
    assert SCHEDULER_LEASE not in {sync_lease_name("default", "docs"), sync_lease_name("scheduler", "leader")}
