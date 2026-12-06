"""The external example connector (examples/connector-sdk/helpdesk) proven end to end:

- in-process, through WebMind's real engine, ingestion pipeline and governance evaluator;
- installed as a wheel through the documented entry-point mechanism into an isolated directory and driven by the CLI.

Nothing in WebMind core knows about the example: it is loaded exactly like any third-party plugin."""

from __future__ import annotations

import importlib.util
import json
import logging
import os
import shutil
import subprocess  # noqa: S404
import sys
from pathlib import Path

import pytest
import yaml
from sqlalchemy import select
from tests.integration.test_integration_platform import active, cfg_dict, make, visible, who

from webmind.core import connector_registry
from webmind.core.config import config_from_dict
from webmind.core.errors import ConfigurationError
from webmind.ingestion.sync import checkpoint_of
from webmind.storage.models import Resource

ROOT = Path(__file__).resolve().parents[2]
EXAMPLE = ROOT / "examples/connector-sdk/helpdesk"


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


# The example is loaded from its own directory, the way an installed package would be (its package name is `webmind_helpdesk`).
sys.path.insert(0, str(EXAMPLE / "src"))
import webmind_helpdesk  # noqa: E402

provider_module = _load("helpdesk_example_provider", EXAMPLE / "tests/provider.py")
Provider, API_KEY, ticket = provider_module.Provider, provider_module.API_KEY, provider_module.ticket
(SPEC,) = webmind_helpdesk.connector_types()


@pytest.fixture
def helpdesk_type():
    connector_registry.register(SPEC)
    yield
    connector_registry.unregister("helpdesk")


@pytest.fixture
def provider():
    with Provider() as p:
        yield p


def source(provider, sid: str = "support", **kw) -> dict:
    return {
        "id": sid,
        "type": "helpdesk",
        "base_url": provider.url,
        "api_key": API_KEY,
        "allow_private_network": True,
        "backoff_seconds": 0.01,
        "max_retries": 2,
        **kw,
    }


def data_for(demo_dir, *sources: dict, tenants: bool = False) -> dict:
    data = cfg_dict(demo_dir, *sources)
    data["policy_model"] = 2
    if tenants:
        data["security"]["tenants"] = {"default": {}, "globex": {}}
    return data


# ------------------------------------------------------------------------------------------------ in-process


def test_the_example_declares_what_it_supports_and_validates_its_configuration(demo_dir, helpdesk_type):
    assert (SPEC.version, SPEC.sdk_api) == ("0.1.0", "1.0")
    caps = SPEC.capabilities
    assert (caps.deletions, caps.conditional_fetch, caps.incremental, caps.webhooks, caps.network) == (
        "full_listing", True, True, True, True,
    )  # fmt: skip
    for bad, match in [
        ({"base_url": "https://u:p@helpdesk.example.com"}, "credentials"),
        ({"base_url": "ftp://x"}, "http"),
        ({"queues": ["../etc"]}, "invalid queue"),
        ({"page_size": 0}, "page_size"),
        ({"unknown": 1}, "unknown"),
        ({"api_key": None}, "api_key"),
    ]:
        src = {"id": "s", "type": "helpdesk", "base_url": "https://h.example.com", "api_key": "k-123456", **bad}
        with pytest.raises(ConfigurationError, match=match):
            config_from_dict(cfg_dict(demo_dir, src), base_dir=demo_dir)
    acl = {"id": "s", "type": "helpdesk", "base_url": "https://h.example.com", "api_key": "k-123456", "acl": True}
    config_from_dict({**cfg_dict(demo_dir, acl), "policy_model": 2}, base_dir=demo_dir)
    with pytest.raises(ConfigurationError, match="policy_model: 2"):
        config_from_dict({**cfg_dict(demo_dir, acl), "policy_model": 1}, base_dir=demo_dir)


