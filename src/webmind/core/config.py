"""Typed, validated WebMind configuration.

Configuration is loaded from a YAML file. Values of the form ``${ENV_VAR}`` or
``${ENV_VAR:-default}`` are substituted from the environment so that secrets never
need to be written into the YAML file itself.
"""

from __future__ import annotations

import ipaddress
import os
import re
from datetime import date
from pathlib import Path
from typing import Annotated, Any, Literal
from urllib.parse import urlsplit

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    SecretStr,
    SerializeAsAny,
    ValidationError,
    field_validator,
    model_validator,
)

_ENV_PATTERN = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}")
_ID_PATTERN = r"^[a-zA-Z0-9][a-zA-Z0-9_\-]{0,63}$"


class _Model(BaseModel):
    # hide_input_in_errors: validation errors never echo values (they may be secrets substituted from the environment).
    model_config = ConfigDict(extra="forbid", frozen=False, hide_input_in_errors=True)


# --------------------------------------------------------------------------- app


class AppConfig(_Model):
    name: str = "webmind"
    environment: Literal["development", "staging", "production", "test"] = "development"
    default_tenant: str = Field(default="default", pattern=_ID_PATTERN)
    data_dir: str = "./data"


class ServerConfig(_Model):
    host: str = "127.0.0.1"
    port: int = Field(default=8080, ge=1, le=65535)
    cors_origins: list[str] = Field(default_factory=list)
    admin_api_key: SecretStr | None = None
    rate_limit_per_minute: int = Field(default=60, ge=0, description="0 disables rate limiting")
    max_query_chars: int = Field(default=4000, ge=16, le=100_000)
    serve_widget: bool = True


class DatabaseConfig(_Model):
    url: str = "sqlite:///./data/webmind.db"
    echo: bool = False
    auto_migrate: bool = Field(
        default=False,
        description="Apply pending schema migrations at start-up. Off by default: an outdated database makes "
        "start-up stop with instructions to back up and run `webmind migrate`. A new (empty) database is always "
        "created, and a 0.1 database is adopted without changing data, regardless of this setting.",
    )


class VectorStoreConfig(_Model):
    provider: Literal["database", "pgvector"] = "database"


class ObjectStoreConfig(_Model):
    provider: Literal["local"] = "local"
    path: str = "./data/objects"


# --------------------------------------------------------------------- providers


class LLMConfig(_Model):
    provider: Literal["none", "ollama", "openai", "anthropic"] = "none"
    model: str | None = None
    base_url: str | None = None
    api_key: SecretStr | None = None
    temperature: float = Field(default=0.1, ge=0.0, le=2.0)
    max_tokens: int = Field(default=4096, ge=16, le=128_000)
    timeout_seconds: float = Field(default=120.0, gt=0)
    use_for_planning: bool = True
    # Anthropic-specific options (ignored by other providers).
    effort: Literal["low", "medium", "high", "xhigh", "max"] | None = Field(
        default=None, description="Anthropic output_config.effort; None uses the model default"
    )
    refusal_fallback: Literal["default", "none"] = Field(
        default="default", description="Anthropic server-side refusal fallback routing"
    )

    @model_validator(mode="after")
    def _check(self) -> LLMConfig:
        if self.provider != "none" and not self.model:
            raise ValueError(f"llm.model is required when llm.provider is '{self.provider}'")
        if self.provider == "anthropic" and self.api_key is None:
            raise ValueError("llm.api_key is required for the anthropic provider")
        return self


class EmbeddingsConfig(_Model):
    provider: Literal["hashing", "ollama", "openai", "sentence_transformers"] = "hashing"
    model: str | None = None
    base_url: str | None = None
    api_key: SecretStr | None = None
    dimensions: int | None = Field(default=None, ge=8, le=8192)
    batch_size: int = Field(default=32, ge=1, le=2048)
    timeout_seconds: float = Field(default=60.0, gt=0)

    @model_validator(mode="after")
    def _check(self) -> EmbeddingsConfig:
        if self.provider != "hashing" and not self.model:
            raise ValueError(f"embeddings.model is required when embeddings.provider is '{self.provider}'")
        return self


class RerankingConfig(_Model):
    provider: Literal["none", "cross_encoder"] = "none"
    model: str | None = "cross-encoder/ms-marco-MiniLM-L-6-v2"


class RetrievalConfig(_Model):
    hybrid_search: bool = True
    top_k: int = Field(default=6, ge=1, le=50)
    candidate_k: int = Field(default=30, ge=1, le=500)
    rrf_k: int = Field(default=60, ge=1)
    min_semantic_score: float = Field(default=0.15, ge=-1.0, le=1.0)
    reranking: RerankingConfig = Field(default_factory=RerankingConfig)


class IngestionConfig(_Model):
    chunk_size: int = Field(default=1200, ge=200, le=20_000)
    chunk_overlap: int = Field(default=150, ge=0, le=5_000)
    store_originals: bool = True
    max_document_bytes: int = Field(default=25 * 1024 * 1024, ge=1024)
    file_roots: list[str] = Field(
        default_factory=list,
        description="Allow-list of directories `filesystem` sources may read from. Empty: any directory the server "
        "process can read. When set, a source whose `path` (after resolving symlinks) is not inside one of them is "
        "refused at validation and again at sync time.",
    )

    @model_validator(mode="after")
    def _check(self) -> IngestionConfig:
        if self.chunk_overlap >= self.chunk_size:
            raise ValueError("ingestion.chunk_overlap must be smaller than ingestion.chunk_size")
        return self


class RetentionConfig(_Model):
    keep_versions: int = Field(default=5, ge=1, le=1000)
    export_ttl_minutes: int = Field(default=60, ge=1, le=60 * 24 * 30)
    audit_days: int = Field(default=365, ge=1)


class SynchronizationConfig(_Model):
    enabled: bool = True
    mode: Literal["incremental"] = "incremental"
    scheduler: bool = Field(
        default=False,
        description="Run periodic syncs inside the API process. Safe with several processes or servers: a "
        "database lease elects one scheduler leader, and every source sync holds its own lease.",
    )
    lease_ttl_seconds: float = Field(
        default=120,
        ge=1,
        le=3600,
        description="Sync lease lifetime; renewed every third of it while a sync runs. A crashed or killed "
        "sync releases its source after at most this long. Keep it well above clock skew between servers.",
    )
    max_runtime_seconds: float = Field(
        default=86400,
        ge=1,
        description="Longest a single source sync may run. A sync that exceeds it stops and is recorded as failed "
        "(no checkpoint, no deletions; what it already committed stays). Bounds a connector that never finishes "
        "listing, which would otherwise keep renewing its lease forever.",
    )
    lease_wait_seconds: float = Field(
        default=600,
        ge=0,
        description="How long webhook, admin and CLI syncs wait for a running sync of the same source before "
        "giving up (scheduled syncs never wait; they run at the next tick).",
    )


