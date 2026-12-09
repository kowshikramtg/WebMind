"""Access overview and explain: computed by the live engine, admin-only, no secrets."""

from __future__ import annotations

import json

from fastapi.testclient import TestClient

from webmind import access
from webmind.api.app import create_app

KEY = {"X-WebMind-Admin-Key": "admin-key-for-tests-0123456789"}


async def test_the_overview_matches_what_each_role_can_actually_read(runtime):
    out = access.overview(runtime)
    (tenant,) = out["tenants"]
    info = out["tenants"][tenant]
    personas = {p["persona"]: p for p in info["personas"]}
    anon = personas["anonymous"]["sources"]
    staff = personas["role:employee"]["sources"]
    assert sum(v["readable"] for v in staff.values()) > sum(v["readable"] for v in anon.values())
    assert all(v["readable"] <= v["total"] for v in staff.values())
    # the count is the engine's own answer, not a separate computation
    p = runtime.policy.build_principal(tenant_id=tenant, user_id="x", roles=["employee"], authenticated=True)
    assert sum(v["readable"] for v in staff.values()) == len(runtime.retriever.accessible_resource_ids(p))
    assert "employee" in info["roles"] and info["roles"]["employee"]["capabilities"]


async def test_the_overview_exposes_no_secrets_or_document_text(runtime):
    blob = json.dumps(access.overview(runtime), default=str)
    assert "admin-key-for-tests" not in blob and "26 days" not in blob


def test_endpoints_require_the_admin_key(demo_config):
    with TestClient(create_app(demo_config)) as c:
        assert c.get("/v1/admin/access").status_code == 401
        assert c.post("/v1/admin/access/explain", json={"resource": "x", "anonymous": True}).status_code == 401
        assert c.get("/v1/admin/access", headers={"X-WebMind-Admin-Key": "wrong"}).status_code == 401


def test_access_endpoint_and_tenant_filter(demo_config):
    with TestClient(create_app(demo_config)) as c:
        body = c.get("/v1/admin/access", headers=KEY).json()
        assert body["tenants"] and body["policy_model"]
        assert c.get("/v1/admin/access?tenant=nope", headers=KEY).status_code == 404


def test_explain_endpoint_says_why_and_validates_input(demo_config):
    with TestClient(create_app(demo_config)) as c:
        uri = "https://example.test/internal/staff-handbook.html"
        r = c.post("/v1/admin/access/explain", headers=KEY, json={"anonymous": True, "resource": uri})
        assert r.status_code == 200 and r.json()["decision"] in ("ALLOW", "DENY")
        assert c.post("/v1/admin/access/explain", headers=KEY, json={"anonymous": True}).status_code == 422
        assert c.post("/v1/admin/access/explain", headers=KEY, json={"resource": uri}).status_code == 422  # no user
