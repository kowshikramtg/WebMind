"""V2.4 sync reliability: lease fencing, accurate outcomes, bounded execution, safe recovery, shutdown.

Worker loss is simulated deterministically: a connector hook pauses a sync at a precise point, the test expires the
lease in the database (a stall) and lets a second worker take over, then resumes the first. Whatever the first worker
then tries to write must be refused by the database, and what it reports must match what was persisted.

Runs on SQLite always and on PostgreSQL when ``WEBMIND_TEST_POSTGRES_URL`` is set."""

from __future__ import annotations

import asyncio
import os
import time
import uuid
from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy import create_engine, func, select, text, update
from tests.integration.test_sync_leases import NAME, backend  # noqa: F401, F811 - the fixture is used by name

from webmind.core.config import config_from_dict
from webmind.ingestion import sync as sync_module
from webmind.ingestion.connectors.filesystem import FilesystemConnector
from webmind.ingestion.sync import checkpoint_of
from webmind.runtime import WebMindRuntime
from webmind.storage.leases import LeaseLostError, LeaseStore, sync_lease_name
from webmind.storage.models import Chunk, Connector, Resource, SyncJob, SyncLease, utcnow

PG_URL = os.environ.get("WEBMIND_TEST_POSTGRES_URL")

V1 = "# Alpha\n\nThe first version mentions zanzibar.\n"
V2 = "# Alpha\n\nThe second version mentions quokka.\n"


# ------------------------------------------------------------------------------------------------ helpers


class Hooked(FilesystemConnector):
    """A filesystem connector whose steps can be paused or instrumented by the test."""

    def __init__(self, *args, **kw):
        super().__init__(*args, **kw)
        self.hooks: dict = {}

    async def fetch(self, ref, previous=None):
        result = await super().fetch(ref, previous)  # the content is read first, then the worker "stalls"
        if (hook := self.hooks.get(("fetch", ref.uri))) is not None:
            await hook()
        return result

    async def discover(self):
        async for ref in super().discover():
            yield ref
            if (hook := self.hooks.get(("listed", ref.uri))) is not None:
                await hook()
        if (hook := self.hooks.get("listing-complete")) is not None:  # the listing is complete, deletions follow
            await hook()

    def checkpoint(self):
        if (hook := self.hooks.get("checkpoint")) is not None:
            hook()
        return {"marker": 1}


class Env:
    def __init__(self, rt: WebMindRuntime, sid: str, site: Path) -> None:
        self.rt, self.sid, self.site = rt, sid, site
        self.engine = rt.sync_engine
        self.source = rt.cfg.source(sid)
        self.lease = sync_lease_name("default", sid)

    def connector(self) -> Hooked:
        return Hooked(self.source, self.rt.cfg.resolve_path(self.source.path), self.rt.cfg.ingestion.max_document_bytes)

    def write(self, name: str, text_: str) -> None:
        (self.site / name).write_text(text_, encoding="utf-8")

    def expire_lease(self) -> None:
        """The holder stalls: its lease runs out (nobody has taken it over yet)."""
        with self.rt.db.write_engine.begin() as conn:
            conn.execute(
                update(SyncLease).where(SyncLease.name == self.lease).values(expires_at=utcnow() - timedelta(seconds=5))
            )

    def holder(self):
        return self.engine.leases.holder(self.lease)

    def resources(self) -> dict[str, Resource]:
        with self.rt.db.session() as s:
            rows = s.execute(select(Resource).where(Resource.connector_id == self.sid)).scalars().all()
            s.expunge_all()
        return {r.uri: r for r in rows}

    def active(self) -> set[str]:
        return {u for u, r in self.resources().items() if r.status == "active"}

    def chunk_text(self, uri: str) -> str:
        res = self.resources()[uri]
        with self.rt.db.session() as s:
            return " ".join(s.execute(select(Chunk.text).where(Chunk.resource_id == res.id)).scalars())

    def jobs(self) -> list[SyncJob]:
        with self.rt.db.session() as s:
            rows = (
                s.execute(select(SyncJob).where(SyncJob.connector_id == self.sid).order_by(SyncJob.started_at))
                .scalars()
                .all()
            )
            s.expunge_all()
        return list(rows)


