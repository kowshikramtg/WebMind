"""P0-3: access-policy changes must reach already-indexed content without a content change.

Regression for SECURITY_REVIEW S12: a file indexed as public, then restricted by configuration,
stayed retrievable by anonymous users after a re-sync until its content changed.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from webmind.api.app import create_app
from webmind.core.config import config_from_dict
from webmind.core.errors import NotFoundError
from webmind.ingestion.sync import SyncEngine
from webmind.runtime import WebMindRuntime
from webmind.security.identity import issue_token
from webmind.storage.models import Chunk, Resource

pytestmark = pytest.mark.security

SECRET = "policy-refresh-test-secret-" + "y" * 40
MARKER = "zebracorn"  # appears only in the protected file
QUERY = f"{MARKER} salary bands"


def _site(base: Path) -> None:
    (base / "site").mkdir(exist_ok=True)
    (base / "site" / "salaries.md").write_text(
        f"# Salary bands\n\nConfidential {MARKER} salary bands for every grade.\n", encoding="utf-8"
    )
    (base / "site" / "welcome.md").write_text("# Welcome\n\nPublic welcome page for visitors.\n", encoding="utf-8")


def _cfg(
    base: Path, *, restricted: bool, partner: bool = False, partner_restricted: bool = False, patterns=("**/*.md",)
):
    def rules(on: bool) -> list:
        return [{"pattern": "^salaries", "access": {"visibility": "restricted", "roles": ["hr"]}}] if on else []

    sources = [
        {
            "id": "docs",
            "type": "filesystem",
            "path": "./site",
            "patterns": list(patterns),
            "base_url": "https://example.test",
            "access": {"visibility": "public"},
            "path_rules": rules(restricted),
        }
    ]
    if partner:  # same files, another tenant
        sources.append(
            {
                "id": "partner-docs",
                "type": "filesystem",
                "tenant": "partner",
                "path": "./site",
                "patterns": ["**/*.md"],
                "base_url": "https://partner.test",
                "access": {"visibility": "public"},
                "path_rules": rules(partner_restricted),
            }
        )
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
                    "staff": {"inherits": ["public"]},
                    "hr": {"inherits": ["public"]},
                },
            },
            "sources": sources,
        },
        base_dir=base,
    )


async def _runtime(base: Path, **kw) -> WebMindRuntime:
    rt = WebMindRuntime(_cfg(base, **kw), llm=False, reranker=False)
    await rt.initialize()
    return rt


def _who(rt: WebMindRuntime, roles: list[str] | None, tenant: str | None = None):
    if roles is None:
        return rt.identity.anonymous()
    return rt.policy.build_principal(
        tenant_id=tenant or rt.cfg.app.default_tenant, user_id="u1", roles=roles, authenticated=True
    )


async def _sees_salaries(rt: WebMindRuntime, principal) -> bool:
    hits = await rt.retriever.search(principal, QUERY)
    return any("salaries" in (h.url or "") for h in hits)


def _salaries_id(rt: WebMindRuntime, tenant: str = "default") -> str:
    with rt.db.session() as s:
        return s.query(Resource.id).filter(Resource.uri == "salaries.md", Resource.tenant_id == tenant).scalar()


# --------------------------------------------------------------------------- tests


async def test_public_to_restricted_applies_on_resync_without_content_change(tmp_path):
    _site(tmp_path)
    rt = await _runtime(tmp_path, restricted=False)
    await rt.sync()
    assert await _sees_salaries(rt, _who(rt, None))
    with rt.db.session() as s:
        chunks_before = sorted(s.query(Chunk.id).filter(Chunk.resource_id == _salaries_id(rt)).all())
    await rt.close()

    rt = await _runtime(tmp_path, restricted=True)
    try:
        (report,) = await rt.sync()
        # Nothing was re-fetched as changed or re-indexed just to update permissions.
        assert report.not_modified == 2 and report.new == report.changed == report.unchanged == 0
        with rt.db.session() as s:
            assert sorted(s.query(Chunk.id).filter(Chunk.resource_id == _salaries_id(rt)).all()) == chunks_before
        assert not await _sees_salaries(rt, _who(rt, None))
        assert not await _sees_salaries(rt, _who(rt, ["staff"]))
        assert await _sees_salaries(rt, _who(rt, ["hr"]))
    finally:
        await rt.close()


async def test_not_modified_sync_path_refreshes_access_on_its_own(tmp_path, monkeypatch):
    """The per-resource refresh on the not-modified path works even without the startup pass."""
    _site(tmp_path)
    rt = await _runtime(tmp_path, restricted=False)
    await rt.sync()
    await rt.close()

    monkeypatch.setattr(SyncEngine, "ensure_access_current", lambda self, sources=None: {})
    rt = await _runtime(tmp_path, restricted=True)
    try:
        (report,) = await rt.sync()
        assert report.not_modified == 2
        assert not await _sees_salaries(rt, _who(rt, None))
        assert await _sees_salaries(rt, _who(rt, ["hr"]))
    finally:
        await rt.close()


async def test_restricted_to_public_applies_after_restart_without_sync(tmp_path):
    _site(tmp_path)
    rt = await _runtime(tmp_path, restricted=True)
    await rt.sync()
    assert not await _sees_salaries(rt, _who(rt, None))
    await rt.close()

    rt = await _runtime(tmp_path, restricted=False)  # restart only; no sync
    try:
        assert await _sees_salaries(rt, _who(rt, None))
        assert await _sees_salaries(rt, _who(rt, ["staff"]))
    finally:
        await rt.close()


async def test_public_to_restricted_after_restart_without_sync_on_every_retrieval_path(tmp_path):
    _site(tmp_path)
    rt = await _runtime(tmp_path, restricted=False)
    await rt.sync()
    await rt.close()

    rt = WebMindRuntime(_cfg(tmp_path, restricted=True), llm=False, reranker=False)  # restart only; no sync
    staff = issue_token(SECRET, user_id="s1", roles=["staff"])
    hr = issue_token(SECRET, user_id="h1", roles=["hr"])
    with TestClient(create_app(runtime=rt)) as client:
        res_id = _salaries_id(rt)

        question = f"What are the {QUERY}?"

        def leaks(tok: str | None) -> list[str]:
            h = {"Authorization": f"Bearer {tok}"} if tok else {}
            bodies = {
                "search": client.post("/v1/search", json={"query": QUERY}, headers=h).text,
                "chat": client.post("/v1/chat", json={"message": question}, headers=h).text,
                "stream": client.post("/v1/chat/stream", json={"message": question}, headers=h).text,
                "navigate": client.post(
                    "/v1/chat", json={"message": "Where is the salary bands page?"}, headers=h
                ).text,
                "resources": json.dumps(client.get("/v1/resources", headers=h).json()),
            }
            # Tool traces echo the caller's own question (which contains the marker); only content counts.
            bodies = {k: v.replace(question, "").replace(QUERY, "") for k, v in bodies.items()}
            return [name for name, body in bodies.items() if MARKER in body or "salaries" in body]

        assert leaks(None) == []
        assert leaks(staff) == []
        for p in (_who(rt, None), _who(rt, ["staff"])):
            with pytest.raises(NotFoundError):
                rt.resource_chunks(p, res_id)
        # Authorized users keep access: the fix does not over-restrict.
        assert set(leaks(hr)) >= {"search", "chat", "resources"}
        assert rt.resource_chunks(_who(rt, ["hr"]), res_id)


async def test_unchanged_policy_is_detected_by_hash_and_skips_the_refresh(tmp_path, monkeypatch):
    _site(tmp_path)
    rt = await _runtime(tmp_path, restricted=True)
    await rt.sync()
    await rt.close()

    def boom(self, source):  # noqa: ANN001
        raise AssertionError("refresh_access must not run when the access policy is unchanged")

    monkeypatch.setattr(SyncEngine, "refresh_access", boom)
    rt = await _runtime(tmp_path, restricted=True)  # same policy: restart + sync
    try:
        await rt.sync()
        assert not await _sees_salaries(rt, _who(rt, None))
    finally:
        await rt.close()


async def test_unchanged_content_with_unrelated_config_change_keeps_access(tmp_path):
    """Editing a non-access setting of the source neither triggers a refresh nor loosens a restriction."""
    _site(tmp_path)
    rt = await _runtime(tmp_path, restricted=True)
    await rt.sync()
    await rt.close()
    rt = WebMindRuntime(_cfg(tmp_path, restricted=True, patterns=("**/*.md", "**/*.txt")), llm=False, reranker=False)
    try:
        assert rt.sync_engine.ensure_access_current() == {}  # access fingerprint unchanged: nothing to do
        await rt.initialize()
        await rt.sync()
        assert not await _sees_salaries(rt, _who(rt, None))
        assert await _sees_salaries(rt, _who(rt, ["hr"]))
    finally:
        await rt.close()


async def test_policy_refresh_is_scoped_to_its_tenant_and_source(tmp_path):
    _site(tmp_path)
    rt = await _runtime(tmp_path, restricted=False, partner=True, partner_restricted=False)
    await rt.sync()
    await rt.close()

    # Restrict only the partner tenant's copy, by restart (no sync).
    rt = await _runtime(tmp_path, restricted=False, partner=True, partner_restricted=True)
    try:
        partner_anon = rt.policy.build_principal(
            tenant_id="partner", user_id=None, roles=["public"], authenticated=False
        )
        default_anon = rt.identity.anonymous()
        assert not await _sees_salaries(rt, partner_anon)  # partner policy applied
        assert await _sees_salaries(rt, default_anon)  # default tenant untouched
        assert await _sees_salaries(rt, _who(rt, ["hr"], tenant="partner"))
        # Tenant isolation is unchanged: default-tenant results never include partner resources.
        hits = await rt.retriever.search(default_anon, QUERY)
        assert hits and all("partner.test" not in (h.url or "") for h in hits)
        with rt.db.session() as s:
            rows = s.query(Resource.tenant_id, Resource.access).filter(Resource.uri == "salaries.md").all()
        access = dict(rows)
        assert access["default"]["visibility"] == "public"
        assert access["partner"] == {"visibility": "restricted", "roles": ["hr"], "attributes": {}}
    finally:
        await rt.close()
