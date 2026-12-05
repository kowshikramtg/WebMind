"""Identity propagation from the host application.

The host application authenticates its users (sessions, OAuth2/OIDC, SSO — whatever it
already uses) and passes WebMind a short-lived signed JWT describing the user. WebMind
verifies the signature and expiry and derives a :class:`Principal` from the claims.

WebMind never accepts identity from unsigned request fields, and an *invalid* token is
always rejected — it never silently downgrades to anonymous access.

Two token paths, one choke point (:meth:`IdentityVerifier.verify`), one canonical :class:`Principal`:

- **Tenant identity providers (G1)** — ``security.tenants.<id>.identity.providers``. The token's ``iss`` (and
  ``aud``) select exactly one configured provider; the token is then verified with *that provider's* JWKS keys,
  issuer, audiences and algorithm allowlist only, and the principal's tenant is the provider's tenant (bound by
  configuration; a mapped tenant claim can only confirm it). Only mapped claims reach the principal. A token whose
  issuer belongs to a provider is never tried against another provider or the shared key.
- **Shared key (0.1 behaviour)** — ``security.authentication.jwt``: a host-minted token verified with the shared
  secret or public key. A tenant with its own providers accepts it only with ``allow_shared_secret: true``.

Either way the result goes through tenant resolution (G3) and then the unchanged G2/G3 governance engine.
"""

from __future__ import annotations

import base64
import json
import re
import time
from collections.abc import Iterable
from pathlib import Path
from typing import Any

import jwt

from webmind.core.config import AuthenticationConfig, IdentityProviderConfig
from webmind.core.errors import AuthenticationError
from webmind.core.types import Principal
from webmind.security.jwks import JwksKeySet
from webmind.security.policy import PolicyEngine

_TENANT_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_\-]{0,63}$")
_MAX_ROLES = 64
_MAX_ATTRS = 64
_MAX_VALUES = 256  # raw role/group/attribute list entries accepted from a provider claim
_MISSING = object()


def _pointer(claims: dict[str, Any], ref: str) -> Any:
    """Resolve a claim reference: a top-level claim name, or a JSON pointer (RFC 6901) when it starts with '/'."""
    if not ref.startswith("/"):
        return claims.get(ref, _MISSING)
    node: Any = claims
    for part in ref[1:].split("/"):
        part = part.replace("~1", "/").replace("~0", "~")
        if not isinstance(node, dict) or part not in node:
            return _MISSING
        node = node[part]
    return node


def _strings(value: Any, what: str) -> list[str]:
    """A string or a list of strings (deduplicated, order kept). Anything else is malformed: reject the token."""
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list) or len(value) > _MAX_VALUES or not all(isinstance(v, str) for v in value):
        raise AuthenticationError(f"invalid token: claim for {what} must be a string or a list of strings")
    return list(dict.fromkeys(v for v in value if v != ""))


def _no_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    keys = [k for k, _ in pairs]
    if len(set(keys)) != len(keys):
        raise AuthenticationError("invalid token: duplicate claim names")
    return dict(pairs)


def _check_unique_claims(token: str) -> None:
    """JSON parsers keep the last of duplicate keys; a token with duplicate claim names is ambiguous: reject it."""
    try:
        payload = token.split(".")[1]
        raw = base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4))
        json.loads(raw, object_pairs_hook=_no_duplicate_keys)
    except AuthenticationError:
        raise
    except Exception as exc:
        raise AuthenticationError("invalid token: malformed payload") from exc