@pytest.fixture(
    params=[
        "sqlite",
        pytest.param("postgres", marks=[pytest.mark.postgres, pytest.mark.skipif(not PG_URL, reason="no PG")]),
    ]
)
async def env(request, tmp_path):
    sid = f"rel{uuid.uuid4().hex[:8]}"  # unique: PostgreSQL runs share the public tables
    site = tmp_path / "site"
    site.mkdir()
    for name in ("a.md", "b.md"):
        (site / name).write_text(V1 if name == "a.md" else "# Bravo\n\nThe bravo page about hyena.\n", encoding="utf-8")
    data = {
        "database": {"url": "sqlite:///./data/webmind.db"},
        "object_store": {"path": "./data/objects"},
        "llm": {"provider": "none"},
        "synchronization": {"lease_ttl_seconds": 30},  # heartbeat every 10 s: the database fence is under test
        "sources": [
            {
                "id": sid,
                "type": "filesystem",
                "path": "./site",
                "patterns": ["**/*.md"],
                "access": {"visibility": "public"},
            }
        ],
    }
    admin = schema = None
    if request.param == "postgres":
        schema = f"rel_{uuid.uuid4().hex[:10]}"
        admin = create_engine(PG_URL)
        with admin.begin() as c:
            c.execute(text(f'CREATE SCHEMA "{schema}"'))
            c.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
        sep = "&" if "?" in PG_URL else "?"
        data["database"]["url"] = f"{PG_URL}{sep}options=-csearch_path%3D{schema},public"
    rt = WebMindRuntime(config_from_dict(data, base_dir=tmp_path), llm=False, reranker=False)
    await rt.initialize()
    e = Env(rt, sid, site)
    yield e
    try:
        await rt.sync_engine.purge_source("default", sid)
    finally:
        await rt.close()
        if admin is not None:
            with admin.begin() as c:
                c.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
            admin.dispose()


class Gate:
    """Pause a connector step until the test lets it go."""

    def __init__(self) -> None:
        self.reached = asyncio.Event()
        self._go = asyncio.Event()

    async def __call__(self) -> None:
        self.reached.set()
        await self._go.wait()

    def release(self) -> None:
        self._go.set()


# ------------------------------------------------------------------------------------------- 1. fencing


async def test_a_stale_worker_cannot_overwrite_what_a_newer_worker_indexed(env):
    w1, gate = env.connector(), Gate()
    w1.hooks[("fetch", "a.md")] = gate  # worker 1 has read V1 and is about to index it
    first = asyncio.create_task(env.engine.sync_source(env.source, connector=w1))
    await asyncio.wait_for(gate.reached.wait(), 30)
    env.expire_lease()
    env.write("a.md", V2)  # the content moved on while worker 1 was stalled
    second = await env.engine.sync_source(env.source)  # worker 2 recovers worker 1's job and takes the lease
    assert (second.status, second.errors) == ("succeeded", 0) and "quokka" in env.chunk_text("a.md")
    version = env.resources()["a.md"].current_version
    gate.release()
    stale = await asyncio.wait_for(first, 30)
    assert stale.status == "failed" and any("lease" in e.lower() for e in stale.error_samples)
    # nothing of worker 1 reached the index: still worker 2's version of the content, no extra version
    assert "quokka" in env.chunk_text("a.md") and "zanzibar" not in env.chunk_text("a.md")
    assert env.resources()["a.md"].current_version == version
    # and the persisted jobs agree with the reports
    statuses = {j.id: j.status for j in env.jobs()}
    assert stale.job_id and statuses[stale.job_id] == "abandoned" and statuses[second.job_id] == "succeeded"


async def test_a_stale_worker_cannot_delete_what_a_newer_worker_still_sees(env):
    await env.engine.sync_source(env.source)
    assert env.active() == {"a.md", "b.md"}
    (env.site / "b.md").rename(env.site / "b.moved")  # worker 1's complete listing no longer contains b.md
    w1, gate = env.connector(), Gate()
    w1.hooks["listing-complete"] = gate
    first = asyncio.create_task(env.engine.sync_source(env.source, connector=w1))
    await asyncio.wait_for(gate.reached.wait(), 30)
    env.expire_lease()
    (env.site / "b.moved").rename(env.site / "b.md")  # ...but b.md is back for worker 2
    second = await env.engine.sync_source(env.source)
    assert second.status == "succeeded" and second.deleted == 0 and env.active() == {"a.md", "b.md"}
    gate.release()  # worker 1 now applies its stale deletion
    stale = await asyncio.wait_for(first, 30)
    assert stale.status == "failed" and stale.deleted == 0
    assert env.active() == {"a.md", "b.md"}  # b.md survived
    assert env.resources()["b.md"].status == "active"