# ---------------------------------------------------------------------- security


class AccessRule(_Model):
    """Declarative access rule attached to a source, path rule, or dataset.

    ``visibility: public`` grants access to everyone in the tenant (including anonymous
    visitors). ``restricted`` requires the principal to hold at least one of ``roles``
    (if given) AND match every attribute in ``attributes`` (if given).
    """

    visibility: Literal["public", "restricted"] = "restricted"
    roles: list[str] = Field(default_factory=list)
    attributes: dict[str, str | list[str]] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _check(self) -> AccessRule:
        if self.visibility == "public" and (self.roles or self.attributes):
            raise ValueError("a public access rule cannot also declare roles or attributes")
        return self


class RoleConfig(_Model):
    capabilities: list[str] = Field(default_factory=list)
    inherits: list[str] = Field(default_factory=list)


class JWTConfig(_Model):
    enabled: bool = Field(
        default=True,
        description="The shared-key token path (secret or public_key). Set false once every tenant uses its own "
        "identity providers (security.tenants.<id>.identity).",
    )
    algorithms: list[Literal["HS256", "HS384", "HS512", "RS256", "RS384", "RS512", "ES256"]] = Field(
        default_factory=lambda: ["HS256"]
    )
    secret: SecretStr | None = None
    public_key: str | None = Field(default=None, description="PEM public key or path to one")
    issuer: str | None = None
    audience: str | None = None
    leeway_seconds: int = Field(default=30, ge=0, le=600)
    max_token_lifetime_seconds: int = Field(default=3600, ge=60)
    user_id_claim: str = "sub"
    roles_claim: str = "roles"
    tenant_claim: str = "tenant"
    attributes_claim: str = "attributes"


class AuthenticationConfig(_Model):
    mode: Literal["public", "host_application"] = "public"
    allow_anonymous: bool = True
    anonymous_roles: list[str] = Field(default_factory=lambda: ["public"])
    jwt: JWTConfig = Field(default_factory=JWTConfig)

    @model_validator(mode="after")
    def _check(self) -> AuthenticationConfig:
        if self.mode == "host_application" and self.jwt.enabled:
            hs = any(a.startswith("HS") for a in self.jwt.algorithms)
            asym = any(not a.startswith("HS") for a in self.jwt.algorithms)
            if hs and asym:
                raise ValueError("do not mix symmetric (HS*) and asymmetric JWT algorithms")
            if hs and self.jwt.secret is None:
                raise ValueError("security.authentication.jwt.secret is required for HS* algorithms")
            if hs and self.jwt.secret is not None and len(self.jwt.secret.get_secret_value()) < 32:
                raise ValueError("security.authentication.jwt.secret must be at least 32 characters")
            if asym and not self.jwt.public_key:
                raise ValueError("security.authentication.jwt.public_key is required for RS*/ES* algorithms")
        return self


def _default_roles() -> dict[str, RoleConfig]:
    return {
        "public": RoleConfig(capabilities=["chat", "search", "navigate", "documents:read"]),
        "admin": RoleConfig(capabilities=["records:read", "analytics", "export", "reports"], inherits=["public"]),
    }


# ---------------------------------------------------------------- policy model 2 (governance statements)

_STATEMENT_ID = r"^[a-zA-Z0-9][a-zA-Z0-9_.\-]{0,63}$"
_Scalar = str | int | float | bool


class PolicyCondition(_Model):
    """A structured condition on a verified principal attribute. Compares with a literal ``value`` or with a
    resource ``label`` (documents). A missing attribute never satisfies any operator."""

    attribute: str = Field(min_length=1, max_length=64)
    op: Literal["eq", "in", "prefix", "exists"]
    value: _Scalar | list[_Scalar] | None = None
    label: str | None = Field(default=None, max_length=64)

    @model_validator(mode="after")
    def _check(self) -> PolicyCondition:
        given = (self.value is not None) + (self.label is not None)
        if self.op == "exists":
            if given:
                raise ValueError("condition op 'exists' takes no value or label")
        elif given != 1:
            raise ValueError(f"condition op '{self.op}' needs exactly one of value or label")
        if self.op == "in" and self.value is not None and not isinstance(self.value, list):
            raise ValueError("condition op 'in' needs a list value")
        if self.op in ("eq", "prefix") and isinstance(self.value, list):
            raise ValueError(f"condition op '{self.op}' needs a single value (use 'in' for lists)")
        return self


class RowPredicate(_Model):
    """``column <op> (principal attribute | literal)``. A missing principal attribute matches no row."""

    column: str = Field(pattern=r"^[A-Za-z_][A-Za-z0-9_]{0,62}$")
    op: Literal["eq", "in", "prefix"]
    principal: str | None = Field(default=None, max_length=64)
    value: _Scalar | list[_Scalar] | None = None

    @model_validator(mode="after")
    def _check(self) -> RowPredicate:
        if (self.principal is None) == (self.value is None):
            raise ValueError("a row predicate needs exactly one of principal (attribute) or value")
        if self.op == "in" and self.value is not None and not isinstance(self.value, list):
            raise ValueError("row predicate op 'in' needs a list value")
        return self


class RowScope(_Model):
    """Rows a statement covers: all of ``all`` and (when given) at least one of ``any``."""

    any: list[RowPredicate] = Field(default_factory=list, max_length=20)
    all: list[RowPredicate] = Field(default_factory=list, max_length=20)

    @model_validator(mode="after")
    def _check(self) -> RowScope:
        if not self.any and not self.all:
            raise ValueError("rows needs at least one predicate in any or all")
        return self


class PolicySubjects(_Model):
    """Who a statement applies to: a listed user, or (roles AND attributes). Roles include every role that
    inherits them unless ``exact``. Statements apply to signed-in users only unless ``anonymous: true``."""

    roles: list[str] = Field(default_factory=list)
    exact: bool = False
    users: list[str] = Field(default_factory=list)
    attributes: dict[str, str | list[str]] = Field(default_factory=dict)
    anonymous: bool = False


