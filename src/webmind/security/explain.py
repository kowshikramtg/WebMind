"""``webmind policy explain``: why the live authorization path allows or denies an access.

This module makes no access decision of its own. Every verdict comes from the functions the API uses:

- identity: ``IdentityVerifier.verify`` (tokens), ``anonymous()``, ``PolicyEngine.build_principal``
- capabilities: ``Principal.has_capability`` (``PolicyEngine.capabilities_for`` / ``role_closure``)
- documents: ``Retriever.resource_decision`` (shared by search, chat, navigation, listing, direct reads)
- datasets: ``DatasetRegistry.authorize`` / ``column_allowed`` / ``_scope`` (the row filters of a query)
- where a document's rule came from: ``access_rule_for`` (the indexing-time rule resolver)

Tenant isolation: lookups are restricted to the principal's tenant. A resource or dataset that exists only
in another tenant is reported exactly like one that does not exist, and no rule of another tenant is shown.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import TYPE_CHECKING, Any

from sqlalchemy import and_, or_, select

from webmind.core.errors import AuthenticationError, AuthorizationError, QueryValidationError
from webmind.core.types import Principal
from webmind.ingestion.sync import access_rule_for
from webmind.intelligence.analytics import RecordQuery
from webmind.security.identity import _TENANT_RE
from webmind.storage.models import Resource

if TYPE_CHECKING:
    from webmind.runtime import WebMindRuntime

DOCUMENT_ACTIONS = ("documents:read", "search", "navigate", "chat")
DATASET_ACTIONS = ("records:read", "analytics", "export")


@dataclass
class Step:
    check: str
    passed: bool
    detail: str


@dataclass
class Explanation:
    decision: str  # "ALLOW" | "DENY"
    reason: str
    principal: dict[str, Any]
    target: dict[str, Any]
    steps: list[Step] = field(default_factory=list)
    rule: dict[str, Any] | None = None
    row_scope: list[str] = field(default_factory=list)
    row_sql: str | None = None
    notes: list[str] = field(default_factory=list)

    @property
    def allowed(self) -> bool:
        return self.decision == "ALLOW"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def render(self) -> str:
        p = self.principal
        who = (
            f"{p['user_id']} (tenant {p['tenant_id']})"
            if p["authenticated"]
            else f"anonymous visitor (tenant {p['tenant_id']})"
        )
        lines = [f"Decision: {self.decision}", f"Reason:   {self.reason}", "", f"Principal: {who}"]
        lines.append(f"  roles:              {', '.join(p['roles']) or '(none)'}")
        lines.append(f"  inherited roles:    {', '.join(p['inherited_roles']) or '(none)'}")
        if p["unknown_roles"]:
            lines.append(f"  unknown roles:      {', '.join(p['unknown_roles'])} (not configured; ignored)")
        lines.append(f"  capabilities:       {', '.join(p['capabilities']) or '(none)'}")
        lines.append(f"  attributes:         {p['attributes'] or '(none)'}")
        lines += ["", "Target: " + ", ".join(f"{k}={v}" for k, v in self.target.items() if v is not None), ""]
        lines.append("Checks (in the order the live API applies them):")
        for s in self.steps:
            lines.append(f"  [{'pass' if s.passed else 'FAIL'}] {s.check}: {s.detail}")
        if self.rule is not None:
            lines += ["", f"Applicable rule: {self.rule}"]
        if self.row_scope or self.row_sql:
            lines += ["", "Row scope (filters every query of this kind adds):"]
            lines += [f"  - {n}" for n in self.row_scope]
            if self.row_sql:
                lines.append(f"  SQL: {self.row_sql}")
        for n in self.notes:
            lines.append(f"Note: {n}")
        return "\n".join(lines)


# ----------------------------------------------------------------------------- principals


def principal_from_args(
    rt: WebMindRuntime,
    *,
    token: str | None = None,
    anonymous: bool = False,
    tenant: str | None = None,
    user: str | None = None,
    roles: list[str] | None = None,
    attributes: dict[str, Any] | None = None,
) -> Principal:
    """The principal the live API would derive. Tokens go through the real verifier; explicit claims are
    treated exactly like a verified token's claims. Missing claims are never filled in."""
    if token is not None:
        return rt.identity.verify(token)  # same checks (signature, expiry, tenant format) as the API
    if anonymous:
        if not rt.cfg.security.authentication.allow_anonymous:
            raise AuthenticationError("anonymous access is disabled (authentication required)")
        p = rt.identity.anonymous()
        if tenant and tenant != p.tenant_id:
            raise AuthenticationError("anonymous visitors always belong to the default tenant")
        return p
    if not user:
        raise AuthenticationError("an authenticated principal needs a user id (--user), or use --anonymous/--token")
    if tenant and not _TENANT_RE.match(tenant):
        raise AuthenticationError("invalid tenant id")
    tenant_id = rt.identity.resolve_tenant(tenant)  # the same tenant rules as a verified token
    return rt.policy.build_principal(
        tenant_id=tenant_id, user_id=user, roles=roles or [], attributes=attributes or {}, authenticated=True
    )