async def test_a_stale_worker_cannot_record_errors_or_touch_resources(env):
    await env.engine.sync_source(env.source)
    lease = await env.engine.leases.acquire(env.lease, 30)
    env.expire_lease()
    thief = env.engine.leases.try_acquire(env.lease, 30)
    assert thief is not None and thief.generation == lease.generation + 1
    res = env.resources()["a.md"]
    before = (res.error, res.last_synced_at)
    with pytest.raises(LeaseLostError):
        env.engine._record_error("default", env.sid, "a.md", "stale failure", lease)
    with pytest.raises(LeaseLostError):
        env.engine._mark_deleted(res.id, "default", lease)
    with pytest.raises(LeaseLostError):
        env.engine._touch(
            env.source, "default", "a.md", sync_module.FetchResult(status="not_modified", uri="a.md"), lease
        )
    after = env.resources()["a.md"]
    assert (after.error, after.last_synced_at) == before and after.status == "active"
    assert env.engine.leases.holder(env.lease).owner == thief.owner  # the stale worker's release freed nothing
    lease.release()
    assert env.engine.leases.holder(env.lease).owner == thief.owner


# ------------------------------------------------------------------------------------ 2. accurate outcomes


async def test_a_sync_whose_final_state_is_rejected_never_reports_success_or_a_checkpoint(env):
    w1 = env.connector()
    thief: list = []

    def lose_the_lease_at_the_very_end() -> None:  # after every file, just before the outcome is recorded
        env.expire_lease()
        thief.append(env.engine.leases.try_acquire(env.lease, 30))

    w1.hooks["checkpoint"] = lose_the_lease_at_the_very_end
    report = await env.engine.sync_source(env.source, connector=w1)
    assert thief and thief[0] is not None
    assert report.status == "failed" and report.checkpoint is None
    assert any("lease" in e.lower() and "not recorded" in e.lower() for e in report.error_samples)
    (job,) = env.jobs()
    assert job.status == "running"  # the database never saw a completion from the stale worker
    assert checkpoint_of(env.rt.db, env.source, "default") is None
    with env.rt.db.session() as s:
        assert s.get(Connector, env.sid).last_sync_at is None
    assert env.engine.leases.recover_abandoned_jobs() == 1
    assert env.jobs()[0].status == "abandoned"


async def test_a_successful_sync_report_matches_the_persisted_job(env):
    w1 = env.connector()
    report = await env.engine.sync_source(env.source, connector=w1)
    (job,) = env.jobs()
    assert report.status == job.status == "succeeded" and job.finished_at is not None
    assert job.stats["new"] == report.new == 2 and job.stats["checkpoint"]["state"] == {"marker": 1}
    assert checkpoint_of(env.rt.db, env.source, "default") == {"marker": 1}


# ------------------------------------------------------------------------------- 3. cancellation, shutdown


async def test_a_cancelled_sync_is_recorded_as_cancelled_with_no_checkpoint_and_no_deletions(env):
    await env.engine.sync_source(env.source, connector=env.connector())  # baseline with a stored checkpoint
    assert checkpoint_of(env.rt.db, env.source, "default") == {"marker": 1}
    (env.site / "b.md").unlink()  # a deletion the interrupted run must not apply
    env.write("c.md", "# Charlie\n\nThe charlie page about lemur.\n")
    w, gate = env.connector(), Gate()
    w.hooks[("fetch", "c.md")] = gate
    task = asyncio.create_task(env.engine.sync_source(env.source, connector=w))
    await asyncio.wait_for(gate.reached.wait(), 30)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    last = env.jobs()[-1]
    assert last.status == "cancelled" and last.finished_at is not None
    assert (last.stats or {}).get("checkpoint") is None
    assert env.active() == {"a.md", "b.md"}  # b.md not deleted, c.md not half-indexed
    assert env.holder().owner is None  # the lease was released, not left to expire
    done = await env.engine.sync_source(env.source, connector=env.connector())  # recovery
    assert done.status == "succeeded" and done.deleted == 1 and env.active() == {"a.md", "c.md"}