class PolicyResources(_Model):
    """What a statement covers: documents (sources, path regexes, labels) or datasets (and columns)."""

    sources: list[str] = Field(default_factory=list)
    paths: list[str] = Field(default_factory=list)
    labels: dict[str, str | list[str]] = Field(default_factory=dict)
    datasets: list[str] = Field(default_factory=list)
    columns: list[str] = Field(default_factory=list)

    @field_validator("paths")
    @classmethod
    def _regex(cls, v: list[str]) -> list[str]:
        for pattern in v:
            re.compile(pattern)
        return v

    @model_validator(mode="after")
    def _check(self) -> PolicyResources:
        documents = bool(self.sources or self.paths or self.labels)
        data = bool(self.datasets or self.columns)
        if documents == data:
            raise ValueError("resources must select documents (sources/paths/labels) or datasets (datasets/columns)")
        if self.columns and not self.datasets:
            raise ValueError("resources.columns needs resources.datasets")
        return self

    @property
    def kind(self) -> str:
        return "dataset" if self.datasets else "document"


class PolicyExcept(_Model):
    users: list[str] = Field(default_factory=list)
    roles: list[str] = Field(default_factory=list)


class PolicyStatement(_Model):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    id: str = Field(pattern=_STATEMENT_ID)
    description: str = ""
    effect: Literal["allow", "deny"]
    subjects: PolicySubjects = Field(default_factory=PolicySubjects)
    resources: PolicyResources
    actions: list[str] = Field(default_factory=list, description="Capabilities covered; empty = every read action")
    conditions: list[PolicyCondition] = Field(default_factory=list, max_length=20)
    rows: RowScope | None = None
    except_: PolicyExcept | None = Field(default=None, alias="except")
    expires: date | None = None
    reason: str | None = Field(default=None, max_length=500)
    scope: Literal["all_tenants"] | None = Field(
        default=None,
        description="Only for security.policies when tenant governance is configured: an explicit cross-tenant "
        "baseline, which may only deny (narrow), never grant.",
    )

    @model_validator(mode="after")
    def _check(self) -> PolicyStatement:
        if self.rows is not None and (self.resources.kind != "dataset" or self.resources.columns):
            raise ValueError(f"statement '{self.id}': rows apply to dataset statements without columns")
        if self.except_ is not None and self.effect != "deny":
            raise ValueError(f"statement '{self.id}': except is only valid on deny statements")
        if (self.subjects.users or self.expires) and not self.reason:
            raise ValueError(f"statement '{self.id}': individual grants and expiring statements need a reason")
        if self.scope == "all_tenants" and self.effect != "deny":
            raise ValueError(
                f"statement '{self.id}': scope all_tenants is a cross-tenant baseline and may only deny; "
                "put allow statements in security.tenants.<id>.policies"
            )
        if self.resources.kind == "dataset" and any(c.label for c in self.conditions):
            raise ValueError(f"statement '{self.id}': label conditions only apply to documents")
        return self


class HostAuthorizationConfig(_Model):
    """Optional host-application authorization callback (policy model 2). It can only narrow access."""

    url: str
    secret: SecretStr
    timeout_ms: int = Field(default=500, ge=50, le=10_000)
    batch_size: int = Field(default=100, ge=1, le=1000)
    sources: list[str] = Field(default_factory=list, description="Sources whose documents require the check")
    datasets: list[str] = Field(default_factory=list, description="Datasets that require the check")

    @field_validator("url")
    @classmethod
    def _url(cls, v: str) -> str:
        if not re.match(r"^https?://", v):
            raise ValueError("host_authorization.url must start with http:// or https://")
        return v

    @model_validator(mode="after")
    def _check(self) -> HostAuthorizationConfig:
        if len(self.secret.get_secret_value()) < 32:
            raise ValueError("host_authorization.secret must be at least 32 characters")
        if not self.sources and not self.datasets:
            raise ValueError("host_authorization needs at least one source or dataset to apply to")
        return self


# ---------------------------------------------------------------- identity providers (G1)

IDP_ALGORITHMS = ("RS256", "RS384", "RS512", "PS256", "PS384", "PS512", "ES256", "ES384", "ES512")
_CLAIM_REF = r"^(/[^\s]{1,255}|[^\s/][^\s]{0,254})$"
_ATTR_NAME = r"^[a-zA-Z][a-zA-Z0-9_]{0,63}$"
_LOOPBACK = {"localhost", "127.0.0.1", "::1"}


def _is_loopback(host: str) -> bool:
    if host in _LOOPBACK:
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


class ClaimMapping(_Model):
    """How a provider's verified claims become WebMind's canonical principal. A claim reference is a top-level
    claim name (``department``, ``https://example.org/roles``) or, when it starts with ``/``, a JSON pointer into
    nested claims (``/realm_access/roles``). Claims that are not mapped here never reach authorization."""

    subject: str = Field(default="sub", pattern=_CLAIM_REF)
    tenant: str | None = Field(
        default=None,
        pattern=_CLAIM_REF,
        description="Optional claim that must be present and equal the provider's tenant (a cross-check; the "
        "tenant is bound by the provider's configuration, never taken from the token alone).",
    )
    roles: str | None = Field(default="roles", pattern=_CLAIM_REF)
    role_map: dict[str, str] | None = Field(
        default=None,
        description="Provider role/group value -> WebMind role of this tenant. When set, unmapped values are "
        "dropped; several values may map to one role.",
    )
    groups: str | None = Field(default=None, pattern=_CLAIM_REF, description="Becomes the `groups` attribute")
    email: str | None = Field(default=None, pattern=_CLAIM_REF)
    name: str | None = Field(default=None, pattern=_CLAIM_REF)
    attributes: dict[str, str] = Field(
        default_factory=dict, description="WebMind attribute name -> claim reference (the only trusted attributes)"
    )
    required: list[Literal["tenant", "roles", "groups", "email", "name"]] = Field(
        default_factory=list, description="Mapped claims that must be present (an empty list or string is present)"
    )

    @model_validator(mode="after")
    def _check(self) -> ClaimMapping:
        for name, ref in self.attributes.items():
            if not re.match(_ATTR_NAME, name):
                raise ValueError(f"claims.attributes: invalid attribute name '{name}'")
            if name == "groups":
                raise ValueError("claims.attributes: 'groups' is reserved; map it with claims.groups")
            if not re.match(_CLAIM_REF, ref):
                raise ValueError(f"claims.attributes.{name}: invalid claim reference '{ref}'")
        for field in self.required:
            if getattr(self, field) is None:
                raise ValueError(f"claims.required names '{field}', but claims.{field} is not mapped")
        if self.role_map is not None and self.roles is None and self.groups is None:
            raise ValueError("claims.role_map needs claims.roles or claims.groups to map from")
        return self


