"""Access overview: who can reach what, per tenant, from the live authorization engine.

Composes ``policy_tools.show`` (roles, rules, statements), the identity-provider configuration (never keys or
secrets) and, per persona, the resources and datasets that ``retriever.accessible_resource_ids`` /
``datasets.accessible`` report: the same re-authorization primitives answers and history use, so this view cannot
disagree with what a user actually gets. Reads only.
"""

from __future__ import annotations

from collections import Counter
from typing import TYPE_CHECKING, Any

from sqlalchemy import select

from webmind.security.policy_tools import default_personas, principal_for, show
from webmind.storage.models import Resource

if TYPE_CHECKING:
    from webmind.runtime import WebMindRuntime


def _providers(rt: WebMindRuntime, tenant: str) -> list[dict[str, Any]]:
    out = []
    for t, idp in rt.cfg.identity_providers():
        if t != tenant:
            continue
        out.append(
            {
                "id": idp.id,
                "issuer": idp.issuer,
                "audiences": idp.audiences,
                "algorithms": list(idp.algorithms),
                "keys": "jwks_url" if idp.jwks_url else "jwks_file",
                "max_token_lifetime_seconds": idp.max_token_lifetime_seconds,
            }
        )
    return out


def overview(rt: WebMindRuntime, tenant: str | None = None) -> dict[str, Any]:
    """Per tenant: roles with capabilities, identity providers, and what each role-persona can read."""
    cfg = rt.cfg
    tenants = [tenant] if tenant else sorted(cfg.known_tenants())
    result: dict[str, Any] = {
        "policy_model": cfg.policy_model,
        "authentication": {
            "allow_anonymous": cfg.security.authentication.allow_anonymous,
        },
        "tenants": {},
    }
    for t in tenants:
        policy = show(cfg, rt, t if (cfg.tenant_mode or tenant) else None)
        with rt.db.session() as s:
            rows = s.execute(select(Resource.id, Resource.connector_id).where(Resource.tenant_id == t)).all()
        by_source = {rid: sid for rid, sid in rows}
        totals = Counter(by_source.values())
        personas = []
        for persona in default_personas(cfg, t if (cfg.tenant_mode or tenant) else None):
            if persona.tenant not in (None, t):
                continue
            principal = principal_for(rt, persona)
            if principal.tenant_id != t:
                continue
            readable = Counter(by_source[r] for r in rt.retriever.accessible_resource_ids(principal) if r in by_source)
            personas.append(
                {
                    "persona": persona.name,
                    "capabilities": sorted(
                        rt.policy.capabilities_for(list(principal.roles), t if cfg.tenant_mode else None)
                    )
                    if principal.roles
                    else [],
                    "sources": {
                        sid: {"readable": readable.get(sid, 0), "total": n} for sid, n in sorted(totals.items())
                    },
                    "datasets": sorted(d.id for d in rt.datasets.accessible(principal) if cfg.tenant_of(d) == t),
                }
            )
        result["tenants"][t] = {
            "roles": policy.get("roles", {}),
            "identity_providers": _providers(rt, t),
            "sources": sorted(totals) or sorted(s.id for s in cfg.sources if cfg.tenant_of(s) == t),
            "personas": personas,
            "statements": len(policy.get("statements", [])),
            "host_authorization": policy.get("host_authorization") is not None,
        }
    return result