async def test_cancelling_while_waiting_for_the_lease_never_leaks_one(env, monkeypatch):
    store = env.engine.leases
    real = LeaseStore.try_acquire

    def slow_acquire(self, name, ttl, **kw):
        time.sleep(0.4)  # the attempt is in flight in a worker thread when the caller is cancelled
        return real(self, name, ttl, **kw)

    monkeypatch.setattr(LeaseStore, "try_acquire", slow_acquire)
    task = asyncio.create_task(store.acquire(env.lease, 30))
    await asyncio.sleep(0.1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.sleep(1.0)  # the abandoned attempt completes in its thread
    monkeypatch.undo()
    holder = store.holder(env.lease)
    assert holder is None or not holder.live()  # nobody is left holding a lease no one will renew or release
    again = await store.acquire(env.lease, 30)
    assert again is not None  # the source can sync immediately
    again.release()


# ------------------------------------------------------------------------------------ 4. bounded execution


async def test_a_hanging_listing_is_cut_off_and_releases_the_lease_without_side_effects(env, monkeypatch):
    await env.engine.sync_source(env.source, connector=env.connector())
    (env.site / "b.md").unlink()
    monkeypatch.setattr(sync_module, "DISCOVER_STEP_TIMEOUT_SECONDS", 0.5)
    w = env.connector()

    async def never() -> None:
        await asyncio.sleep(3600)

    w.hooks[("listed", "a.md")] = never  # the listing stalls after its first entry
    started = time.monotonic()
    report = await env.engine.sync_source(env.source, connector=w)
    assert time.monotonic() - started < 15
    assert report.status == "failed" and any("listing" in e and "0.5" in e for e in report.error_samples)
    assert report.deleted == 0 and report.checkpoint is None and env.active() == {"a.md", "b.md"}
    assert env.holder().owner is None
    assert env.jobs()[-1].status == "failed"


async def test_parsing_is_bounded_and_one_stuck_file_does_not_stop_the_others(env, monkeypatch):
    real = sync_module.parse_document

    def slow_for_a(content, **kw):
        if kw["uri"] == "a.md":
            time.sleep(2.0)
        return real(content, **kw)

    monkeypatch.setattr(sync_module, "parse_document", slow_for_a)
    monkeypatch.setattr(sync_module, "PARSE_TIMEOUT_SECONDS", 0.4)
    report = await env.engine.sync_source(env.source, connector=env.connector())
    assert report.status == "partial" and report.errors == 1 and report.new == 1
    assert any("a.md" in e and "parsing took longer" in e for e in report.error_samples)
    assert env.active() == {"b.md"} and report.checkpoint is None
    monkeypatch.undo()
    await asyncio.sleep(2.2)  # the abandoned parse finishes in its thread; it can write nothing
    assert env.active() == {"b.md"}
    again = await env.engine.sync_source(env.source, connector=env.connector())
    assert again.status == "succeeded" and env.active() == {"a.md", "b.md"}


async def test_a_sync_cannot_run_longer_than_the_configured_limit(env):
    env.rt.cfg.synchronization.max_runtime_seconds = 1.0
    env.write("c.md", "# Charlie\n\nThe charlie page.\n")
    w = env.connector()
    original = w.fetch

    async def slow_fetch(ref, previous=None):
        await asyncio.sleep(0.7)
        return await original(ref, previous)

    w.fetch = slow_fetch  # type: ignore[method-assign]
    report = await env.engine.sync_source(env.source, connector=w)
    assert report.status == "failed" and any("max_runtime_seconds" in e for e in report.error_samples)
    assert 1 <= report.new < 3 and report.deleted == 0 and report.checkpoint is None
    assert len(env.active()) == report.new  # what was committed stays; nothing is half-written
    assert env.holder().owner is None


# ------------------------------------------------------------------------------------ 5. lease unit level


def test_assert_held_is_true_only_for_the_current_live_owner(tmp_path):
    from webmind.storage import migrate as m
    from webmind.storage.database import Database

    db = Database(f"sqlite:///{(tmp_path / 'l.db').as_posix()}")
    m.migrate(db)
    store = LeaseStore(db)
    lease = store.try_acquire("sync:default:x", 30)
    with db.session() as s:
        lease.assert_held(s)  # live and ours
    with db.write_engine.begin() as conn:
        conn.execute(
            update(SyncLease).where(SyncLease.name == "sync:default:x").values(expires_at=utcnow() - timedelta(1))
        )
    with db.session() as s, pytest.raises(LeaseLostError):
        lease.assert_held(s)  # expired, though nobody took it over and the heartbeat has not noticed
    assert lease.lost
    other = store.try_acquire("sync:default:x", 30)
    assert other is not None
    with db.session() as s:
        other.assert_held(s)
    with db.session() as s, pytest.raises(LeaseLostError):
        lease.assert_held(s)  # superseded by a newer generation
    with db.session() as s:
        assert s.execute(select(func.count()).select_from(SyncLease)).scalar() == 1
    db.dispose()


# ------------------------------------------------------------------------------------------ 6. shutdown


def test_application_shutdown_records_running_syncs_as_cancelled_and_releases_their_leases(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from webmind.api.app import create_app
    from webmind.storage.database import Database

    site = tmp_path / "site"
    site.mkdir()
    for i in range(12):
        (site / f"p{i}.md").write_text(f"# Page {i}\n\nPage number {i} about shutdown.\n", encoding="utf-8")
    db_url = f"sqlite:///{(tmp_path / 'data' / 'webmind.db').as_posix()}"
    cfg = config_from_dict(
        {
            "database": {"url": db_url},
            "object_store": {"path": str(tmp_path / "objects")},
            "llm": {"provider": "none"},
            "server": {"admin_api_key": "k" * 24},
            "sources": [
                {
                    "id": "docs",
                    "type": "filesystem",
                    "path": "./site",
                    "patterns": ["**/*.md"],
                    "access": {"visibility": "public"},
                }
            ],
        },
        base_dir=tmp_path,
    )
    real_fetch = FilesystemConnector.fetch

    async def slow_fetch(self, ref, previous=None):
        await asyncio.sleep(0.3)
        return await real_fetch(self, ref, previous)

    async def slow_close(self):  # cleanup that takes real time: shutdown must wait for it, not race it
        await asyncio.sleep(0.6)

    monkeypatch.setattr(FilesystemConnector, "fetch", slow_fetch)
    monkeypatch.setattr(FilesystemConnector, "aclose", slow_close)
    observer = Database(db_url)
    with TestClient(create_app(cfg)) as client:
        accepted = client.post("/v1/admin/sync", json={}, headers={"X-WebMind-Admin-Key": "k" * 24})
        assert accepted.status_code == 202
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:  # wait until the sync is really running and has committed something
            with observer.session() as s:
                if s.execute(select(func.count()).select_from(Resource)).scalar() >= 2:
                    break
            time.sleep(0.05)
    # the application is shut down: the background sync recorded its outcome and let go of the source
    with observer.session() as s:
        jobs = s.execute(select(SyncJob)).scalars().all()
        committed = s.execute(select(func.count()).select_from(Resource)).scalar()
        assert [j.status for j in jobs] == ["cancelled"] and jobs[0].finished_at is not None
        assert (jobs[0].stats or {}).get("checkpoint") is None
        assert 2 <= committed < 12  # work committed before the shutdown is kept; the rest was not started
        lease = s.execute(select(SyncLease)).scalars().one()
        assert lease.owner is None  # released immediately instead of locking the source until the TTL
    assert LeaseStore(observer).recover_abandoned_jobs() == 0  # nothing left "running" to recover
    observer.dispose()


def test_a_takeover_waits_for_an_in_flight_fenced_write_on_both_backends(backend):  # noqa: F811
    """The fence is atomic with the write: while a fenced write transaction is open, the lease cannot be taken over
    (PostgreSQL: the share-locked lease row; SQLite: the write lock), even after the lease's expiry time has passed."""
    import threading

    store = LeaseStore(backend.open())
    lease = store.try_acquire(NAME, 0.6)
    taken: list = []

    def take_over() -> None:
        time.sleep(0.9)  # after the lease expired
        taken.append(LeaseStore(backend.open()).try_acquire(NAME, 30))

    thief = threading.Thread(target=take_over)
    with store.db.write_session() as s:
        lease.assert_held(s)  # live at this moment...
        thief.start()
        time.sleep(1.6)  # ...and the write takes longer than the lease
        assert not taken  # the takeover is queued behind the write
    thief.join(30)
    assert taken and taken[0] is not None and taken[0].generation == lease.generation + 1