class IdentityProviderConfig(_Model):
    """A tenant's trusted identity provider: tokens are verified with its JWKS keys only."""

    id: str = Field(pattern=_ID_PATTERN)
    issuer: str = Field(min_length=1, max_length=500, description="Exact `iss` value")
    audiences: list[str] = Field(min_length=1, max_length=10, description="Accepted `aud` values")
    algorithms: list[Literal[IDP_ALGORITHMS]] = Field(  # type: ignore[valid-type]
        min_length=1, description="Explicit allowlist (asymmetric only; `none` and HS* are never accepted)"
    )
    jwks_url: str | None = Field(default=None, max_length=1000)
    jwks_file: str | None = Field(default=None, description="A static JWKS file (offline or pinned keys)")
    jwks_hosts: list[str] = Field(
        default_factory=list, description="Hosts jwks_url may use besides the issuer's own host"
    )
    jwks_cache_seconds: int = Field(default=900, ge=60, le=86400)
    jwks_refresh_min_seconds: int = Field(
        default=60, ge=0, le=3600, description="Minimum interval between refreshes triggered by an unknown key id"
    )
    jwks_timeout_ms: int = Field(default=2000, ge=100, le=10000)
    require_kid: bool = Field(default=True, description="Tokens must name their key (`kid`)")
    leeway_seconds: int = Field(default=30, ge=0, le=300)
    max_token_lifetime_seconds: int = Field(default=3600, ge=60, le=86400)
    claims: ClaimMapping = Field(default_factory=ClaimMapping)

    @model_validator(mode="after")
    def _check(self) -> IdentityProviderConfig:
        if (self.jwks_url is None) == (self.jwks_file is None):
            raise ValueError(f"identity provider '{self.id}': set exactly one of jwks_url or jwks_file")
        if self.jwks_url is not None:
            u = urlsplit(self.jwks_url)
            host = (u.hostname or "").lower()
            if u.scheme not in ("https", "http") or not host:
                raise ValueError(f"identity provider '{self.id}': jwks_url must be an absolute https URL")
            if u.scheme == "http" and not _is_loopback(host):
                raise ValueError(f"identity provider '{self.id}': jwks_url must use https (http only on loopback)")
            if u.username or u.password or u.fragment:
                raise ValueError(f"identity provider '{self.id}': jwks_url must not carry credentials or a fragment")
            try:
                ip = ipaddress.ip_address(host)
            except ValueError:
                ip = None
            if ip is not None and not ip.is_loopback and not ip.is_global:
                raise ValueError(
                    f"identity provider '{self.id}': jwks_url points at a private, link-local or reserved address"
                )
            issuer_host = (urlsplit(self.issuer).hostname or "").lower()
            allowed = {issuer_host, *(h.lower() for h in self.jwks_hosts)}
            if host not in allowed and not _is_loopback(host):
                raise ValueError(
                    f"identity provider '{self.id}': jwks_url host '{host}' is neither the issuer's host nor listed "
                    "in jwks_hosts"
                )
        return self

    @property
    def uses_http(self) -> bool:
        return self.jwks_url is not None and self.jwks_url.startswith("http://")


class TenantIdentity(_Model):
    """How a tenant's users authenticate (G1): its own identity providers."""

    providers: list[IdentityProviderConfig] = Field(default_factory=list)
    allow_shared_secret: bool = Field(
        default=False,
        description="Migration only: also accept shared-key tokens (security.authentication.jwt) for this tenant",
    )


class TenantGovernance(_Model):
    """A tenant's own governance (policy model 2). ``roles`` is the tenant's role namespace: it replaces (never
    merges with) ``security.roles`` for that tenant; omit it to share ``security.roles``. ``policies`` apply only to
    this tenant's principals and resources."""

    roles: dict[str, RoleConfig] | None = None
    policies: list[PolicyStatement] = Field(default_factory=list)
    identity: TenantIdentity | None = None

    @model_validator(mode="after")
    def _check(self) -> TenantGovernance:
        for st in self.policies:
            if st.scope is not None:
                raise ValueError(f"statement '{st.id}': scope is only valid in security.policies")
        return self


class SecurityConfig(_Model):
    authentication: AuthenticationConfig = Field(default_factory=AuthenticationConfig)
    authorization: Literal["enabled"] = "enabled"
    read_only_default: bool = True
    roles: dict[str, RoleConfig] = Field(default_factory=_default_roles)
    policies: list[PolicyStatement] = Field(
        default_factory=list, description="Governance statements (policy_model: 2 only)"
    )
    host_authorization: HostAuthorizationConfig | None = Field(
        default=None, description="Host-application authorization callback (policy_model: 2 only)"
    )
    tenants: dict[str, TenantGovernance] = Field(
        default_factory=dict, description="Tenant-scoped governance (policy_model: 2 only); enables tenant mode"
    )

    @field_validator("tenants")
    @classmethod
    def _tenant_ids(cls, v: dict[str, TenantGovernance]) -> dict[str, TenantGovernance]:
        for tid in v:
            if not re.match(_ID_PATTERN, tid):
                raise ValueError(f"security.tenants: invalid tenant id '{tid}'")
        return v

    def roles_for(self, tenant_id: str | None) -> dict[str, RoleConfig]:
        """The role namespace of ``tenant_id``: its own roles when it defines them, else ``security.roles``."""
        block = self.tenants.get(tenant_id) if tenant_id is not None else None
        return block.roles if block is not None and block.roles is not None else self.roles

    @field_validator("read_only_default")
    @classmethod
    def _read_only(cls, v: bool) -> bool:
        if not v:
            raise ValueError(
                "read_only_default: false is not supported in WebMind 0.1 — source write "
                "operations are not implemented and read-only mode is a security boundary"
            )
        return v

    @model_validator(mode="after")
    def _check_roles(self) -> SecurityConfig:
        namespaces = [("security.roles", self.roles)] + [
            (f"security.tenants.{t}.roles", b.roles) for t, b in self.tenants.items() if b.roles is not None
        ]
        for where, roles in namespaces:
            for name, role in roles.items():
                for parent in role.inherits:
                    if parent in roles:
                        continue
                    elsewhere = [w for w, r in namespaces if w != where and parent in r]
                    if elsewhere:
                        raise ValueError(
                            f"{where}: role '{name}' inherits '{parent}', which is only defined in {elsewhere[0]}; "
                            "roles cannot inherit across tenants"
                        )
                    raise ValueError(f"role '{name}' inherits unknown role '{parent}'")
        if not self.tenants:  # with tenant governance, anonymous roles are checked against the default tenant
            for r in self.authentication.anonymous_roles:
                if r not in self.roles:
                    raise ValueError(f"anonymous role '{r}' is not defined in security.roles")
        return self