async def test_synchronization_and_governance_through_the_existing_engine(demo_dir, provider, helpdesk_type):
    provider.tickets[2]["watchers"] = ["alice"]  # T-3 (queue it) is visible to alice only
    src = source(
        provider,
        acl=True,
        access={"visibility": "restricted", "roles": ["admin"]},
        path_rules=[{"pattern": "^T-1$", "access": {"visibility": "public"}}],
    )
    data = data_for(demo_dir, src)
    data["security"]["policies"] = [
        {
            "id": "staff-read-their-queue",
            "effect": "allow",
            "subjects": {"roles": ["employee"]},
            "conditions": [{"attribute": "department", "op": "eq", "label": "queue"}],
            "resources": {"sources": ["support"]},
        }
    ]
    rt = await make(demo_dir, data, sync=False)
    try:
        (r1,) = await rt.sync("support")
        assert (r1.status, r1.mode, r1.new, r1.errors) == ("succeeded", "full", 7, 0), r1.error_samples
        res = active(rt, "support")
        assert set(res) == {f"T-{i}" for i in range(1, 8)}
        assert res["T-3"].native == {"acl": {"users": ["alice"]}, "labels": {"queue": "it"}}
        assert res["T-1"].public_url == "https://helpdesk.example.com/tickets/T-1"
        # G2/G3 + source rules + row ACL, all evaluated by the unchanged governance evaluator
        assert visible(rt, who(rt, "visitor")) == {"support:T-1"}  # path rule
        it_staff = visible(rt, who(rt, "bob", ["employee"], department="it"))
        assert it_staff == {"support:T-1", "support:T-5", "support:T-7"}  # queue it, minus T-3 (ACL: alice only)
        assert visible(rt, who(rt, "alice", ["employee"], department="it")) == it_staff | {"support:T-3"}
        assert visible(rt, who(rt, "hr", ["employee"], department="hr")) == {
            "support:T-1",
            "support:T-2",
            "support:T-4",
            "support:T-6",
        }
        assert "support:T-2" in visible(rt, who(rt, "root", ["admin"]))
        hits = await rt.retriever.search(who(rt, "bob", ["employee"], department="it"), "printer problem")
        assert {h.title for h in hits} <= {
            "Ticket 1: printer problem",
            "Ticket 5: printer problem",
            "Ticket 7: printer problem",
        }

        # unchanged -> nothing re-fetched; updated, new and deleted tickets are applied on a complete full listing
        (r2,) = await rt.sync("support")
        assert (r2.new, r2.changed, r2.deleted, r2.not_modified) == (0, 0, 0, 7)
        before = len(provider.requests)
        provider.tickets[0]["description"] = "Rewritten description."
        provider.tickets[0]["updated_at"] = "2026-03-20T10:00:00Z"
        provider.tickets.pop(6)  # T-7 deleted at the provider
        provider.tickets.append(ticket(8))
        (r3,) = await rt.sync("support")
        assert (r3.new, r3.changed, r3.deleted) == (1, 1, 1), (r3.new, r3.changed, r3.deleted, r3.error_samples)
        assert set(active(rt, "support")) == {"T-1", "T-2", "T-3", "T-4", "T-5", "T-6", "T-8"}
        assert active(rt, "support")["T-1"].id == res["T-1"].id  # stable resource identity
        assert len(provider.requests) > before

        # targeted (webhook-style) sync: one ticket is re-read; a ticket closed meanwhile is out of scope and removed
        provider.tickets[1]["status"] = "closed"
        (t,) = await rt.sync("support", uris=["T-2", "T-4"])
        assert (t.deleted, t.not_modified, t.errors) == (1, 0, 0) and "T-2" not in active(rt, "support")

        # operational status: health, mode and diagnostics from the connector, no credential anywhere
        status = rt.sync_status("default")["sources"][0]
        assert status["health"] == "ok" and isinstance(status["last_job"]["stats"]["diagnostics"], dict)
        assert API_KEY not in json.dumps(status, default=str)
    finally:
        await rt.close()


