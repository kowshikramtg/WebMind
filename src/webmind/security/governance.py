"""Governance engine v2 (``policy_model: 2``): deterministic, structured, query-time authorization.

Evaluation of one access (document, dataset or field), in order; the first failing step denies:

1. **Tenant**: the resource's tenant must be the principal's tenant.
2. **Resource state**: active, and (documents) from a source currently configured for the tenant.
3. **Rules**: the existing per-source/path/dataset/field ``access`` rules, read from the *current*
   configuration at request time (never from the snapshot stored at indexing). Roles in rules include
   every inherited role.
4. **Statements** (``security.policies``) covering the resource and action: a matching ``deny`` (whose
   subject, conditions and ``except`` say it applies) denies; otherwise access needs a matching rule or
   ``allow``. Statement order never matters; expired statements are ignored.
5. **Native host ACL** (documents): if the document declares one, the principal must be listed in it.
6. **Host callback** (``security.host_authorization``, applied by callers that require it): can only deny.

Inheritance applies to access (rules and statement subjects). Exemptions (``unless_roles`` of row filters and
date windows, and ``except.roles`` of a deny) remove restrictions, so they match assigned roles only (as in model 1):
inheriting an exempt role never silently lifts a restriction.

Rows: rules and statements combine as a union of allows (an allow without ``rows`` admits every row),
minus the rows of every matching deny; the dataset's existing ``row_filters`` and ``date_window`` still
apply on top. Missing principal attributes never match: an allow scope with a missing attribute admits
no row, and a deny scope with a missing attribute removes every row (fail closed).

The capability gate (roles → capabilities, inherited) is unchanged and is checked by callers first.

Tenant governance (``security.tenants``, G3): every evaluation is scoped to the principal's tenant. Roles resolve
in that tenant's namespace only (``PolicyEngine.role_closure(roles, tenant)``); the statements considered are the
tenant's own ``security.tenants.<id>.policies`` plus the explicit cross-tenant baseline
(``security.policies`` with ``scope: all_tenants``, deny only). Another tenant's roles or statements are never
consulted, and a principal of a tenant the configuration does not know is denied everything (fail closed).
Without ``security.tenants`` every statement in ``security.policies`` applies, exactly as in G2.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import Table, and_, false, not_, or_, true
from sqlalchemy.sql.elements import ColumnElement

from webmind.core.config import (
    AccessRule,
    DatasetConfig,
    PolicyCondition,
    PolicyStatement,
    RowPredicate,
    RowScope,
    SourceConfig,
    WebMindConfig,
)
from webmind.core.types import Principal
from webmind.security.policy import PolicyEngine

DATA_ACTIONS = ("documents:read", "search", "navigate", "chat", "records:read", "analytics", "export", "reports")


def _as_set(value: Any) -> set[str]:
    if value is None:
        return set()
    if isinstance(value, (list, tuple, set, frozenset)):
        return {str(v) for v in value if v is not None and str(v) != ""}
    return {str(value)} if str(value) != "" else set()


@dataclass(frozen=True)
class Step:
    check: str
    passed: bool
    detail: str


@dataclass
class GovDecision:
    """A decision with its trace. Truthy when allowed (interchangeable with ``policy.Decision``)."""

    allowed: bool
    reason: str
    steps: list[Step] = field(default_factory=list)
    rule: dict[str, Any] | None = None
    allows: list[str] = field(default_factory=list)
    denies: list[str] = field(default_factory=list)

    def __bool__(self) -> bool:
        return self.allowed


class GovernanceEngine:
    def __init__(self, cfg: WebMindConfig, policy: PolicyEngine) -> None:
        import re

        self.cfg = cfg
        self.policy = policy
        sec = cfg.security
        self.tenant_mode = cfg.tenant_mode
        if self.tenant_mode:
            self.baseline: list[PolicyStatement] = [st for st in sec.policies if st.scope == "all_tenants"]
            self._tenant_statements = {t: list(b.policies) for t, b in sec.tenants.items()}
            self.known_tenants = frozenset(cfg.known_tenants())
        else:
            self.baseline = list(sec.policies)
            self._tenant_statements = {}
            self.known_tenants = frozenset()
        every = [*self.baseline, *(st for sts in self._tenant_statements.values() for st in sts)]
        self.statements: list[PolicyStatement] = every  # all scopes (for inspection only; never evaluated as one)
        self._paths = {st.id: [re.compile(x) for x in st.resources.paths] for st in every}

    # -- tenant scope --------------------------------------------------------------------
    def statements_for(self, tenant_id: str) -> list[PolicyStatement]:
        """The statements that can apply in ``tenant_id``: its own plus the cross-tenant (deny-only) baseline."""
        return [*self.baseline, *self._tenant_statements.get(tenant_id, [])]

    def tenant_unknown(self, tenant_id: str) -> bool:
        """Tenant mode only: a tenant the configuration does not know has no governance, so nothing is allowed."""
        return self.tenant_mode and tenant_id not in self.known_tenants

    @staticmethod
    def _unknown_tenant(tenant_id: str) -> GovDecision:
        reason = f"tenant '{tenant_id}' is not configured (tenant governance fails closed)"
        return GovDecision(False, reason, [Step("tenant", False, reason)])

    # -- subjects -----------------------------------------------------------------------
    def closure(self, p: Principal) -> frozenset[str]:
        """The principal's roles plus inherited ones, in the principal's own tenant namespace only."""
        return self.policy.role_closure(p.roles, p.tenant_id)

    def _with_inherited_roles(self, p: Principal) -> Principal:
        return p.model_copy(update={"roles": self.closure(p)})

    def rule_admits(
        self, p: Principal, rule: AccessRule | Mapping[str, Any] | None, tenant_id: str
    ) -> tuple[bool, str]:
        """An existing ``access`` rule, with inherited roles counting (the one model 2 change to rules)."""
        d = self.policy.can_access(self._with_inherited_roles(p), rule, tenant_id=tenant_id)
        reason = d.reason
        if reason == "missing required role":
            reason = "missing required role (inherited roles included)"
        return d.allowed, reason

    def _holds(self, p: Principal, roles: Iterable[str], exact: bool) -> bool:
        have = set(p.roles) if exact else set(self.closure(p))
        return bool(set(roles) & have)

    def _subject(self, p: Principal, st: PolicyStatement) -> tuple[bool, str]:
        sub = st.subjects
        if not p.authenticated and not sub.anonymous:
            return False, "applies to signed-in users only"
        if p.authenticated and p.user_id is not None and p.user_id in sub.users:
            return True, f"user '{p.user_id}' is listed"
        if sub.users and not sub.roles and not sub.attributes:
            return False, "the user is not listed"
        if sub.roles and not self._holds(p, sub.roles, sub.exact):
            kind = "exactly one of" if sub.exact else "one of (or a role inheriting)"
            return False, f"needs {kind} roles {sorted(sub.roles)}"
        for attr, want in sub.attributes.items():
            have = _as_set(p.attributes.get(attr))
            if not have:
                return False, f"attribute '{attr}' is missing"
            if not have & _as_set(want):
                return False, f"attribute {attr}={sorted(have)} is not in {sorted(_as_set(want))}"
        return True, "subject matches"

    # -- conditions ----------------------------------------------------------------------
    @staticmethod
    def _conditions(p: Principal, conds: list[PolicyCondition], labels: Mapping[str, Any]) -> tuple[bool, str]:
        for c in conds:
            have = _as_set(p.attributes.get(c.attribute))
            if not have:
                return False, f"condition: attribute '{c.attribute}' is missing"
            if c.op == "exists":
                continue
            if c.label is not None:
                target = labels.get(c.label)
                if target in (None, ""):
                    return False, f"condition: resource label '{c.label}' is missing"
                targets = {str(target)}
                what = f"label {c.label}={target!r}"
            else:
                targets = _as_set(c.value)
                what = repr(c.value)
            # eq/in: any shared value; prefix: an attribute value starting with a target (e.g. "eng/payments" ~ "eng")
            ok = bool(have & targets) if c.op in ("eq", "in") else any(h.startswith(t) for h in have for t in targets)
            if not ok:
                return False, f"condition: {c.attribute}={sorted(have)} does not satisfy {c.op} {what}"
        return True, "conditions hold"

    # -- statements ----------------------------------------------------------------------
    @staticmethod
    def _expired(st: PolicyStatement) -> bool:
        return st.expires is not None and st.expires < datetime.now(timezone.utc).date()

    @staticmethod
    def _acts(st: PolicyStatement, action: str | None) -> bool:
        """``action=None`` (field and row scopes) applies a statement whatever its ``actions``."""
        return action is None or not st.actions or action in st.actions

    def _covers_document(
        self, st: PolicyStatement, source_id: str, uri: str, public_url: str | None, labels: Mapping[str, Any]
    ) -> bool:
        r = st.resources
        if r.kind != "document":
            return False
        if r.sources and source_id not in r.sources:
            return False
        if r.paths and not any(rx.search(uri) or (public_url and rx.search(public_url)) for rx in self._paths[st.id]):
            return False
        return all(str(labels.get(k, "")) in _as_set(want) for k, want in r.labels.items())

    def _evaluate(
        self,
        p: Principal,
        action: str | None,
        covering: list[PolicyStatement],
        labels: Mapping[str, Any],
        steps: list[Step],
    ) -> tuple[list[PolicyStatement], list[PolicyStatement]]:
        allows: list[PolicyStatement] = []
        denies: list[PolicyStatement] = []
        for st in sorted(covering, key=lambda s: s.id):
            label = f"{st.effect} '{st.id}'" + (" [all tenants]" if st.scope == "all_tenants" else "")
            if not self._acts(st, action):
                continue
            if self._expired(st):
                steps.append(Step(label, False, f"expired on {st.expires}"))
                continue
            ok, why = self._subject(p, st)
            if ok:
                ok, why = self._conditions(p, st.conditions, labels)
            if not ok:
                steps.append(Step(label, False, why))
                continue
            if st.effect == "deny":
                ex = st.except_
                # except, like unless_roles, lifts a restriction: assigned roles only, never inherited ones
                if ex and ((p.user_id is not None and p.user_id in ex.users) or self._holds(p, ex.roles, True)):
                    steps.append(Step(label, False, "the principal is excepted"))
                    continue
                denies.append(st)
                steps.append(Step(label, True, "applies: " + (st.description or "deny")))
            else:
                allows.append(st)
                steps.append(Step(label, True, "applies: " + (st.description or "allow")))
        return allows, denies

    # -- documents -----------------------------------------------------------------------
    def document(
        self,
        p: Principal,
        *,
        tenant_id: str,
        source: SourceConfig | None,
        uri: str,
        public_url: str | None,
        status: str,
        native: Mapping[str, Any] | None,
        action: str = "documents:read",
    ) -> GovDecision:
        from webmind.ingestion.sync import access_rule_for  # rule resolution shared with indexing

        steps: list[Step] = []
        if tenant_id != p.tenant_id:
            return GovDecision(False, "tenant mismatch", [Step("tenant", False, "resource belongs to another tenant")])
        if self.tenant_unknown(tenant_id):
            return self._unknown_tenant(tenant_id)
        if status != "active":
            return GovDecision(False, f"resource is {status}", [Step("resource", False, f"resource is {status}")])
        if source is None or self.cfg.tenant_of(source) != tenant_id:
            reason = "its source is not configured (removed, or moved to another tenant)"
            return GovDecision(False, reason, [Step("source", False, reason)])
        rule, origin = access_rule_for(source, uri, public_url)  # current configuration, at request time
        rule_ok, rule_why = self.rule_admits(p, rule, tenant_id)
        steps.append(Step(f"rule {origin}", rule_ok, rule_why))
        native = native or {}
        labels = native.get("labels") or {}
        covering = [
            st for st in self.statements_for(tenant_id) if self._covers_document(st, source.id, uri, public_url, labels)
        ]
        allows, denies = self._evaluate(p, action, covering, labels, steps)
        decision = GovDecision(False, "", steps, rule, [s.id for s in allows], [s.id for s in denies])
        if denies:
            decision.reason = f"denied by statement '{denies[0].id}'" + (
                f" ({', '.join(s.id for s in denies[1:])} also deny)" if len(denies) > 1 else ""
            )
            return decision
        if not rule_ok and not allows:
            decision.reason = f"no rule or statement allows it ({rule_why})"
            return decision
        acl = native.get("acl")
        if acl:
            users, groups = _as_set(acl.get("users")), _as_set(acl.get("groups"))
            mine = _as_set(p.attributes.get("groups"))
            listed = (p.authenticated and p.user_id in users) or bool(mine & groups)
            detail = f"document ACL users={sorted(users)} groups={sorted(groups)}; principal groups={sorted(mine)}"
            steps.append(Step("native ACL", listed, detail))
            if not listed:
                decision.reason = "the document's native ACL does not list the principal"
                return decision
        decision.allowed = True
        decision.reason = (
            f"allowed by rule {origin} ({rule_why})" if rule_ok else f"allowed by statement '{allows[0].id}'"
        )
        return decision

    # -- datasets ------------------------------------------------------------------------
    def _dataset_statements(self, ds: DatasetConfig, column: str | None) -> list[PolicyStatement]:
        out = []
        for st in self.statements_for(self.cfg.tenant_of(ds)):  # the dataset's tenant (== the principal's, checked)
            r = st.resources
            if r.kind != "dataset" or ds.id not in r.datasets:
                continue
            if (column is None and not r.columns) or (column is not None and column in r.columns):
                out.append(st)
        return out

    def dataset(self, p: Principal, ds: DatasetConfig, action: str) -> GovDecision:
        tenant = self.cfg.tenant_of(ds)
        if tenant != p.tenant_id:
            return GovDecision(False, "tenant mismatch", [Step("tenant", False, "dataset belongs to another tenant")])
        if self.tenant_unknown(tenant):
            return self._unknown_tenant(tenant)
        steps: list[Step] = []
        rule_ok, rule_why = self.rule_admits(p, ds.access, tenant)
        steps.append(Step(f"rule datasets[{ds.id}].access", rule_ok, rule_why))
        allows, denies = self._evaluate(p, action, self._dataset_statements(ds, None), {}, steps)
        full_denies = [s for s in denies if s.rows is None]
        decision = GovDecision(False, "", steps, ds.access.model_dump(), [s.id for s in allows], [s.id for s in denies])
        if full_denies:
            decision.reason = f"denied by statement '{full_denies[0].id}'"
            return decision
        if not rule_ok and not allows:
            decision.reason = f"no rule or statement allows it ({rule_why})"
            return decision
        decision.allowed = True
        decision.reason = f"allowed by rule ({rule_why})" if rule_ok else f"allowed by statement '{allows[0].id}'"
        return decision

    def column(self, p: Principal, ds: DatasetConfig, name: str, action: str | None) -> GovDecision:
        tenant = self.cfg.tenant_of(ds)
        if tenant != p.tenant_id:  # callers authorize the dataset first; never answer for another tenant's field
            return GovDecision(False, "tenant mismatch", [Step("tenant", False, "dataset belongs to another tenant")])
        if self.tenant_unknown(tenant):
            return self._unknown_tenant(tenant)
        col = ds.column(name)
        if col is None:
            return GovDecision(False, f"unknown field '{name}'")
        steps: list[Step] = []
        allows, denies = self._evaluate(p, action, self._dataset_statements(ds, name), {}, steps)
        if denies:
            return GovDecision(False, f"denied by statement '{denies[0].id}'", steps, None, [], [s.id for s in denies])
        named = any(st.effect == "allow" and name in st.resources.columns for st in self._dataset_statements(ds, name))
        if col.access is None and not named:
            return GovDecision(True, "unprotected field (follows the dataset)", steps)
        rule_ok, rule_why = (
            (False, "no field rule") if col.access is None else self.rule_admits(p, col.access, self.cfg.tenant_of(ds))
        )
        if col.access is not None:
            steps.insert(0, Step(f"rule datasets[{ds.id}].columns[{name}].access", rule_ok, rule_why))
        rule = col.access.model_dump() if col.access is not None else None
        if rule_ok:
            return GovDecision(True, f"protected field; its rule admits the principal ({rule_why})", steps, rule)
        if allows:
            return GovDecision(
                True, f"protected field; allowed by statement '{allows[0].id}'", steps, rule, [s.id for s in allows]
            )
        return GovDecision(False, f"protected field: {rule_why}", steps, rule)

    # -- rows ----------------------------------------------------------------------------
    def row_scope(
        self, p: Principal, ds: DatasetConfig, table: Table, action: str | None
    ) -> tuple[list[ColumnElement], list[str]]:
        """Row conditions statements add to every query of ``action`` on ``ds`` (rules and existing row filters
        are applied by the caller)."""
        tenant = self.cfg.tenant_of(ds)
        if tenant != p.tenant_id or self.tenant_unknown(tenant):  # never scope rows for another tenant: no rows
            return [false()], [f"no rows: dataset of tenant '{tenant}', principal of tenant '{p.tenant_id}'"]
        steps: list[Step] = []
        allows, denies = self._evaluate(p, action, self._dataset_statements(ds, None), {}, steps)
        conds: list[ColumnElement] = []
        notes: list[str] = []
        rule_ok, _ = self.rule_admits(p, ds.access, self.cfg.tenant_of(ds))
        unrestricted = rule_ok or any(st.rows is None for st in allows)
        scoped = [st for st in allows if st.rows is not None]
        if not unrestricted and scoped:
            conds.append(or_(*[self._scope(st.rows, table, p, deny=False) for st in scoped]))
            notes.append("rows limited by statement(s) " + ", ".join(st.id for st in scoped))
        for st in denies:
            if st.rows is not None:
                conds.append(not_(self._scope(st.rows, table, p, deny=True)))
                notes.append(f"rows removed by statement {st.id}")
        return conds, notes

    def _scope(self, rows: RowScope, table: Table, p: Principal, *, deny: bool) -> ColumnElement:
        parts = [self._predicate(x, table, p, deny=deny) for x in rows.all]
        if rows.any:
            parts.append(or_(*[self._predicate(x, table, p, deny=deny) for x in rows.any]))
        return and_(*parts)

    @staticmethod
    def _predicate(pred: RowPredicate, table: Table, p: Principal, *, deny: bool) -> ColumnElement:
        col = table.c[pred.column]
        if pred.principal is not None:
            values = sorted(_as_set(p.attributes.get(pred.principal)))
            if not values:  # missing attribute: an allow admits no row; a deny removes every row
                return true() if deny else false()
        else:
            values = sorted(_as_set(pred.value))
        if pred.op == "prefix":
            return or_(*[col.startswith(v, autoescape=True) for v in values])
        return col.in_(values) if len(values) > 1 or pred.op == "in" else col == values[0]