def _describe_principal(rt: WebMindRuntime, p: Principal) -> dict[str, Any]:
    closure = rt.policy.role_closure(p.roles, p.tenant_id)
    namespace = rt.policy.roles_for(p.tenant_id)
    return {
        "tenant_id": p.tenant_id,
        "user_id": p.user_id,
        "authenticated": p.authenticated,
        "roles": sorted(p.roles),
        "inherited_roles": sorted(closure - set(p.roles)),
        "unknown_roles": sorted(r for r in p.roles if r not in namespace),
        "capabilities": sorted(p.capabilities),
        "attributes": dict(p.attributes),
    }


def _capability_step(rt: WebMindRuntime, p: Principal, action: str) -> Step:
    if p.has_capability(action):
        namespace = rt.policy.roles_for(p.tenant_id)
        granted_by = sorted(
            r for r in rt.policy.role_closure(p.roles, p.tenant_id) if action in namespace[r].capabilities
        )
        return Step(f"capability '{action}'", True, f"granted by role(s) {', '.join(granted_by)}")
    return Step(f"capability '{action}'", False, f"none of the roles {sorted(p.roles) or '(none)'} grants '{action}'")


# ----------------------------------------------------------------------------- documents


def explain_resource(
    rt: WebMindRuntime, p: Principal, uri: str, *, source_id: str | None = None, action: str = "documents:read"
) -> Explanation:
    target = {"kind": "document", "uri": uri, "source": source_id, "action": action, "tenant": p.tenant_id}
    exp = Explanation("DENY", "", _describe_principal(rt, p), target)
    cap = _capability_step(rt, p, action)
    exp.steps.append(cap)

    with rt.db.session() as s:  # tenant-scoped lookup: other tenants' resources are invisible here
        q = select(Resource).where(
            Resource.tenant_id == p.tenant_id, or_(Resource.uri == uri, Resource.public_url == uri)
        )
        if source_id:
            q = q.where(Resource.connector_id == source_id)
        rows = s.execute(q).scalars().all()
        matches = [(r.connector_id, r.uri, r.public_url, r.status, r.access, r.native) for r in rows]
    if not matches:
        exp.steps.append(Step("resource lookup", False, f"no indexed resource '{uri}' in tenant '{p.tenant_id}'"))
        exp.reason = "not found in your tenant (the API answers 'not found' and never reveals other tenants)"
        return exp
    if len(matches) > 1:
        sources = ", ".join(sorted(m[0] for m in matches))
        raise QueryValidationError(f"'{uri}' matches resources of several sources ({sources}); pass --source")
    connector_id, res_uri, public_url, status, access, native = matches[0]
    exp.target.update(source=connector_id, uri=res_uri, public_url=public_url)
    if rt.governance is not None:  # policy model 2: the live decision with its trace (host callback included)
        decision = rt.retriever.resource_decision(
            p,
            tenant_id=p.tenant_id,
            source_id=connector_id,
            status=status,
            access=access,
            uri=res_uri,
            public_url=public_url,
            native=native,
            action=action,
            host=True,
        )
        return _finish_v2(exp, cap, decision)
    exp.rule = dict(access)

    decision = rt.retriever.resource_decision(
        p, tenant_id=p.tenant_id, source_id=connector_id, status=status, access=access
    )
    exp.steps.append(Step("resource access rule", decision.allowed, _resource_detail(decision.reason, access, p)))

    configured = {s.id: s for s in rt.cfg.sources if rt.cfg.tenant_of(s) == p.tenant_id}
    if connector_id in configured:
        current, origin = access_rule_for(configured[connector_id], res_uri, public_url)
        exp.notes.append(f"rule origin: {origin}")
        if current != dict(access):
            exp.notes.append(
                "the stored rule differs from the current configuration; it is refreshed on the next start-up or sync"
            )

    exp.decision = "ALLOW" if cap.passed and decision.allowed else "DENY"
    exp.reason = cap.detail if not cap.passed else _resource_detail(decision.reason, access, p)
    return exp