async def test_incremental_sync_checkpoints_and_failures(demo_dir, provider, helpdesk_type):
    src = source(provider, incremental=True, lookback_seconds=0, full_every=3)
    rt = await make(demo_dir, data_for(demo_dir, src), sync=False)
    try:
        (r1,) = await rt.sync("support")
        assert (r1.mode, r1.new) == ("full", 7)
        before = checkpoint_of(rt.db, rt.cfg.source("support"), "default")
        assert before["streams"]["tickets"]["value"].startswith("2026-03-07T10:00:00")

        provider.requests.clear()
        provider.tickets[2]["updated_at"] = "2026-03-09T10:00:00Z"
        provider.tickets[2]["description"] = "Edited after the checkpoint."
        provider.tickets.pop(0)  # deleted upstream: an incremental listing cannot know
        (r2,) = await rt.sync("support")
        # the checkpoint boundary is inclusive: T-7 (updated exactly at the checkpoint) is listed again but unchanged
        assert (r2.mode, r2.discovered, r2.changed, r2.not_modified, r2.deleted) == ("incremental", 2, 1, 1, 0), (
            r2.error_samples
        )
        assert any("updated_since=2026-03-07" in path for path, _ in provider.requests)
        assert len(active(rt, "support")) == 7  # nothing is deleted by an incremental listing

        # a failing provider: nothing deleted, checkpoint unchanged, the failure is categorized and credential-free
        good = checkpoint_of(rt.db, rt.cfg.source("support"), "default")
        with provider.down():
            (bad,) = await rt.sync("support")
        assert bad.status == "failed" and "[server_error]" in bad.error_samples[0] and bad.deleted == 0
        assert API_KEY not in json.dumps(bad.as_dict(), default=str)
        assert checkpoint_of(rt.db, rt.cfg.source("support"), "default") == good and len(active(rt, "support")) == 7
        health = rt.sync_status("default")["sources"][0]
        assert health["health"] == "failing" and bad.diagnostics["failures"] == {"server_error": 1}

        # the third sync of the cycle is a full listing and reconciles the deletion
        (r3,) = await rt.sync("support")
        assert r3.mode == "incremental"
        (r4,) = await rt.sync("support")
        assert (r4.mode, r4.deleted) == ("full", 1) and "T-1" not in active(rt, "support")
    finally:
        await rt.close()


async def test_scope_tenants_and_credentials(demo_dir, provider, helpdesk_type, caplog):
    caplog.set_level(logging.DEBUG)
    with Provider() as other:
        other.tickets = [ticket(1, subject="Globex only", description="Globex confidential plan.")]
        data = data_for(
            demo_dir,
            source(provider, queues=["hr"]),  # explicit scope: only the hr queue is ever listed or fetched
            source(other, sid="globex-support", tenant="globex"),
            tenants=True,
        )
        rt = await make(demo_dir, data, sync=True)
        try:
            assert set(active(rt, "support")) == {"T-2", "T-4", "T-6"}
            assert visible(rt, who(rt, "u")) == {"support:T-2", "support:T-4", "support:T-6"}
            assert visible(rt, who(rt, "u", tenant="globex")) == {"globex-support:T-1"}
            assert checkpoint_of(rt.db, rt.cfg.source("globex-support"), "default") is None
            with rt.db.session() as s:
                tenants = set(
                    s.execute(select(Resource.tenant_id).where(Resource.connector_id == "globex-support")).scalars()
                )
            assert tenants == {"globex"}
            assert all("Globex" not in (h.title or "") for h in await rt.retriever.search(who(rt, "u"), "Globex plan"))
            checks = await rt.check_source("support")
            assert all(c["ok"] for c in checks), checks
            shown = json.dumps(rt.cfg.model_dump(mode="json"), default=str)
            assert API_KEY not in shown and API_KEY not in caplog.text
            # an operator can purge one tenant's source without touching the other
            assert await rt.sync_engine.purge_source("globex", "globex-support") == 1
            assert len(active(rt, "support")) == 3
        finally:
            await rt.close()
    # the API key reached the provider only as the configured header, never in a URL
    assert all(API_KEY not in path for path, _ in provider.requests)
    assert all(h.get("x-api-key") == API_KEY for _, h in provider.requests)


# ------------------------------------------------------------------------------------------------ real installation


def run(*args: str, env: dict[str, str] | None = None, cwd: Path | None = None, timeout: int = 600):
    return subprocess.run(  # noqa: S603
        [sys.executable, *args], capture_output=True, text=True, cwd=cwd, timeout=timeout, check=False,
        env={**os.environ, **(env or {})},
    )  # fmt: skip


def build_wheel(project: Path, out: Path) -> Path:
    """Build a wheel through the documented `webmind connector package` command (needs the build backend)."""
    done = run("-m", "webmind.cli.main", "connector", "package", str(project), "--out", str(out))
    wheels = sorted(out.glob("*.whl"))
    if done.returncode != 0 or not wheels:
        pytest.skip(
            f"cannot build a wheel here (offline without hatchling?): {done.stderr[-300:] or done.stdout[-300:]}"
        )
    return wheels[0]


@pytest.fixture(scope="module")
def installed(tmp_path_factory):
    """The example, built into a wheel and installed with pip into an isolated directory (never into this venv)."""
    base = tmp_path_factory.mktemp("sdk-install")
    project = base / "project"
    shutil.copytree(
        EXAMPLE, project, ignore=shutil.ignore_patterns("__pycache__", "*.egg-info", "dist", ".pytest_cache")
    )
    wheel = build_wheel(project, base / "dist")
    site = base / "site"
    done = run("-m", "pip", "install", "--no-deps", "--no-index", "--target", str(site), str(wheel))
    assert done.returncode == 0, done.stderr[-500:]
    return {"site": site, "wheel": wheel, "base": base, "project": project}


