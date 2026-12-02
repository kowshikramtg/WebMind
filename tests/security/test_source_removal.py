"""Removing a source from configuration must revoke access to everything it indexed.

Content stays on disk (an accidental or temporary removal is undone by re-adding the source, without a
re-sync), but it is unreachable through every retrieval path while the source is not configured.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from webmind.api.app import create_app
from webmind.core.config import config_from_dict
from webmind.core.errors import NotFoundError
from webmind.runtime import WebMindRuntime
from webmind.security.identity import issue_token
from webmind.storage.models import Resource

pytestmark = pytest.mark.security

SECRET = "source-removal-test-secret-" + "q" * 40
MARKER = "quokkafish"  # appears only in the removable source
QUERY = f"{MARKER} payroll ledger"


def _site(base: Path) -> None:
    for sub in ("payroll", "public"):
        (base / sub).mkdir(parents=True, exist_ok=True)
    (base / "payroll" / "ledger.md").write_text(
        f"# Payroll ledger\n\nThe {MARKER} payroll ledger lists every salary payment.\n", encoding="utf-8"
    )
    (base / "public" / "welcome.md").write_text("# Welcome\n\nPublic welcome page for visitors.\n", encoding="utf-8")


def _source(sid: str, folder: str, tenant: str | None = None) -> dict:
    src = {
        "id": sid,
        "type": "filesystem",
        "path": f"./{folder}",
        "patterns": ["**/*.md"],
        "base_url": f"https://{sid}.example.test",
        "access": {"visibility": "public"},
    }
    if tenant:
        src["tenant"] = tenant
    return src


def _cfg(base: Path, sources: list[dict]):
    return config_from_dict(
        {
            "database": {"url": "sqlite:///./data/webmind.db"},
            "object_store": {"path": "./data/objects"},
            "llm": {"provider": "none"},
            "server": {"rate_limit_per_minute": 0},
            "security": {
                "authentication": {
                    "mode": "host_application",
                    "allow_anonymous": True,
                    "anonymous_roles": ["public"],
                    "jwt": {"algorithms": ["HS256"], "secret": SECRET},
                },
                "roles": {
                    "public": {"capabilities": ["chat", "search", "navigate", "documents:read"]},
                    "admin": {"inherits": ["public"], "capabilities": ["records:read", "sync:status"]},
                },
            },
            "sources": sources,
        },
        base_dir=base,
    )


BOTH = [_source("payroll", "payroll"), _source("public", "public")]
PUBLIC_ONLY = [_source("public", "public")]


async def _indexed(base: Path, sources=BOTH) -> None:
    _site(base)
    rt = WebMindRuntime(_cfg(base, sources), llm=False, reranker=False)
    await rt.initialize()
    await rt.sync()
    await rt.close()


async def _sees(rt: WebMindRuntime, principal, query: str = QUERY) -> bool:
    hits = await rt.retriever.search(principal, query)
    return any(MARKER in h.text for h in hits)


def _ledger_id(rt: WebMindRuntime) -> str:
    with rt.db.session() as s:
        return s.query(Resource.id).filter(Resource.uri == "ledger.md").scalar()


async def test_removed_source_is_unreachable_on_every_retrieval_path_after_restart(tmp_path):
    await _indexed(tmp_path)
    rt = WebMindRuntime(_cfg(tmp_path, PUBLIC_ONLY), llm=False, reranker=False)  # restart, source removed
    admin = issue_token(SECRET, user_id="a1", roles=["admin"])
    question = f"What is in the {QUERY}?"
    with TestClient(create_app(runtime=rt)) as client:
        ledger = _ledger_id(rt)
        for tok in (None, admin):  # removal applies to everyone, including the most privileged role
            h = {"Authorization": f"Bearer {tok}"} if tok else {}
            bodies = {
                "search": client.post("/v1/search", json={"query": QUERY}, headers=h).text,
                "chat": client.post("/v1/chat", json={"message": question}, headers=h).text,
                "stream": client.post("/v1/chat/stream", json={"message": question}, headers=h).text,
                "navigate": client.post("/v1/chat", json={"message": "Where is the payroll ledger?"}, headers=h).text,
                "resources": json.dumps(client.get("/v1/resources", headers=h).json()),
            }
            # Tool traces echo the caller's own question; only returned content counts.
            leaks = [k for k, v in bodies.items() if MARKER in v.replace(question, "").replace(QUERY, "")]
            leaks += [k for k, v in bodies.items() if "ledger.md" in v or "payroll.example.test" in v]
            assert leaks == [], f"removed source still reachable via {leaks} (token={'admin' if tok else 'anon'})"
        for p in (
            rt.identity.anonymous(),
            rt.policy.build_principal(tenant_id="default", user_id="a1", roles=["admin"], authenticated=True),
        ):
            with pytest.raises(NotFoundError):
                rt.resource_chunks(p, ledger)
        # The remaining source is unaffected.
        r = client.post("/v1/search", json={"query": "welcome page visitors"}).json()["results"]
        assert any("public.example.test" in (x["url"] or "") for x in r)


async def test_readding_the_source_restores_access_without_resync(tmp_path):
    await _indexed(tmp_path)
    rt = WebMindRuntime(_cfg(tmp_path, PUBLIC_ONLY), llm=False, reranker=False)
    await rt.initialize()
    assert not await _sees(rt, rt.identity.anonymous())
    with rt.db.session() as s:  # nothing was deleted: removal is reversible
        assert s.query(Resource.status).filter(Resource.uri == "ledger.md").scalar() == "active"
    await rt.close()

    rt = WebMindRuntime(_cfg(tmp_path, BOTH), llm=False, reranker=False)
    await rt.initialize()  # no sync
    try:
        assert await _sees(rt, rt.identity.anonymous())
    finally:
        await rt.close()


async def test_removal_via_sync_does_not_resurface_content(tmp_path):
    """Syncing the remaining sources after a removal never brings the removed source back."""
    await _indexed(tmp_path)
    rt = WebMindRuntime(_cfg(tmp_path, PUBLIC_ONLY), llm=False, reranker=False)
    await rt.initialize()
    try:
        await rt.sync()
        assert not await _sees(rt, rt.identity.anonymous())
    finally:
        await rt.close()


async def test_source_moved_to_another_tenant_is_not_reachable_from_the_old_tenant(tmp_path):
    await _indexed(tmp_path)  # payroll indexed under tenant "default"
    moved = [_source("payroll", "payroll", tenant="acme"), _source("public", "public")]
    rt = WebMindRuntime(_cfg(tmp_path, moved), llm=False, reranker=False)
    await rt.initialize()
    try:
        assert not await _sees(rt, rt.identity.anonymous())  # old tenant: hidden
        acme_anon = rt.policy.build_principal(tenant_id="acme", user_id=None, roles=["public"], authenticated=False)
        assert not await _sees(rt, acme_anon)  # new tenant: never sees another tenant's index
    finally:
        await rt.close()


async def test_startup_warns_about_indexed_content_of_unconfigured_sources(tmp_path, caplog):
    await _indexed(tmp_path)
    rt = WebMindRuntime(_cfg(tmp_path, PUBLIC_ONLY), llm=False, reranker=False)
    with caplog.at_level(logging.WARNING, logger="webmind"):
        await rt.initialize()
    await rt.close()
    msgs = [r.getMessage() for r in caplog.records if "payroll" in r.getMessage()]
    assert msgs and "hidden" in msgs[0]