class IdentityVerifier:
    def __init__(
        self,
        cfg: AuthenticationConfig,
        policy: PolicyEngine,
        *,
        default_tenant: str,
        base_dir: str = ".",
        tenants: frozenset[str] | None = None,
        providers: Iterable[tuple[str, IdentityProviderConfig]] = (),
        shared_key_tenants_denied: Iterable[str] = (),
        jwks_transport: Any = None,
    ) -> None:
        self.cfg = cfg
        self.policy = policy
        self.default_tenant = default_tenant
        # Tenant governance (security.tenants): the tenants the configuration knows. None = not in tenant mode.
        self.tenants = tenants
        # Tenant identity providers (G1): provider -> (tenant, config, key set)
        self.providers: dict[str, tuple[str, IdentityProviderConfig, JwksKeySet]] = {
            idp.id: (tenant, idp, JwksKeySet(idp, base_dir=base_dir, transport=jwks_transport))
            for tenant, idp in providers
        }
        self.provider_issuers = {idp.issuer for _, idp, _ in self.providers.values()}
        # Tenants with their own providers that do not (or no longer) accept shared-key tokens.
        self.shared_key_denied = frozenset(shared_key_tenants_denied)
        self._key: Any = None
        if cfg.mode == "host_application" and cfg.jwt.enabled:
            jcfg = cfg.jwt
            if any(a.startswith("HS") for a in jcfg.algorithms):
                assert jcfg.secret is not None  # validated by config
                self._key = jcfg.secret.get_secret_value()
            else:
                pk = jcfg.public_key or ""
                if "BEGIN" not in pk:
                    p = Path(pk)
                    if not p.is_absolute():
                        p = Path(base_dir) / p
                    pk = p.read_text(encoding="utf-8")
                self._key = pk

    def resolve_tenant(self, value: Any) -> str:
        """The tenant of a principal the caller has authenticated (a verified token claim, or a trusted in-process
        caller). Under tenant governance the tenant is mandatory and must be configured: a missing, malformed or
        unknown tenant is rejected, never defaulted (fail closed). Otherwise the default tenant applies, as before."""
        if value is None or value == "":
            if self.tenants is not None:
                raise AuthenticationError(
                    "tenant context required: tenant governance is configured, so every authenticated principal "
                    "must carry its tenant"
                )
            return self.default_tenant
        tenant = str(value)
        if not _TENANT_RE.match(tenant):
            raise AuthenticationError("invalid token: malformed tenant")
        if self.tenants is not None and tenant not in self.tenants:
            raise AuthenticationError(f"unknown tenant '{tenant}'")
        return tenant

    def anonymous(self) -> Principal:
        return self.policy.build_principal(
            tenant_id=self.default_tenant,
            user_id=None,
            roles=self.cfg.anonymous_roles,
            authenticated=False,
        )

    def verify(self, token: str | None) -> Principal:
        """The single authentication choke point (API, SDK ``verify_token``, CLI ``--token``)."""
        if not token:
            if self.cfg.allow_anonymous:
                return self.anonymous()
            raise AuthenticationError("authentication required")
        if self.cfg.mode != "host_application":
            raise AuthenticationError("token authentication is not enabled on this WebMind instance")
        if self.providers:
            idp = self._route(token)
            if idp is not None:
                return self._verify_provider(token, *idp)
        if self._key is None:
            raise AuthenticationError("invalid token: issuer is not a trusted identity provider")
        p = self._verify_shared(token)
        if p.tenant_id in self.shared_key_denied:
            raise AuthenticationError(
                f"invalid token: tenant '{p.tenant_id}' accepts tokens from its identity providers only"
            )
        return p

    # -- tenant identity providers (G1) -------------------------------------------------------------
    def _route(self, token: str) -> tuple[str, IdentityProviderConfig, JwksKeySet] | None:
        """Select the provider by the (unverified) issuer and audience. Selection is only routing: the selected
        provider then verifies issuer, audience and signature itself. A token whose issuer belongs to a provider never
        reaches another provider or the shared key."""
        try:
            unverified = jwt.decode(token, options={"verify_signature": False})
        except jwt.PyJWTError as exc:
            raise AuthenticationError(f"invalid token: {exc}") from exc
        iss = unverified.get("iss")
        if not isinstance(iss, str) or iss not in self.provider_issuers:
            return None
        aud = unverified.get("aud")
        auds = {aud} if isinstance(aud, str) else set(aud) if isinstance(aud, list) else set()
        matches = [
            entry for entry in self.providers.values() if entry[1].issuer == iss and auds & set(entry[1].audiences)
        ]
        if len(matches) != 1:
            raise AuthenticationError(
                "invalid token: audience not accepted by the issuer's identity provider"
                if not matches
                else "invalid token: ambiguous issuer and audience"
            )
        return matches[0]

    def _verify_provider(self, token: str, tenant: str, idp: IdentityProviderConfig, keys: JwksKeySet) -> Principal:
        try:
            header = jwt.get_unverified_header(token)
        except jwt.PyJWTError as exc:
            raise AuthenticationError(f"invalid token: {exc}") from exc
        alg = header.get("alg")
        if not isinstance(alg, str) or alg not in idp.algorithms:  # also rejects 'none' and HS*
            raise AuthenticationError("invalid token: signing algorithm not allowed for this identity provider")
        kid = header.get("kid")
        if kid is not None and not isinstance(kid, str):
            raise AuthenticationError("invalid token: malformed key id")
        key, key_alg = keys.key_for(kid)
        if key_alg is not None and key_alg != alg:
            raise AuthenticationError("invalid token: algorithm does not match the signing key")
        try:
            claims = jwt.decode(
                token,
                key,
                algorithms=[alg],
                audience=list(idp.audiences),
                issuer=idp.issuer,
                leeway=idp.leeway_seconds,
                options={"require": ["exp", "iat", "iss", "aud"]},
            )
        except jwt.PyJWTError as exc:
            raise AuthenticationError(f"invalid token: {exc}") from exc
        _check_unique_claims(token)
        iat, exp = claims.get("iat"), claims.get("exp")
        if not isinstance(iat, (int, float)) or not isinstance(exp, (int, float)):
            raise AuthenticationError("invalid token: iat/exp must be numeric")
        if exp - iat > idp.max_token_lifetime_seconds:
            raise AuthenticationError("invalid token: lifetime exceeds the configured maximum")
        if iat > time.time() + idp.leeway_seconds:
            raise AuthenticationError("invalid token: issued in the future")
        return self._canonical(tenant, idp, claims)

    def _canonical(self, tenant: str, idp: IdentityProviderConfig, claims: dict[str, Any]) -> Principal:
        """Verified claims -> canonical principal, through the provider's claim mapping only."""
        m = idp.claims

        def get(field: str, ref: str | None) -> Any:
            if ref is None:
                return _MISSING
            value = _pointer(claims, ref)
            if value is _MISSING and field in m.required:
                raise AuthenticationError(f"invalid token: required claim for {field} is missing")
            if value is None:  # JSON null is treated as missing, never as a value
                if field in m.required:
                    raise AuthenticationError(f"invalid token: required claim for {field} is missing")
                return _MISSING
            return value

        sub = _pointer(claims, m.subject)
        if isinstance(sub, bool) or not isinstance(sub, (str, int)) or str(sub) == "" or len(str(sub)) > 256:
            raise AuthenticationError("invalid token: missing or malformed subject")
        claimed_tenant = get("tenant", m.tenant)
        if m.tenant is not None:
            if claimed_tenant is _MISSING:
                raise AuthenticationError("invalid token: tenant claim is missing")
            if claimed_tenant != tenant:
                raise AuthenticationError("invalid token: tenant claim does not match the identity provider's tenant")
        tenant = self.resolve_tenant(tenant)  # G3: the bound tenant must be configured

        raw_roles = get("roles", m.roles)
        roles = [] if raw_roles is _MISSING else _strings(raw_roles, "roles")
        raw_groups = get("groups", m.groups)
        groups = None if raw_groups is _MISSING else _strings(raw_groups, "groups")
        if m.role_map is not None:
            source = roles if m.roles is not None else (groups or [])
            roles = list(dict.fromkeys(m.role_map[v] for v in source if v in m.role_map))
        if len(roles) > _MAX_ROLES:
            raise AuthenticationError("invalid token: too many roles")

        attrs: dict[str, Any] = {}
        for name, ref in m.attributes.items():
            value = _pointer(claims, ref)
            if value is _MISSING or value is None:
                continue  # missing: the attribute is absent, so conditions on it never match
            if isinstance(value, (str, int, float, bool)) or (
                isinstance(value, list)
                and len(value) <= _MAX_VALUES
                and all(isinstance(x, (str, int, float)) and not isinstance(x, bool) for x in value)
            ):
                attrs[name] = value
            else:  # dropping it could defeat a deny statement on that attribute: reject the token instead
                raise AuthenticationError(f"invalid token: claim for attribute '{name}' has an unsupported type")
        if groups is not None:
            attrs["groups"] = groups

        identity: dict[str, str | None] = {"identity_provider": idp.id, "issuer": idp.issuer}
        for field, ref, limit in (("email", m.email, 320), ("display_name", m.name, 256)):
            value = get("email" if field == "email" else "name", ref)
            if value is _MISSING:
                continue
            if not isinstance(value, str) or len(value) > limit:
                raise AuthenticationError(f"invalid token: claim for {field} must be a string")
            identity[field] = value
        return self.policy.build_principal(
            tenant_id=tenant, user_id=str(sub), roles=roles, attributes=attrs, authenticated=True, identity=identity
        )

    # -- shared key (0.1 path) ----------------------------------------------------------------------
    def _verify_shared(self, token: str) -> Principal:
        jcfg = self.cfg.jwt
        try:
            claims = jwt.decode(
                token,
                self._key,
                algorithms=list(jcfg.algorithms),
                audience=jcfg.audience,
                issuer=jcfg.issuer,
                leeway=jcfg.leeway_seconds,
                options={
                    "require": ["exp", "iat", jcfg.user_id_claim],
                    "verify_aud": jcfg.audience is not None,
                    "verify_iss": jcfg.issuer is not None,
                },
            )
        except jwt.PyJWTError as exc:
            raise AuthenticationError(f"invalid token: {exc}") from exc

        iat, exp = claims.get("iat"), claims.get("exp")
        if not isinstance(iat, (int, float)) or not isinstance(exp, (int, float)):
            raise AuthenticationError("invalid token: iat/exp must be numeric")
        if exp - iat > jcfg.max_token_lifetime_seconds:
            raise AuthenticationError("invalid token: lifetime exceeds the configured maximum")
        if iat > time.time() + jcfg.leeway_seconds:
            raise AuthenticationError("invalid token: issued in the future")

        user_id = str(claims[jcfg.user_id_claim])
        roles = claims.get(jcfg.roles_claim, [])
        if isinstance(roles, str):
            roles = [roles]
        if not isinstance(roles, list) or len(roles) > _MAX_ROLES:
            raise AuthenticationError("invalid token: roles claim must be a list of strings")
        roles = [str(r) for r in roles]

        attrs = claims.get(jcfg.attributes_claim, {}) or {}
        if not isinstance(attrs, dict) or len(attrs) > _MAX_ATTRS:
            raise AuthenticationError("invalid token: attributes claim must be an object")
        clean: dict[str, Any] = {}
        for k, v in attrs.items():
            if isinstance(v, (str, int, float, bool)) or (
                isinstance(v, list) and all(isinstance(x, (str, int, float)) for x in v)
            ):
                clean[str(k)] = v
            else:
                raise AuthenticationError(f"invalid token: attribute '{k}' has an unsupported type")

        tenant = self.resolve_tenant(claims.get(jcfg.tenant_claim))

        return self.policy.build_principal(
            tenant_id=tenant, user_id=user_id, roles=roles, attributes=clean, authenticated=True
        )


def issue_token(
    secret: str,
    *,
    user_id: str,
    roles: list[str] | None = None,
    attributes: dict[str, Any] | None = None,
    tenant: str | None = None,
    ttl_seconds: int = 900,
    algorithm: str = "HS256",
    issuer: str | None = None,
    audience: str | None = None,
) -> str:
    """Helper for host backends (and tests) to mint a WebMind user token."""
    now = int(time.time())
    claims: dict[str, Any] = {
        "sub": user_id,
        "roles": roles or [],
        "attributes": attributes or {},
        "iat": now,
        "exp": now + ttl_seconds,
    }
    if tenant:
        claims["tenant"] = tenant
    if issuer:
        claims["iss"] = issuer
    if audience:
        claims["aud"] = audience
    return jwt.encode(claims, secret, algorithm=algorithm)