def cli_env(installed, **extra: str) -> dict[str, str]:
    return {"PYTHONPATH": str(installed["site"]), **extra}


def test_installing_the_wheel_registers_the_connector_through_the_entry_point(installed):
    assert (installed["site"] / "webmind_helpdesk" / "connector.py").exists()
    # without the package on the path the type does not exist; with it, WebMind finds it with no other step
    assert "helpdesk" not in run("-m", "webmind.cli.main", "connector", "info").stdout
    done = run("-m", "webmind.cli.main", "connector", "info", "--json", env=cli_env(installed))
    info = {t["type"]: t for t in json.loads(done.stdout)["types"]}
    assert done.returncode == 0 and info["helpdesk"]["compat"] == "ok" and info["helpdesk"]["builtin"] is False
    assert info["helpdesk"]["version"] == "0.1.0" and "webmind-connector-helpdesk" in info["helpdesk"]["origin"]
    # operators can keep installed plugins from loading
    off = run("-m", "webmind.cli.main", "connector", "info", env=cli_env(installed, WEBMIND_CONNECTOR_PLUGINS="none"))
    assert not any(line.strip().startswith("helpdesk") for line in off.stdout.splitlines())
    assert "skipped     helpdesk" in off.stdout
    checked = run("-m", "webmind.cli.main", "connector", "check", "helpdesk", env=cli_env(installed))
    assert checked.returncode == 0 and "OK:" in checked.stdout


def test_the_installed_connector_synchronizes_through_the_cli(installed, provider, demo_dir):
    data = cfg_dict(demo_dir)
    data["policy_model"] = 2
    config = demo_dir / "webmind.yaml"
    config.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    entry = {
        "id": "support", "type": "helpdesk", "base_url": provider.url, "api_key": "${HELPDESK_API_KEY}",
        "allow_private_network": True, "backoff_seconds": 0.01, "incremental": True,
        "access": {"visibility": "restricted", "roles": ["employee"]},
    }  # fmt: skip
    (demo_dir / "helpdesk.yaml").write_text(yaml.safe_dump(entry), encoding="utf-8")
    env = cli_env(installed, HELPDESK_API_KEY=API_KEY, WEBMIND_JWT_SECRET="x" * 40)
    c = ["--config", str(config)]

    def webmind(*args: str):
        return run("-m", "webmind.cli.main", *args, *c, env=env, cwd=demo_dir)

    done = webmind("connectors", "add", "--from-file", str(demo_dir / "helpdesk.yaml"))
    assert done.returncode == 0, done.stderr
    assert API_KEY not in config.read_text(encoding="utf-8")  # the reference is stored, never the value
    assert webmind("connectors", "validate").returncode == 0
    inspected = webmind("connectors", "inspect", "--id", "support")
    assert inspected.returncode == 0 and API_KEY not in inspected.stdout and "(secret)" in inspected.stdout
    tested = webmind("connectors", "test", "--id", "support")
    assert tested.returncode == 0 and "reachable" in tested.stdout and API_KEY not in tested.stdout
    synced = webmind("sync", "--source", "support")
    assert synced.returncode == 0 and "new=7" in synced.stdout, synced.stdout + synced.stderr
    status = json.loads(webmind("connectors", "status", "--id", "support", "--json").stdout)[0]
    assert status["health"] == "ok" and status["resources"]["active"] == 7
    assert status["last_job"]["stats"]["diagnostics"]["pages"] == 3 and API_KEY not in json.dumps(status)
    again = webmind("sync", "--source", "support")
    assert "mode" not in again.stderr and again.returncode == 0
    status = json.loads(webmind("connectors", "status", "--id", "support", "--json").stdout)[0]
    assert status["last_job"]["mode"] == "incremental" and status["last_job"]["stats"]["diagnostics"]["tickets"] <= 1
    provider.fail = True
    broken = webmind("sync", "--source", "support")
    provider.fail = False
    assert broken.returncode == 1 and API_KEY not in broken.stdout + broken.stderr
    answer = webmind("ask", "printer problem", "--user", "e", "--role", "employee", "--json")
    assert answer.returncode == 0 and "printer" in answer.stdout.lower() and API_KEY not in answer.stdout
    removed = webmind("connectors", "remove", "--id", "support", "--purge")
    assert removed.returncode == 0