# ----------------------------------------------------------------------- sources


class PathAccessRule(_Model):
    pattern: str = Field(description="Regular expression matched against the resource URI/path")
    access: AccessRule

    @field_validator("pattern")
    @classmethod
    def _compile(cls, v: str) -> str:
        re.compile(v)
        return v


class SyncSchedule(_Model):
    interval_minutes: int | None = Field(default=None, ge=1)


class _SourceBase(_Model):
    """Fields every configured source (a connection of some connector type) has. Connector types extend it with
    ``type: Literal["<name>"]`` and their own settings (see ``core/connector_registry.py``)."""

    type: str
    id: str = Field(pattern=_ID_PATTERN)
    tenant: str | None = Field(default=None, pattern=_ID_PATTERN)
    access: AccessRule = Field(default_factory=lambda: AccessRule(visibility="public"))
    path_rules: list[PathAccessRule] = Field(default_factory=list)
    sync: SyncSchedule = Field(default_factory=SyncSchedule)
    webhook_secret: SecretStr | None = None


class WebsiteSourceConfig(_SourceBase):
    type: Literal["website"]
    url: str
    use_sitemap: bool = True
    crawl: bool = True
    max_pages: int = Field(default=500, ge=1, le=100_000)
    max_depth: int = Field(default=5, ge=0, le=50)
    include: list[str] = Field(default_factory=list)
    exclude: list[str] = Field(default_factory=list)
    respect_robots_txt: bool = True
    request_delay_seconds: float = Field(default=0.2, ge=0)
    timeout_seconds: float = Field(default=20.0, gt=0)
    user_agent: str = "WebMindBot/0.1 (+self-hosted; https://github.com/kowshikramtg/WebMind)"
    headers: dict[str, str] = Field(default_factory=dict)
    allow_private_network: bool | None = Field(
        default=None,
        description="Whether the crawler may connect to private, loopback or link-local addresses. Unset: "
        "allowed only when `url` itself is localhost or a private IP literal; otherwise every connection must "
        "go to a public address (protects against redirects and DNS answers pointing at internal services).",
    )

    @field_validator("url")
    @classmethod
    def _url(cls, v: str) -> str:
        if not re.match(r"^https?://", v):
            raise ValueError("website url must start with http:// or https://")
        return v


class FilesystemSourceConfig(_SourceBase):
    type: Literal["filesystem"]
    path: str
    patterns: list[str] = Field(default_factory=lambda: ["**/*.html", "**/*.md", "**/*.txt", "**/*.pdf"])
    exclude: list[str] = Field(default_factory=list)
    base_url: str | None = Field(
        default=None, description="Public URL that maps to `path`, used to build citation links"
    )
    follow_symlinks: bool = Field(
        default=True,
        description="Index files that are symbolic links when their target stays inside `path` (and is not hidden or "
        "excluded). Links that lead outside `path` are never followed. False: skip every symbolic link.",
    )
    allow_mass_deletion: bool = Field(
        default=False,
        description="By default a sync that would delete every indexed file, or more than half of at least ten, is "
        "refused (an unmounted share or a wrong path looks like an empty folder). Set true to accept such a deletion.",
    )
    document_metadata: Literal["trust", "narrow", "ignore"] = Field(
        default="trust",
        description='What a document may declare about itself (HTML `<meta name="webmind:acl:*|webmind:label:*">`). '
        "trust: its ACL narrows access and its labels feed policy conditions (the long-standing behaviour); "
        "narrow: only the ACL is read (it can only restrict); ignore: nothing is read. Access is never granted by "
        "a file's path, name or content: only by this source's `access`/`path_rules` and the policy.",
    )

    @field_validator("patterns", "exclude")
    @classmethod
    def _relative_patterns(cls, v: list[str]) -> list[str]:
        for pat in v:
            norm = pat.replace("\\", "/")
            if norm.startswith("/") or re.match(r"^[A-Za-z]:", norm) or ".." in norm.split("/"):
                raise ValueError(f"pattern {pat!r} must be relative to `path` and must not contain '..'")
        return v


# Public names for connector types defined outside this module (plugins, ingestion/connectors/*).
SourceBase = _SourceBase
ConfigModel = _Model


def _source_from_registry(value: Any) -> Any:
    """Validate a source with its connector type's configuration model (looked up in the registry)."""
    if isinstance(value, _SourceBase) or not isinstance(value, dict):
        return value
    from webmind.core import connector_registry

    kind = value.get("type")
    spec = connector_registry.get(kind) if isinstance(kind, str) else None
    if spec is None:
        known = ", ".join(t.type for t in connector_registry.all_types())
        failed = connector_registry.plugin_errors()
        extra = f"; plugins that failed to load: {', '.join(failed)}" if failed else ""
        raise ValueError(f"unknown source type {kind!r} (known: {known}){extra}")
    try:
        return spec.model().model_validate(value)
    except ValidationError as exc:
        where = value.get("id", "?")
        details = "; ".join(f"{'.'.join(str(x) for x in e['loc']) or kind}: {e['msg']}" for e in exc.errors())
        raise ValueError(f"source '{where}' ({kind}): {details}") from None


# A source of any registered connector type. Serialized with its own model's fields.
SourceConfig = Annotated[SerializeAsAny[_SourceBase], BeforeValidator(_source_from_registry)]


# ---------------------------------------------------------------------- datasets


class ColumnConfig(_Model):
    name: str = Field(pattern=r"^[A-Za-z_][A-Za-z0-9_]{0,62}$")
    type: Literal["string", "integer", "number", "date", "datetime", "boolean"] = "string"
    description: str | None = None
    label: str | None = None
    filterable: bool = True
    groupable: bool = False
    aggregatable: bool = False
    values: list[str] | None = Field(
        default=None, description="Known categorical values; helps natural-language filter extraction"
    )
    access: AccessRule | None = Field(
        default=None,
        description="Field-level access. If set, only principals admitted by this rule may reference the column "
        "at all (select, filter, group, aggregate, order, date range). Unset = same as the dataset.",
    )