def _finish_v2(exp: Explanation, cap: Step, decision: Any) -> Explanation:
    """Copy a policy model 2 decision trace into the explanation."""
    exp.steps.extend(Step(s.check, s.passed, s.detail) for s in decision.steps)
    exp.rule = decision.rule
    if decision.allows:
        exp.notes.append("allowing statements: " + ", ".join(decision.allows))
    if decision.denies:
        exp.notes.append("denying statements: " + ", ".join(decision.denies))
    exp.notes.append("policy model 2: rules evaluated from the current configuration at request time")
    exp.decision = "ALLOW" if cap.passed and decision.allowed else "DENY"
    exp.reason = cap.detail if not cap.passed else decision.reason
    return exp


def _resource_detail(reason: str, access: dict[str, Any], p: Principal) -> str:
    if reason == "rule matched":
        bits = []
        if access.get("roles"):
            bits.append(f"holds role {sorted(set(access['roles']) & set(p.roles))}")
        for attr, want in (access.get("attributes") or {}).items():
            bits.append(f"attribute {attr}={p.attributes.get(attr)!r} matches {want!r}")
        return "restricted rule matched: " + "; ".join(bits)
    if reason == "missing required role":
        return (
            f"rule requires one of roles {access.get('roles')}; the principal holds {sorted(p.roles) or '(none)'} "
            "(access rules match assigned roles only, not inherited ones)"
        )
    if reason.startswith("attribute "):
        attr = reason.split("'")[1]
        want = (access.get("attributes") or {}).get(attr)
        have = p.attributes.get(attr)
        return f"rule requires {attr} in {want!r}; the principal has {have!r}" + (
            " (missing attributes never match)" if have in (None, "", []) else ""
        )
    if reason == "public":
        return "public rule: everyone in the tenant, including anonymous visitors"
    if reason == "authenticated":
        return "restricted rule without roles or attributes: any signed-in user of the tenant"
    return reason


# ----------------------------------------------------------------------------- datasets


def explain_dataset(
    rt: WebMindRuntime,
    p: Principal,
    dataset_id: str,
    *,
    column: str | None = None,
    action: str = "records:read",
) -> Explanation:
    target = {"kind": "dataset", "dataset": dataset_id, "column": column, "action": action, "tenant": p.tenant_id}
    exp = Explanation("DENY", "", _describe_principal(rt, p), target)
    ds = next((d for d in rt.cfg.datasets if d.id == dataset_id and rt.cfg.tenant_of(d) == p.tenant_id), None)
    if ds is None:  # identical for "does not exist" and "belongs to another tenant"
        exp.steps.append(Step("dataset lookup", False, f"no dataset '{dataset_id}' in tenant '{p.tenant_id}'"))
        exp.reason = "not available in your tenant"
        return exp

    cap = _capability_step(rt, p, action)
    exp.steps.append(cap)
    if not cap.passed:
        exp.reason = cap.detail
        return exp
    exp.rule = ds.access.model_dump()
    if rt.governance is not None:
        return _explain_dataset_v2(rt, p, ds, column, action, exp)
    try:
        rt.datasets.authorize(p, ds, action)  # the live check: capability, then the dataset rule
    except AuthorizationError:
        d = rt.policy.can_access(p, ds.access, tenant_id=rt.cfg.tenant_of(ds))
        detail = _resource_detail(d.reason, ds.access.model_dump(), p)
        exp.steps.append(Step("dataset access rule", False, detail))
        exp.reason = detail
        return exp
    d = rt.policy.can_access(p, ds.access, tenant_id=rt.cfg.tenant_of(ds))
    exp.steps.append(Step("dataset access rule", True, _resource_detail(d.reason, ds.access.model_dump(), p)))

    used: list[str] = []
    if column is not None:
        col = ds.column(column)
        if col is None:
            exp.steps.append(Step(f"field '{column}'", False, f"dataset '{ds.id}' has no field '{column}'"))
            exp.reason = f"unknown field '{column}'"
            return exp
        if not rt.datasets.column_allowed(p, ds, column):
            fd = rt.policy.can_access(p, col.access, tenant_id=rt.cfg.tenant_of(ds))
            detail = "protected field: " + _resource_detail(fd.reason, col.access.model_dump(), p)
            exp.rule = {"dataset": ds.access.model_dump(), "field": col.access.model_dump()}
            exp.steps.append(Step(f"field '{column}'", False, detail))
            exp.reason = detail
            return exp
        if col.access is not None:
            exp.rule = {"dataset": ds.access.model_dump(), "field": col.access.model_dump()}
            exp.steps.append(Step(f"field '{column}'", True, "protected field; its rule admits the principal"))
        else:
            exp.steps.append(Step(f"field '{column}'", True, "unprotected field (follows the dataset rule)"))
        used = [column]

    raw = action in ("records:read", "export")
    if raw:
        # Raw rows: compile the query the live API would run (projection rules included, e.g. a request whose
        # visible field list ends up empty is denied there, not here).
        try:
            rt.datasets.compile_records(p, RecordQuery(dataset=ds.id, columns=[column] if column else None))
        except AuthorizationError as exc:
            exp.steps.append(Step("visible fields", False, str(exc)))
            exp.reason = str(exc)
            return exp
        if column is None:
            visible = [c.name for c in ds.columns if rt.datasets.column_allowed(p, ds, c.name)]
            exp.steps.append(Step("visible fields", True, ", ".join(visible)))
    conds, notes = rt.datasets._scope(ds, rt.datasets._table(ds), p, None, None, used=used, raw=raw)
    exp.row_scope = notes
    if conds:
        engine = rt.datasets._engine(ds)
        exp.row_sql = str(and_(*conds).compile(dialect=engine.dialect, compile_kwargs={"literal_binds": True}))
    exp.decision = "ALLOW"
    kind = "raw rows" if raw else "aggregates"
    exp.reason = (
        f"allowed ({kind}); every query is limited by the row scope below"
        if notes
        else f"allowed ({kind}) over the whole dataset"
    )
    if any("no rows" in n or "outside your permitted window" in n for n in notes):
        exp.reason = f"allowed ({kind}), but the row scope matches no rows"
    return exp