def test_an_incompatible_build_of_the_connector_is_refused_and_named(installed, demo_dir):
    """The same package, built for a newer SDK API, must not load silently; WebMind keeps working."""
    project = installed["base"] / "future"
    shutil.copytree(installed["project"], project)
    module = project / "src/webmind_helpdesk/connector.py"
    module.write_text(
        module.read_text(encoding="utf-8").replace('SDK_API = "1.0"', 'SDK_API = "2.0"'), encoding="utf-8"
    )
    refused_build = run(
        "-m", "webmind.cli.main", "connector", "package", str(project), "--out", str(installed["base"] / "d0")
    )
    assert refused_build.returncode == 1 and "supported majors" in refused_build.stderr  # the tooling will not build it
    out = installed["base"] / "dist2"  # a developer could still bypass the tooling: WebMind refuses it at load
    built = run("-m", "pip", "wheel", "--no-deps", "-w", str(out), str(project))
    if built.returncode != 0:
        pytest.skip(f"cannot build a wheel here (offline without hatchling?): {built.stderr[-200:]}")
    wheel = next(out.glob("*.whl"))
    site = installed["base"] / "site2"
    assert run("-m", "pip", "install", "--no-deps", "--no-index", "--target", str(site), str(wheel)).returncode == 0
    env = {"PYTHONPATH": str(site)}
    info = run("-m", "webmind.cli.main", "connector", "info", env=env)
    assert info.returncode == 1 and "NOT LOADED" in info.stdout and "supported majors" in info.stdout
    assert " helpdesk " not in info.stdout.split("NOT LOADED")[0]  # not registered
    types = run("-m", "webmind.cli.main", "connectors", "types", "--config", str(demo_dir / "none.yaml"), env=env)
    assert types.returncode == 0 and "rest" in types.stdout and "failed to load" in types.stderr
    data = cfg_dict(
        demo_dir, {"id": "s", "type": "helpdesk", "base_url": "https://h.example.com", "api_key": "k-123456"}
    )
    config = demo_dir / "webmind.yaml"
    config.write_text(yaml.safe_dump(data), encoding="utf-8")
    refused = run("-m", "webmind.cli.main", "connectors", "validate", "--config", str(config), env=env)
    assert refused.returncode != 0 and "failed to load" in refused.stdout + refused.stderr


# ------------------------------------------------------------------------------------------------ PostgreSQL

PG_URL = os.environ.get("WEBMIND_TEST_POSTGRES_URL")


@pytest.mark.postgres
@pytest.mark.skipif(not PG_URL, reason="WEBMIND_TEST_POSTGRES_URL not set")
async def test_the_example_synchronizes_into_a_postgresql_index(demo_dir, provider, helpdesk_type):
    import uuid

    from sqlalchemy import create_engine, text

    sid = f"support{uuid.uuid4().hex[:8]}"  # unique: the shared public tables may hold rows of earlier runs
    schema = f"sdk_{uuid.uuid4().hex[:10]}"
    admin = create_engine(PG_URL)
    with admin.begin() as c:
        c.execute(text(f'CREATE SCHEMA "{schema}"'))
        c.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
    provider.tickets[2]["watchers"] = ["alice"]
    data = data_for(demo_dir, source(provider, sid=sid, acl=True, incremental=True, lookback_seconds=0, full_every=2))
    sep = "&" if "?" in PG_URL else "?"
    data["database"]["url"] = f"{PG_URL}{sep}options=-csearch_path%3D{schema},public"
    rt = await make(demo_dir, data, sync=False)
    try:
        (r1,) = await rt.sync(sid)
        assert (r1.status, r1.mode, r1.new) == ("succeeded", "full", 7), r1.error_samples
        assert f"{sid}:T-3" not in visible(rt, who(rt, "bob")) and f"{sid}:T-3" in visible(rt, who(rt, "alice"))
        provider.tickets[0]["updated_at"] = "2026-03-30T00:00:00Z"
        provider.tickets[0]["description"] = "Edited on PostgreSQL."
        (r2,) = await rt.sync(sid)
        assert (r2.mode, r2.changed) == ("incremental", 1)
        provider.tickets.pop()
        (r3,) = await rt.sync(sid)
        assert (r3.mode, r3.deleted) == ("full", 1)
    finally:
        await rt.sync_engine.purge_source("default", sid)
        await rt.close()
        with admin.begin() as c:
            c.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        admin.dispose()