class RowFilterConfig(_Model):
    """Mandatory row-level filter applied to every query against a dataset.

    The column must equal the principal's attribute ``equals_attribute``. Principals that
    hold one of ``unless_roles`` are exempt. If the principal lacks the attribute, the
    filter matches nothing (deny-by-default).
    """

    column: str
    equals_attribute: str
    unless_roles: list[str] = Field(default_factory=list)
    applies_to: Literal["all_queries", "protected_fields"] = Field(
        default="all_queries",
        description="'protected_fields' enforces this filter only for raw-row queries and for queries that read a "
        "column with its own `access` rule; aggregates over unprotected columns are dataset-wide.",
    )


class DateWindowConfig(_Model):
    """Restrict queryable dates using principal attributes (ISO dates)."""

    from_attribute: str | None = None
    to_attribute: str | None = None
    unless_roles: list[str] = Field(default_factory=list)
    applies_to: Literal["all_queries", "protected_fields"] = "all_queries"


class DatasetConfig(_Model):
    id: str = Field(pattern=_ID_PATTERN)
    tenant: str | None = Field(default=None, pattern=_ID_PATTERN)
    description: str = ""
    synonyms: list[str] = Field(default_factory=list)
    connection: str = Field(description="SQLAlchemy URL; should use a read-only database role")
    table: str = Field(pattern=r"^[A-Za-z_][A-Za-z0-9_]{0,62}(\.[A-Za-z_][A-Za-z0-9_]{0,62})?$")
    columns: list[ColumnConfig]
    date_column: str | None = None
    tenant_column: str | None = None
    row_filters: list[RowFilterConfig] = Field(default_factory=list)
    date_window: DateWindowConfig | None = None
    access: AccessRule = Field(default_factory=AccessRule)
    max_rows: int = Field(default=1000, ge=1, le=100_000)
    timeout_seconds: float = Field(default=10.0, gt=0, le=300)

    @model_validator(mode="after")
    def _check(self) -> DatasetConfig:
        names = [c.name for c in self.columns]
        if len(set(names)) != len(names):
            raise ValueError(f"dataset '{self.id}' has duplicate column names")
        for ref in [self.date_column, self.tenant_column, *[f.column for f in self.row_filters]]:
            if ref is not None and ref not in names:
                raise ValueError(f"dataset '{self.id}' references unknown column '{ref}'")
        if self.date_column:
            col = next(c for c in self.columns if c.name == self.date_column)
            if col.type not in ("date", "datetime"):
                raise ValueError(f"dataset '{self.id}': date_column must be of type date or datetime")
        return self

    def column(self, name: str) -> ColumnConfig | None:
        return next((c for c in self.columns if c.name == name), None)


# ------------------------------------------------------------------------- root


class OrchestrationConfig(_Model):
    engine: Literal["native", "langgraph"] = "native"
    max_tool_calls: int = Field(default=4, ge=1, le=16)
    history_turns: int = Field(default=6, ge=0, le=50)


class TelemetryConfig(_Model):
    """Telemetry is off by default and never sent to a WebMind-operated service."""

    enabled: bool = False
    otlp_endpoint: str | None = None


# Configuration contract. Version 1 is the 0.1 configuration schema; policy model 1 is the 0.1 access-rule
# semantics. A key that is absent means 1; an explicit value must be a supported whole number.
SUPPORTED_CONFIG_VERSIONS: tuple[int, ...] = (1,)
SUPPORTED_POLICY_MODELS: tuple[int, ...] = (1, 2)
_WHOLE_NUMBER = re.compile(r"\s*([0-9]+)\s*")


def _contract_number(key: str, value: Any) -> int:
    """Whole numbers only. Digit strings are accepted because ``${ENV}`` substitution always yields text;
    booleans, floats, null and anything else are rejected rather than coerced."""
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        raise ValueError(f"`{key}` must be a whole number such as 1, not {value!r}")
    if isinstance(value, str):
        m = _WHOLE_NUMBER.fullmatch(value)
        if m is None:
            raise ValueError(f"`{key}` must be a whole number such as 1, not {value!r}")
        return int(m.group(1))
    return value


def _role_cycle(roles: dict[str, RoleConfig]) -> list[str] | None:
    """A circular inheritance chain (``a -> b -> a``), or None."""
    state: dict[str, int] = {}
    stack: list[str] = []

    def visit(r: str) -> list[str] | None:
        state[r] = 1
        stack.append(r)
        for parent in roles[r].inherits:
            if parent not in roles:
                continue
            if state.get(parent) == 1:
                return [*stack[stack.index(parent) :], parent]
            if parent not in state:
                found = visit(parent)
                if found:
                    return found
        stack.pop()
        state[r] = 2
        return None

    for name in sorted(roles):
        if name not in state:
            found = visit(name)
            if found:
                return found
    return None