def _explain_dataset_v2(
    rt: WebMindRuntime, p: Principal, ds: Any, column: str | None, action: str, exp: Explanation
) -> Explanation:
    """Policy model 2: the live dataset, field and row-scope functions, with their traces."""
    d = rt.datasets.dataset_decision(p, ds, action)
    exp.steps.extend(Step(s.check, s.passed, s.detail) for s in d.steps)
    exp.rule = d.rule
    try:
        rt.datasets.authorize(p, ds, action)  # the live check: capability, decision, then the host callback
    except AuthorizationError as exc:
        why = d.reason if not d.allowed else str(exc).split("(", 1)[-1].rstrip(")")
        if d.allowed:
            exp.steps.append(Step("host authorization", False, why))
        exp.reason = why
        return exp
    used: list[str] = []
    if column is not None:
        if ds.column(column) is None:
            exp.steps.append(Step(f"field '{column}'", False, f"dataset '{ds.id}' has no field '{column}'"))
            exp.reason = f"unknown field '{column}'"
            return exp
        cd = rt.datasets.column_decision(p, ds, column)
        exp.steps.extend(Step(s.check, s.passed, s.detail) for s in getattr(cd, "steps", []))
        exp.steps.append(Step(f"field '{column}'", cd.allowed, cd.reason))
        if cd.allowed is False:
            exp.reason = cd.reason
            return exp
        used = [column]
    raw = action in ("records:read", "export")
    if raw:
        try:
            rt.datasets.compile_records(p, RecordQuery(dataset=ds.id, columns=[column] if column else None))
        except AuthorizationError as exc:
            exp.steps.append(Step("visible fields", False, str(exc)))
            exp.reason = str(exc)
            return exp
    conds, notes = rt.datasets._scope(ds, rt.datasets._table(ds), p, None, None, used=used, raw=raw)
    exp.row_scope = notes
    if conds:
        engine = rt.datasets._engine(ds)
        exp.row_sql = str(and_(*conds).compile(dialect=engine.dialect, compile_kwargs={"literal_binds": True}))
    exp.decision = "ALLOW"
    kind = "raw rows" if raw else "aggregates"
    exp.reason = f"{d.reason}; {kind}" + ("; limited by the row scope below" if notes else " over the whole dataset")
    if any("no rows" in n or "outside your permitted window" in n for n in notes) or (exp.row_sql or "").strip() in (
        "0 = 1",
        "false",
    ):
        exp.reason = f"allowed ({kind}), but the row scope matches no rows"
    exp.notes.append("policy model 2: rules evaluated from the current configuration at request time")
    return exp
