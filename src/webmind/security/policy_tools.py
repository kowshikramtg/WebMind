"""Policy management for ``webmind policy show | validate | simulate | diff``.

Every decision here comes from the live functions (``Retriever.resource_decision``, ``DatasetRegistry``'s
``authorize`` / ``column_decision``); nothing re-implements a rule. ``diff`` is read-only: it evaluates both
configurations against the indexed resources without initializing (and so without writing through) the
candidate runtime. Host callbacks are not called by ``diff`` (their answers depend on the host).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from sqlalchemy import and_, select

from webmind.core.config import WebMindConfig
from webmind.core.errors import AuthorizationError, QueryValidationError
from webmind.core.types import Principal
from webmind.ingestion.sync import access_rule_for
from webmind.storage.models import Resource

if TYPE_CHECKING:
    from webmind.runtime import WebMindRuntime

DATASET_ACTIONS = ("records:read", "analytics")


@dataclass(frozen=True)
class Persona:
    name: str
    user: str | None
    roles: tuple[str, ...]
    attributes: dict[str, Any]
    tenant: str | None = None


def default_personas(cfg: WebMindConfig) -> list[Persona]:
    """Anonymous plus one signed-in persona per configured role (no attributes)."""
    out = [Persona("anonymous", None, (), {})]
    out += [Persona(f"role:{r}", f"persona-{r}", (r,), {}) for r in sorted(cfg.security.roles)]
    return out


def principal_for(rt: WebMindRuntime, persona: Persona) -> Principal:
    if persona.user is None:
        return rt.identity.anonymous()
    return rt.policy.build_principal(
        tenant_id=persona.tenant or rt.cfg.app.default_tenant,
        user_id=persona.user,
        roles=persona.roles,
        attributes=persona.attributes,
        authenticated=True,
    )


def decisions(rt: WebMindRuntime, p: Principal, *, resources: list[Any] | None = None) -> dict[str, tuple[bool, str]]:
    """Every document, dataset (per action) and field decision for ``p`` under ``rt``'s configuration.
    Documents use the rule ``rt``'s configuration assigns (what a model 1 server stores at start-up)."""
    out: dict[str, tuple[bool, str]] = {}
    configured = {s.id: s for s in rt.cfg.sources if rt.cfg.tenant_of(s) == p.tenant_id}
    for r in resources if resources is not None else _resources(rt, p.tenant_id):
        source = configured.get(r.connector_id)
        access = access_rule_for(source, r.uri, r.public_url)[0] if source is not None else r.access
        d = rt.retriever.resource_decision(
            p,
            tenant_id=r.tenant_id,
            source_id=r.connector_id,
            status=r.status,
            access=access,
            uri=r.uri,
            public_url=r.public_url,
            native=r.native,
        )
        cap = p.has_capability("documents:read")
        out[f"document {r.connector_id}:{r.uri}"] = (
            cap and d.allowed,
            d.reason if cap else "missing capability 'documents:read'",
        )
    for ds in rt.cfg.datasets:
        if rt.cfg.tenant_of(ds) != p.tenant_id:
            continue
        for action in DATASET_ACTIONS:
            try:
                rt.datasets.authorize(p, ds, action, host=False)  # policy only: diff never calls the host
                out[f"dataset {ds.id} [{action}]"] = (True, "allowed")
            except AuthorizationError as exc:
                out[f"dataset {ds.id} [{action}]"] = (False, str(exc))
                continue
            # Row scope a query of this kind gets (the live _scope): a change here is a change in what is visible.
            raw = action == "records:read"
            conds, notes = rt.datasets._scope(ds, rt.datasets._table(ds), p, None, None, used=[], raw=raw)
            sql = (
                str(
                    and_(*conds).compile(
                        dialect=rt.datasets._engine(ds).dialect, compile_kwargs={"literal_binds": True}
                    )
                )
                if conds
                else "all rows"
            )
            out[f"rows {ds.id} [{action}]"] = (True, sql)
        for col in ds.columns:
            d = rt.datasets.column_decision(p, ds, col.name)
            out[f"field {ds.id}.{col.name}"] = (bool(d), d.reason)
    return out


def _resources(rt: WebMindRuntime, tenant_id: str) -> list[Any]:
    with rt.db.session() as s:
        return list(
            s.execute(
                select(Resource).where(Resource.tenant_id == tenant_id).order_by(Resource.connector_id, Resource.uri)
            ).scalars()
        )


@dataclass
class DiffRow:
    persona: str
    target: str
    before: bool
    after: bool
    before_reason: str
    after_reason: str


def diff(current: WebMindRuntime, candidate: WebMindRuntime, personas: list[Persona]) -> list[DiffRow]:
    rows: list[DiffRow] = []
    for persona in personas:
        a_p, b_p = principal_for(current, persona), principal_for(candidate, persona)
        resources = _resources(current, a_p.tenant_id)
        a = decisions(current, a_p, resources=resources)
        b = decisions(candidate, b_p, resources=resources)
        for key in sorted(set(a) | set(b)):
            before, after = a.get(key, (False, "not present")), b.get(key, (False, "not present"))
            scope_changed = key.startswith("rows ") and before[1] != after[1]
            if before[0] != after[0] or scope_changed:
                rows.append(DiffRow(persona.name, key, before[0], after[0], before[1], after[1]))
    return rows


def show(cfg: WebMindConfig, rt: WebMindRuntime) -> dict[str, Any]:
    roles = {
        name: {
            "inherits": rc.inherits,
            "inherited_roles": sorted(rt.policy.role_closure([name]) - {name}),
            "capabilities": sorted(rt.policy.capabilities_for([name])),
        }
        for name, rc in sorted(cfg.security.roles.items())
    }
    rules: list[dict[str, Any]] = []
    for s in cfg.sources:
        rules.append({"source": s.id, "tenant": cfg.tenant_of(s), "default": s.access.model_dump()})
        for i, pr in enumerate(s.path_rules):
            rules.append({"source": s.id, "path_rule": i, "pattern": pr.pattern, "access": pr.access.model_dump()})
    for d in cfg.datasets:
        rules.append({"dataset": d.id, "tenant": cfg.tenant_of(d), "access": d.access.model_dump()})
        for c in d.columns:
            if c.access is not None:
                rules.append({"dataset": d.id, "field": c.name, "access": c.access.model_dump()})
    ha = cfg.security.host_authorization
    return {
        "policy_model": cfg.policy_model,
        "roles": roles,
        "rules": rules,
        "statements": [st.model_dump(mode="json", by_alias=True, exclude_none=True) for st in cfg.security.policies],
        "host_authorization": None
        if ha is None
        else {"url": ha.url, "timeout_ms": ha.timeout_ms, "sources": ha.sources, "datasets": ha.datasets},
    }


def parse_personas(data: Any) -> list[Persona]:
    if not isinstance(data, list):
        raise QueryValidationError("a personas file holds a YAML list of {name, user, roles, attributes, tenant}")
    out = []
    for i, item in enumerate(data):
        if not isinstance(item, dict) or "name" not in item:
            raise QueryValidationError(f"persona #{i}: needs at least a name")
        out.append(
            Persona(
                str(item["name"]),
                None if item.get("anonymous") else str(item.get("user") or item["name"]),
                tuple(item.get("roles") or ()),
                dict(item.get("attributes") or {}),
                item.get("tenant"),
            )
        )
    return out