class WebMindConfig(_Model):
    version: int = Field(
        default=1,
        description="Configuration schema version. Absent means 1, the only version this WebMind supports.",
    )
    policy_model: int = Field(
        default=1,
        description="Access-policy semantics: 1 (0.1 rules) or 2 (governance engine v2). Absent means 1.",
    )
    app: AppConfig = Field(default_factory=AppConfig)
    server: ServerConfig = Field(default_factory=ServerConfig)
    database: DatabaseConfig = Field(default_factory=DatabaseConfig)
    vector_store: VectorStoreConfig = Field(default_factory=VectorStoreConfig)
    object_store: ObjectStoreConfig = Field(default_factory=ObjectStoreConfig)
    llm: LLMConfig = Field(default_factory=LLMConfig)
    embeddings: EmbeddingsConfig = Field(default_factory=EmbeddingsConfig)
    retrieval: RetrievalConfig = Field(default_factory=RetrievalConfig)
    ingestion: IngestionConfig = Field(default_factory=IngestionConfig)
    retention: RetentionConfig = Field(default_factory=RetentionConfig)
    synchronization: SynchronizationConfig = Field(default_factory=SynchronizationConfig)
    security: SecurityConfig = Field(default_factory=SecurityConfig)
    orchestration: OrchestrationConfig = Field(default_factory=OrchestrationConfig)
    telemetry: TelemetryConfig = Field(default_factory=TelemetryConfig)
    sources: list[SourceConfig] = Field(default_factory=list)
    datasets: list[DatasetConfig] = Field(default_factory=list)

    # Directory the config file was loaded from; relative paths resolve against it.
    base_dir: str = Field(default=".", exclude=True)

    @field_validator("version", mode="before")
    @classmethod
    def _version(cls, value: Any) -> int:
        n = _contract_number("version", value)
        if n not in SUPPORTED_CONFIG_VERSIONS:
            supported = ", ".join(map(str, SUPPORTED_CONFIG_VERSIONS))
            why = (
                "configuration versions start at 1"
                if n < 1
                else "it was written for a newer WebMind: upgrade WebMind, or write the file for version 1"
            )
            raise ValueError(f"configuration `version: {n}` is not supported (supported: {supported}); {why}")
        return n

    @field_validator("policy_model", mode="before")
    @classmethod
    def _policy_model(cls, value: Any) -> int:
        n = _contract_number("policy_model", value)
        if n not in SUPPORTED_POLICY_MODELS:
            supported = ", ".join(map(str, SUPPORTED_POLICY_MODELS))
            why = "this WebMind implements policy models 1 and 2" if n > 1 else "policy models start at 1"
            raise ValueError(
                f"`policy_model: {n}` is not supported (supported: {supported}); {why}. "
                "Remove the key (model 1) or set `policy_model: 1` or `2`"
            )
        return n

    @model_validator(mode="after")
    def _check(self) -> WebMindConfig:
        ids = [s.id for s in self.sources]
        if len(set(ids)) != len(ids):
            raise ValueError("source ids must be unique")
        dids = [d.id for d in self.datasets]
        if len(set(dids)) != len(dids):
            raise ValueError("dataset ids must be unique")
        if self.vector_store.provider == "pgvector" and not self.database.url.startswith("postgresql"):
            raise ValueError("vector_store.provider 'pgvector' requires a postgresql database.url")
        if self.app.environment == "production":
            if "*" in self.server.cors_origins:
                raise ValueError("server.cors_origins must not contain '*' in production")
        self._check_governance()
        self._check_identity()
        self._check_sources()
        return self

    def _check_sources(self) -> None:
        """Connector-type checks that need the whole configuration (e.g. features that need policy model 2)."""
        from webmind.core import connector_registry

        for src in self.sources:
            spec = connector_registry.get(src.type)
            if spec is not None:
                spec.validate_in(self, src)

    # -- identity providers (G1) ---------------------------------------------------
    def identity_providers(self) -> list[tuple[str, IdentityProviderConfig]]:
        """Every configured identity provider with the tenant it is bound to."""
        return [
            (t, idp)
            for t, block in sorted(self.security.tenants.items())
            if block.identity is not None
            for idp in block.identity.providers
        ]

    def _check_identity(self) -> None:
        auth = self.security.authentication
        idps = self.identity_providers()
        if auth.mode == "host_application" and not auth.jwt.enabled and not idps:
            raise ValueError(
                "security.authentication.jwt.enabled is false and no tenant configures identity providers: "
                "no token could ever be accepted"
            )
        if not idps:
            return
        if auth.mode != "host_application":
            raise ValueError("identity providers need security.authentication.mode: host_application")
        ids = [idp.id for _, idp in idps]
        dupes = sorted({i for i in ids if ids.count(i) > 1})
        if dupes:
            raise ValueError(f"identity provider ids must be unique: {', '.join(dupes)}")
        seen: dict[tuple[str, str], str] = {}
        for tenant, idp in idps:
            for aud in idp.audiences:
                other = seen.get((idp.issuer, aud))
                if other is not None:
                    raise ValueError(
                        f"identity providers '{other}' and '{idp.id}' both accept issuer '{idp.issuer}' with audience "
                        f"'{aud}': a token could not be bound to exactly one tenant"
                    )
                seen[(idp.issuer, aud)] = idp.id
            if auth.jwt.enabled and auth.jwt.issuer is not None and auth.jwt.issuer == idp.issuer:
                raise ValueError(
                    f"security.authentication.jwt.issuer equals identity provider '{idp.id}' issuer; shared-key "
                    "tokens and provider tokens must be distinguishable"
                )
            if self.app.environment == "production" and idp.uses_http:
                raise ValueError(f"identity provider '{idp.id}': plain-http jwks_url is not allowed in production")
            namespace = self.security.roles_for(tenant)
            for value, role in (idp.claims.role_map or {}).items():
                if role not in namespace:
                    raise ValueError(
                        f"identity provider '{idp.id}' (tenant '{tenant}'): role_map maps '{value}' to unknown role "
                        f"'{role}' (only roles of tenant '{tenant}' can be mapped)"
                    )

    @property
    def tenant_mode(self) -> bool:
        """Tenant-scoped governance is configured (``security.tenants``)."""
        return bool(self.security.tenants)

    def known_tenants(self) -> set[str]:
        return (
            {self.app.default_tenant}
            | {self.tenant_of(s) for s in self.sources}
            | {self.tenant_of(d) for d in self.datasets}
            | set(self.security.tenants)
        )

    def _check_governance(self) -> None:
        sec = self.security
        if self.policy_model == 1:
            # Never ignore v2 rules silently: ignoring a deny statement would widen access.
            if sec.policies or sec.host_authorization is not None or sec.tenants:
                raise ValueError(
                    "security.policies, security.host_authorization and security.tenants need `policy_model: 2`; "
                    "with policy model 1 they would be ignored, so the configuration is rejected instead"
                )
            return
        namespaces = [("security.roles", sec.roles)] + [
            (f"security.tenants.{t}.roles", b.roles) for t, b in sec.tenants.items() if b.roles is not None
        ]
        for where, roles in namespaces:
            cycle = _role_cycle(roles)
            if cycle:
                raise ValueError(f"policy model 2 rejects circular role inheritance in {where}: {' -> '.join(cycle)}")
        scoped = [(None, st) for st in sec.policies] + [(t, st) for t, b in sec.tenants.items() for st in b.policies]
        ids = [st.id for _, st in scoped]
        dupes = sorted({i for i in ids if ids.count(i) > 1})
        if dupes:
            raise ValueError(f"policy statement ids must be unique across all scopes: {', '.join(dupes)}")
        if self.tenant_mode:
            self._check_tenant_scopes(scoped)
        source_ids = {s.id for s in self.sources}
        datasets = {d.id: d for d in self.datasets}
        for _, st in scoped:
            for sid in st.resources.sources:
                if sid not in source_ids:
                    raise ValueError(f"statement '{st.id}' names unknown source '{sid}'")
            for did in st.resources.datasets:
                if did not in datasets:
                    raise ValueError(f"statement '{st.id}' names unknown dataset '{did}'")
                for col in st.resources.columns:
                    if datasets[did].column(col) is None:
                        raise ValueError(f"statement '{st.id}' names unknown column '{did}.{col}'")
                if st.rows:
                    for pred in [*st.rows.any, *st.rows.all]:
                        if datasets[did].column(pred.column) is None:
                            raise ValueError(
                                f"statement '{st.id}' row predicate names unknown column '{did}.{pred.column}'"
                            )
        ha = sec.host_authorization
        if ha is not None:
            for sid in ha.sources:
                if sid not in source_ids:
                    raise ValueError(f"host_authorization names unknown source '{sid}'")
            for did in ha.datasets:
                if did not in datasets:
                    raise ValueError(f"host_authorization names unknown dataset '{did}'")

    def _check_tenant_scopes(self, scoped: list[tuple[str | None, PolicyStatement]]) -> None:
        """Tenant mode: no ambiguous global statements, no cross-tenant references."""
        sec = self.security
        for r in sec.authentication.anonymous_roles:  # anonymous visitors belong to the default tenant
            if r not in sec.roles_for(self.app.default_tenant):
                raise ValueError(
                    f"anonymous role '{r}' is not defined in the default tenant's roles ('{self.app.default_tenant}')"
                )
        sources = {s.id: self.tenant_of(s) for s in self.sources}
        datasets = {d.id: self.tenant_of(d) for d in self.datasets}

        def owner_of_role(name: str, tenant: str) -> str | None:
            """Where a role name is defined, if not in ``tenant``'s namespace (for cross-tenant errors)."""
            if name in sec.roles_for(tenant):
                return None
            for t in sorted(sec.tenants):
                if t != tenant and name in sec.roles_for(t):
                    return f"tenant '{t}'"
            return None

        for tenant, st in scoped:
            if tenant is None:
                if st.scope != "all_tenants":
                    raise ValueError(
                        f"statement '{st.id}' in security.policies has no scope while security.tenants is configured; "
                        "move it to security.tenants.<id>.policies, or mark it `scope: all_tenants` (deny only)"
                    )
                continue
            for sid in st.resources.sources:
                if sid in sources and sources[sid] != tenant:
                    raise ValueError(
                        f"statement '{st.id}' of tenant '{tenant}' names source '{sid}' of tenant '{sources[sid]}'"
                    )
            for did in st.resources.datasets:
                if did in datasets and datasets[did] != tenant:
                    raise ValueError(
                        f"statement '{st.id}' of tenant '{tenant}' names dataset '{did}' of tenant '{datasets[did]}'"
                    )
            for name in [*st.subjects.roles, *(st.except_.roles if st.except_ else [])]:
                other = owner_of_role(name, tenant)
                if other:
                    raise ValueError(
                        f"statement '{st.id}' of tenant '{tenant}' names role '{name}', which is only defined in {other}"
                    )
        # Rules on a tenant's sources and datasets may only name that tenant's roles.
        checks: list[tuple[str, str, list[str]]] = []
        for src in self.sources:
            t = self.tenant_of(src)
            checks.append((t, f"sources[{src.id}].access", src.access.roles))
            for i, pr in enumerate(src.path_rules):
                checks.append((t, f"sources[{src.id}].path_rules[{i}]", pr.access.roles))
        for ds in self.datasets:
            t = self.tenant_of(ds)
            checks.append((t, f"datasets[{ds.id}].access", ds.access.roles))
            for c in ds.columns:
                if c.access is not None:
                    checks.append((t, f"datasets[{ds.id}].columns[{c.name}]", c.access.roles))
            for i, rf in enumerate(ds.row_filters):
                checks.append((t, f"datasets[{ds.id}].row_filters[{i}].unless_roles", rf.unless_roles))
            if ds.date_window is not None:
                checks.append((t, f"datasets[{ds.id}].date_window.unless_roles", ds.date_window.unless_roles))
        for tenant, where, names in checks:
            for name in names:
                other = owner_of_role(name, tenant)
                if other:
                    raise ValueError(
                        f"{where} (tenant '{tenant}') names role '{name}', which is only defined in {other}; "
                        "rules cannot reference another tenant's roles"
                    )

    # -- helpers -------------------------------------------------------------
    def resolve_path(self, p: str) -> Path:
        path = Path(p)
        return path if path.is_absolute() else (Path(self.base_dir) / path).resolve()

    def source(self, source_id: str) -> SourceConfig:
        for s in self.sources:
            if s.id == source_id:
                return s
        raise KeyError(source_id)

    def dataset(self, dataset_id: str) -> DatasetConfig:
        for d in self.datasets:
            if d.id == dataset_id:
                return d
        raise KeyError(dataset_id)

    def tenant_of(self, item: _SourceBase | DatasetConfig) -> str:
        return item.tenant or self.app.default_tenant


# ----------------------------------------------------------------------- loading


def _substitute_env(value: Any, missing: list[str]) -> Any:
    if isinstance(value, str):

        def repl(m: re.Match[str]) -> str:
            name, default = m.group(1), m.group(2)
            if name in os.environ:
                return os.environ[name]
            if default is not None:
                return default
            missing.append(name)
            return ""

        out = _ENV_PATTERN.sub(repl, value)
        return out
    if isinstance(value, dict):
        return {k: _substitute_env(v, missing) for k, v in value.items()}
    if isinstance(value, list):
        return [_substitute_env(v, missing) for v in value]
    return value


def _drop_empty_secrets(data: Any) -> Any:
    """Treat empty strings produced by unset optional env vars as 'not configured'."""
    if isinstance(data, dict):
        return {k: _drop_empty_secrets(v) for k, v in data.items() if v != ""}
    if isinstance(data, list):
        return [_drop_empty_secrets(v) for v in data]
    return data


def load_dotenv(path: Path) -> None:
    """Minimal .env loader (KEY=VALUE lines). Existing environment variables win."""
    if not path.is_file():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, val = line.partition("=")
        key = key.strip().removeprefix("export ").strip()
        val = val.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = val


def config_from_dict(data: dict[str, Any], base_dir: str | Path = ".") -> WebMindConfig:
    """Validate a configuration mapping (``${VAR}`` substitution included). Delegates to ConfigService."""
    from webmind.core.config_service import ConfigService

    return ConfigService.build(data, base_dir)


def load_config(path: str | Path | None = None) -> WebMindConfig:
    """Load configuration from ``path`` (or $WEBMIND_CONFIG, or ./webmind.yaml). Delegates to ConfigService,
    which also merges ``webmind.d/`` fragments, ``!include`` files and ``WEBMIND__`` overrides when present."""
    from webmind.core.config_service import ConfigService

    return ConfigService(path).load().config


def parse_iso_date(value: Any) -> date | None:
    if value is None or value == "":
        return None
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None
