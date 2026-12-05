"""ConfigService: the single authority for loading, validating, inspecting and changing configuration.

Every front door uses it: the CLI, ``webmind serve`` and the admin API, the Python SDK, and the
compatibility helpers ``load_config`` / ``config_from_dict``. Direct ``WebMindConfig(...)`` construction
remains possible and enforces the same model rules.

Pipeline (:meth:`ConfigService.load`)::

    webmind.yaml  +  webmind.d/*.yaml (lexical order)  +  !include files      raw YAML, with origins
            │   fragments merge into the main file; a key defined in two files is an error naming both
            ▼
    C0 contract pre-check (explicit empty `version` / `policy_model`)
    ${VAR} / ${VAR:-default} substitution (.env next to the file; existing variables win)
    empty substituted values dropped ("not configured")
    WEBMIND__SECTION__KEY overrides (documented allow-list; files only)
            ▼
    WebMindConfig model validation (schema, defaults, C0 version contract)   → effective configuration
    semantic checks (cross-references the schema cannot see)                 → findings

Changes (:meth:`plan`, :meth:`apply`) replace one file of the set (the main file or a ``webmind.d``
fragment) with a candidate. The candidate set is validated as a whole before anything is written. Apply is
atomic (temporary file, fsync, rename) and keeps the previous content under ``.webmind/history/``. Applied
changes take effect when WebMind restarts; this version has no hot reload.

This module depends only on the configuration models: no runtime, database or policy-evaluation imports.
"""

from __future__ import annotations

import glob
import hashlib
import os
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import yaml
from pydantic import SecretStr, ValidationError

from webmind.core.config import (
    AccessRule,
    WebMindConfig,
    _drop_empty_secrets,
    _substitute_env,
    load_dotenv,
)
from webmind.core.errors import ConfigurationError

FRAGMENT_DIR = "webmind.d"
HISTORY_DIR = Path(".webmind") / "history"
MAX_INCLUDE_DEPTH = 5

# WEBMIND__SECTION__KEY=value environment overrides (scalar keys only; for container deployments).
ENV_OVERRIDE_PREFIX = "WEBMIND__"
ENV_OVERRIDES: tuple[str, ...] = (
    "app.environment",
    "app.default_tenant",
    "server.host",
    "server.port",
    "server.rate_limit_per_minute",
    "database.url",
    "database.auto_migrate",
    "vector_store.provider",
    "llm.provider",
    "llm.model",
    "llm.base_url",
    "embeddings.provider",
    "embeddings.model",
    "embeddings.base_url",
    "synchronization.scheduler",
    "synchronization.lease_ttl_seconds",
    "synchronization.lease_wait_seconds",
)

# What a change needs before it takes effect (there is no hot reload: every change needs a restart).
_REINDEX_PREFIXES = ("embeddings.", "ingestion.chunk_size", "ingestion.chunk_overlap")
_SYNC_PREFIXES = ("sources",)


# ----------------------------------------------------------------------------- data types


@dataclass(frozen=True)
class Finding:
    severity: str  # "error" | "warning"
    path: str
    message: str

    def __str__(self) -> str:
        return f"{self.severity}: {self.path}: {self.message}"


@dataclass(frozen=True)
class Change:
    path: str
    before: Any
    after: Any
    requires: tuple[str, ...]


@dataclass
class Plan:
    target: str
    changes: list[Change]
    findings: list[Finding]

    @property
    def requires(self) -> list[str]:
        return sorted({r for c in self.changes for r in c.requires})

    @property
    def blocked(self) -> bool:
        return any(f.severity == "error" for f in self.findings)


@dataclass
class LoadedConfig:
    config: WebMindConfig
    main_file: Path | None
    files: list[Path]
    origins: dict[str, str]  # top-level / nested key path -> file (or env var) that defined it
    findings: list[Finding] = field(default_factory=list)


@dataclass
class ApplyResult:
    plan: Plan
    written: Path
    backup: Path | None


# ----------------------------------------------------------------------------- YAML with !include


class _Include:
    def __init__(self, pattern: str) -> None:
        self.pattern = pattern


class _Loader(yaml.SafeLoader):
    """SafeLoader plus ``!include <relative path or glob>``; nothing else is added."""


_Loader.add_constructor("!include", lambda loader, node: _Include(loader.construct_scalar(node)))


def _read_yaml(path: Path) -> Any:
    try:
        return yaml.load(path.read_text(encoding="utf-8"), Loader=_Loader)  # noqa: S506 - SafeLoader subclass
    except yaml.YAMLError as exc:
        raise ConfigurationError(f"could not parse {path}: {exc}") from exc


def _resolve_includes(value: Any, here: Path, root: Path, depth: int, seen: tuple[Path, ...]) -> Any:
    if isinstance(value, _Include):
        if depth >= MAX_INCLUDE_DEPTH:
            raise ConfigurationError(f"!include nested more than {MAX_INCLUDE_DEPTH} levels in {here}")
        if Path(value.pattern).is_absolute():
            raise ConfigurationError(f"!include must use a relative path (in {here}): {value.pattern}")
        matches = sorted(Path(p).resolve() for p in glob.glob(str(here.parent / value.pattern)))
        if not matches:
            raise ConfigurationError(f"!include {value.pattern!r} in {here} matched no file")
        loaded = []
        for p in matches:
            if root not in p.parents:
                raise ConfigurationError(f"!include {value.pattern!r} in {here} leaves the configuration directory")
            if p.suffix not in (".yaml", ".yml"):
                raise ConfigurationError(f"!include only reads .yaml/.yml files: {p}")
            if p in seen:
                raise ConfigurationError(f"!include cycle: {' -> '.join(map(str, (*seen, p)))}")
            loaded.append(_resolve_includes(_read_yaml(p), p, root, depth + 1, (*seen, p)))
        if len(loaded) == 1 and not any(c in value.pattern for c in "*?["):
            return loaded[0]
        if all(isinstance(x, list) for x in loaded):  # a glob of lists concatenates
            return [item for x in loaded for item in x]
        raise ConfigurationError(f"!include {value.pattern!r} in {here}: a glob must match files that each hold a list")
    if isinstance(value, dict):
        return {k: _resolve_includes(v, here, root, depth, seen) for k, v in value.items()}
    if isinstance(value, list):
        return [_resolve_includes(v, here, root, depth, seen) for v in value]
    return value


# ----------------------------------------------------------------------------- merging and flattening


def _merge(into: dict, add: dict, origin: str, origins: dict[str, str], prefix: str = "") -> None:
    """Merge mappings; a key defined by two files (anything but nested mappings) is an error naming both."""
    for key, value in add.items():
        path = f"{prefix}{key}"
        if key in into:
            if isinstance(into[key], dict) and isinstance(value, dict):
                _merge(into[key], value, origin, origins, f"{path}.")
                continue
            raise ConfigurationError(f"`{path}` is defined in both {origins.get(path, '?')} and {origin}")
        into[key] = value
        _record(value, path, origin, origins)


def _record(value: Any, path: str, origin: str, origins: dict[str, str]) -> None:
    origins[path] = origin
    if isinstance(value, dict):
        for k, v in value.items():
            _record(v, f"{path}.{k}", origin, origins)


def _flatten(value: Any, prefix: str = "") -> dict[str, Any]:
    """Dotted view of the effective configuration; lists of objects with an ``id`` are keyed by id."""
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for k, v in value.items():
            out.update(_flatten(v, f"{prefix}.{k}" if prefix else str(k)))
        return out or {prefix: {}}
    if isinstance(value, list) and value and all(isinstance(x, dict) and "id" in x for x in value):
        out = {}
        for x in value:
            out.update(_flatten(x, f"{prefix}[{x['id']}]"))
        return out
    if isinstance(value, list) and any(isinstance(x, (dict, list)) for x in value):
        out = {}
        for i, x in enumerate(value):
            out.update(_flatten(x, f"{prefix}[{i}]"))
        return out or {prefix: []}
    return {prefix: value}


_SENSITIVE_LEAF = re.compile(r"(secret|password|passwd|token|api_key|apikey|credential|private_key)$", re.I)
_URL_PASSWORD = re.compile(r"(?P<head>[a-z][a-z0-9+.-]*://[^/\s:@]*:)(?P<pw>[^/\s@]+)(?P<tail>@)", re.I)
ABSENT = "(absent)"
MASK = "(secret)"


def _is_sensitive(path: str) -> bool:
    leaf = path.rsplit(".", 1)[-1].split("[")[0]
    return bool(_SENSITIVE_LEAF.search(leaf)) or ".headers." in f".{path}."


def _mask(path: str, value: Any) -> Any:
    """Display form of a configuration value: secrets, credential-like keys, header values and URL passwords
    are masked. Used for every value WebMind shows (CLI and admin API)."""
    if isinstance(value, SecretStr) or (_is_sensitive(path) and value not in (None, "", ABSENT)):
        return MASK
    if isinstance(value, str):
        return _URL_PASSWORD.sub(r"\g<head>***\g<tail>", value)
    return value


def _comparable(value: Any) -> Any:
    if isinstance(value, SecretStr):  # compare secrets by digest, never display them
        return ("secret", hashlib.sha256(value.get_secret_value().encode()).hexdigest())
    return value


def _requires(path: str) -> tuple[str, ...]:
    extra: list[str] = []
    if path.startswith(_REINDEX_PREFIXES):
        extra.append("reindex")
    if path.startswith(_SYNC_PREFIXES):
        extra.append("sync")
    return ("restart", *extra)


# ----------------------------------------------------------------------------- the service


class ConfigService:
    """Shared configuration authority. Stateless apart from the file set it was pointed at."""

    def __init__(self, path: str | Path | None = None) -> None:
        self.path = Path(path) if path is not None else None

    # -- locating ------------------------------------------------------------------------
    @staticmethod
    def resolve_path(path: str | Path | None = None) -> Path:
        """``path``, else ``$WEBMIND_CONFIG``, else ``./webmind.yaml`` (the existing precedence)."""
        return Path(path or os.environ.get("WEBMIND_CONFIG", "webmind.yaml"))

    def _main(self) -> Path:
        p = self.resolve_path(self.path)
        if not p.is_file():
            raise ConfigurationError(f"configuration file not found: {p}")
        return p

    def files(self) -> list[Path]:
        main = self._main()
        frag_dir = main.parent / FRAGMENT_DIR
        frags = sorted(p for p in frag_dir.glob("*") if p.suffix in (".yaml", ".yml")) if frag_dir.is_dir() else []
        return [main, *frags]

    # -- reading -------------------------------------------------------------------------
    def _raw(
        self, replace: tuple[Path, str] | None = None, *, candidate_includes: bool = True
    ) -> tuple[dict[str, Any], dict[str, str], list[Path]]:
        main = self._main()
        root = main.parent.resolve()
        files = self.files()
        if replace is not None and replace[0].resolve() not in {f.resolve() for f in files}:
            files.append(replace[0])  # a new fragment
            files = [files[0], *sorted(files[1:])]
        merged: dict[str, Any] = {}
        origins: dict[str, str] = {}
        for f in files:
            if replace is not None and f.resolve() == replace[0].resolve():
                try:
                    loader = _Loader if candidate_includes else yaml.SafeLoader  # no !include for remote candidates
                    data = yaml.load(replace[1], Loader=loader)  # noqa: S506 - SafeLoader or its subclass
                except yaml.YAMLError as exc:
                    raise ConfigurationError(f"could not parse the candidate for {f}: {exc}") from exc
            else:
                data = _read_yaml(f)
            data = data or {}
            if not isinstance(data, dict):
                raise ConfigurationError(f"{f} must contain a YAML mapping")
            data = _resolve_includes(data, f.resolve(), root, 0, (f.resolve(),))
            _merge(merged, data, self._label(f, main), origins)
        return merged, origins, files

    @staticmethod
    def _label(f: Path, main: Path) -> str:
        try:
            return str(f.resolve().relative_to(main.parent.resolve())).replace("\\", "/")
        except ValueError:
            return str(f)

    @staticmethod
    def _env_overrides(data: dict[str, Any], origins: dict[str, str]) -> dict[str, Any]:
        allowed = {p.replace(".", "__").upper(): p for p in ENV_OVERRIDES}
        for name, value in sorted(os.environ.items()):
            if not name.startswith(ENV_OVERRIDE_PREFIX):
                continue
            key = name[len(ENV_OVERRIDE_PREFIX) :]
            if key not in allowed:
                raise ConfigurationError(
                    f"unknown configuration override {name}; supported: "
                    + ", ".join(ENV_OVERRIDE_PREFIX + k for k in sorted(allowed))
                )
            section, leaf = allowed[key].split(".")
            node = data.setdefault(section, {})
            if not isinstance(node, dict):
                raise ConfigurationError(f"{name}: `{section}` is not a mapping in the configuration")
            node[leaf] = value
            origins[allowed[key]] = f"env:{name}"
        return data

    # -- validation (the one authoritative path) -----------------------------------------
    @staticmethod
    def build(
        data: dict[str, Any] | None,
        base_dir: str | Path = ".",
        *,
        env_overrides: bool = False,
        origins: dict[str, str] | None = None,
    ) -> WebMindConfig:
        """Raw mapping → effective, validated configuration. ``config_from_dict`` and :meth:`load` both use it."""
        if isinstance(data, dict):
            for key in ("version", "policy_model"):
                # Before env substitution: `version: ""` is an explicit, invalid value, whereas
                # `version: ${UNSET_VAR:-}` is "not configured" (empty env values are dropped, as for every key).
                if data.get(key) == "":
                    raise ConfigurationError(
                        f"invalid WebMind configuration: `{key}` is empty; remove it (it then defaults to 1) or set it to 1"
                    )
        missing: list[str] = []
        data = _substitute_env(data or {}, missing)
        data = _drop_empty_secrets(data)
        if env_overrides:
            data = ConfigService._env_overrides(data, origins if origins is not None else {})
        try:
            return WebMindConfig.model_validate({**data, "base_dir": str(Path(base_dir).resolve())})
        except ValidationError as exc:
            hint = f" (unset environment variables: {', '.join(sorted(set(missing)))})" if missing else ""
            err = ConfigurationError(f"invalid WebMind configuration{hint}:\n{exc}")
            # Locations and error types only: never the offending values (they may be substituted secrets).
            err.problems = [  # type: ignore[attr-defined]
                {"path": ".".join(str(x) for x in e["loc"]), "type": e["type"]} for e in exc.errors()
            ]
            raise err from exc

    def load(self) -> LoadedConfig:
        main = self._main()
        load_dotenv(main.parent / ".env")
        raw, origins, files = self._raw()
        cfg = self.build(raw, main.parent, env_overrides=True, origins=origins)
        return LoadedConfig(cfg, main, files, origins, self.check(cfg))

    # -- semantic checks ------------------------------------------------------------------
    @staticmethod
    def check(cfg: WebMindConfig) -> list[Finding]:
        """Cross-references the schema cannot see (it already rejects unknown roles in ``inherits`` and
        ``anonymous_roles``). An unknown role in an access rule or exemption never matches anything, so it is
        almost always a typo that silently denies, or never exempts, someone."""
        out: list[Finding] = []

        def ns(item: Any) -> set[str]:  # the role namespace of the item's tenant (security.roles without tenants)
            return set(cfg.security.roles_for(cfg.tenant_of(item)))

        def rule(path: str, r: AccessRule | None, roles: set[str]) -> None:
            for name in r.roles if r else []:
                if name not in roles:
                    out.append(Finding("warning", f"{path}.roles", f"unknown role '{name}' (it can never match)"))

        out.extend(ConfigService._check_governance(cfg, set(cfg.security.roles)))
        out.extend(ConfigService._check_identity(cfg))
        for s in cfg.sources:
            roles = ns(s)
            rule(f"sources[{s.id}].access", s.access, roles)
            for i, pr in enumerate(s.path_rules):
                rule(f"sources[{s.id}].path_rules[{i}].access", pr.access, roles)
        for d in cfg.datasets:
            roles = ns(d)
            rule(f"datasets[{d.id}].access", d.access, roles)
            for c in d.columns:
                rule(f"datasets[{d.id}].columns[{c.name}].access", c.access, roles)
            for i, rf in enumerate(d.row_filters):
                for name in rf.unless_roles:
                    if name not in roles:
                        out.append(
                            Finding(
                                "warning", f"datasets[{d.id}].row_filters[{i}].unless_roles", f"unknown role '{name}'"
                            )
                        )
            if d.date_window:
                for name in d.date_window.unless_roles:
                    if name not in roles:
                        out.append(
                            Finding("warning", f"datasets[{d.id}].date_window.unless_roles", f"unknown role '{name}'")
                        )
        return out

    @staticmethod
    def _check_governance(cfg: WebMindConfig, roles: set[str]) -> list[Finding]:
        from webmind.security.policy import CAPABILITIES  # vocabulary only; no policy evaluation here

        out: list[Finding] = []
        if cfg.policy_model == 1:
            from webmind.core.config import _role_cycle

            cycle = _role_cycle(cfg.security.roles)
            if cycle:
                out.append(
                    Finding(
                        "warning",
                        "security.roles",
                        f"circular inheritance {' -> '.join(cycle)} (tolerated by policy model 1, rejected by model 2)",
                    )
                )
            return out
        today = datetime.now(timezone.utc).date()
        doc_sources = {s.id: s for s in cfg.sources}
        scoped: list[tuple[str, str | None, Any]] = [
            (f"security.policies[{st.id}]", None, st) for st in cfg.security.policies
        ] + [
            (f"security.tenants.{t}.policies[{st.id}]", t, st)
            for t, b in cfg.security.tenants.items()
            for st in b.policies
        ]
        out.extend(ConfigService._check_tenants(cfg))
        for path, tenant, st in scoped:
            names = set(cfg.security.roles_for(tenant)) if tenant is not None else roles
            if tenant is None and cfg.tenant_mode:  # the baseline applies in every tenant: known in at least one
                names = set().union(*(cfg.security.roles_for(t) for t in cfg.known_tenants()))
            for name in [*st.subjects.roles, *(st.except_.roles if st.except_ else [])]:
                if name not in names:
                    out.append(Finding("warning", path, f"unknown role '{name}' (it can never match)"))
            for action in st.actions:
                if action not in CAPABILITIES:
                    out.append(
                        Finding("warning", path, f"unknown action '{action}' (the statement never applies to it)")
                    )
            if st.expires is not None and st.expires < today:
                out.append(Finding("warning", path, f"expired on {st.expires}; it no longer applies"))
            if st.effect == "allow" and (st.resources.labels or any(c.label for c in st.conditions)):
                srcs = st.resources.sources or sorted(doc_sources)
                out.append(
                    Finding(
                        "warning",
                        path,
                        "allows by document labels; labels come from document content, so anyone who can publish to "
                        f"{', '.join(srcs)} can set them (prefer labels in deny statements or narrow conditions)",
                    )
                )
        ha = cfg.security.host_authorization
        if ha is not None and ha.url.startswith("http://") and cfg.app.environment == "production":
            out.append(Finding("warning", "security.host_authorization.url", "plain http in production"))
        return out

    @staticmethod
    def _check_identity(cfg: WebMindConfig) -> list[Finding]:
        """Identity-provider findings the schema does not reject (G1)."""
        out: list[Finding] = []
        sec = cfg.security
        auth = sec.authentication
        idps = cfg.identity_providers()
        if not idps:
            return out
        for tenant, idp in idps:
            path = f"security.tenants.{tenant}.identity.providers[{idp.id}]"
            if idp.jwks_file is not None:
                f = Path(idp.jwks_file)
                if not f.is_absolute():
                    f = Path(cfg.base_dir) / f
                if not f.is_file():
                    out.append(Finding("error", path, f"jwks_file '{idp.jwks_file}' does not exist"))
            if idp.uses_http:
                out.append(Finding("warning", path, "plain-http jwks_url (loopback development only)"))
            if idp.claims.roles is not None and idp.claims.role_map is None:
                out.append(
                    Finding(
                        "warning",
                        path,
                        f"claim '{idp.claims.roles}' values are used as role names directly; a role_map limits the "
                        "provider to the roles you choose",
                    )
                )
        for t, block in sorted(sec.tenants.items()):
            ident = block.identity
            if ident is None or not ident.providers:
                continue
            path = f"security.tenants.{t}.identity"
            if ident.allow_shared_secret:
                if auth.jwt.enabled:
                    out.append(
                        Finding(
                            "warning",
                            path,
                            "allow_shared_secret: true also accepts shared-key tokens for this tenant (migration only)",
                        )
                    )
                else:
                    out.append(Finding("warning", path, "allow_shared_secret has no effect: jwt.enabled is false"))
            # ABAC attributes this tenant's governance reads must come from its providers' claim mappings.
            if not (auth.jwt.enabled and ident.allow_shared_secret):
                for name in sorted(ConfigService._attributes_used(cfg, t)):
                    missing = [
                        idp.id
                        for idp in ident.providers
                        if name not in idp.claims.attributes
                        and not (name == "groups" and idp.claims.groups is not None)
                    ]
                    if missing:
                        out.append(
                            Finding(
                                "warning",
                                path,
                                f"attribute '{name}' is used by this tenant's rules or statements but provider(s) "
                                f"{', '.join(missing)} do not map it (it is always missing for their users)",
                            )
                        )
        denied = {
            t
            for t, b in sec.tenants.items()
            if b.identity and b.identity.providers and not b.identity.allow_shared_secret
        }
        if auth.jwt.enabled and denied >= cfg.known_tenants():
            out.append(
                Finding(
                    "warning",
                    "security.authentication.jwt",
                    "every tenant uses identity providers only; set jwt.enabled: false to remove the shared key",
                )
            )
        return out

    @staticmethod
    def _attributes_used(cfg: WebMindConfig, tenant: str) -> set[str]:
        names: set[str] = set()
        for s in cfg.sources:
            if cfg.tenant_of(s) == tenant:
                names |= set(s.access.attributes)
                for pr in s.path_rules:
                    names |= set(pr.access.attributes)
        for d in cfg.datasets:
            if cfg.tenant_of(d) != tenant:
                continue
            names |= set(d.access.attributes)
            for c in d.columns:
                if c.access is not None:
                    names |= set(c.access.attributes)
            names |= {rf.equals_attribute for rf in d.row_filters}
            if d.date_window is not None:
                names |= {a for a in (d.date_window.from_attribute, d.date_window.to_attribute) if a}
        block = cfg.security.tenants.get(tenant)
        statements = [*(block.policies if block else []), *cfg.security.policies]
        for st in statements:
            names |= set(st.subjects.attributes)
            names |= {c.attribute for c in st.conditions}
            if st.rows is not None:
                names |= {p.principal for p in [*st.rows.all, *st.rows.any] if p.principal}
        return names

    @staticmethod
    def _check_tenants(cfg: WebMindConfig) -> list[Finding]:
        """Tenant governance findings the schema does not reject (it rejects cross-tenant references, ambiguous
        global statements and cycles): blocks that can never apply, shared role namespaces, name collisions."""
        out: list[Finding] = []
        sec = cfg.security
        if not sec.tenants:
            return out
        owners = {cfg.tenant_of(x) for x in [*cfg.sources, *cfg.datasets]} | {cfg.app.default_tenant}
        for t, block in sorted(sec.tenants.items()):
            path = f"security.tenants.{t}"
            if t not in owners and block.policies:
                out.append(
                    Finding(
                        "warning",
                        path,
                        f"tenant '{t}' owns no source or dataset, so its {len(block.policies)} statement(s) cannot apply",
                    )
                )
            for st in block.policies:
                r = st.resources
                if r.kind == "document" and not r.sources and not any(cfg.tenant_of(s) == t for s in cfg.sources):
                    out.append(
                        Finding(
                            "warning",
                            f"{path}.policies[{st.id}]",
                            f"covers documents, but tenant '{t}' has no source; it cannot apply",
                        )
                    )
        shared = sorted(t for t in cfg.known_tenants() if sec.tenants.get(t) is None or sec.tenants[t].roles is None)
        if shared and len(shared) > 1:
            out.append(
                Finding(
                    "warning",
                    "security.roles",
                    f"tenants {', '.join(shared)} share the security.roles namespace (no own `roles`); "
                    "role definitions there apply to each of them",
                )
            )
        own = {t: b.roles for t, b in sec.tenants.items() if b.roles is not None}
        names = sorted({n for r in own.values() for n in r})
        for name in names:
            holders = sorted(t for t, r in own.items() if name in r)
            caps = {frozenset(own[t][name].capabilities) for t in holders}
            if len(holders) > 1 and len(caps) > 1:
                out.append(
                    Finding(
                        "warning",
                        "security.tenants",
                        f"role '{name}' is defined by tenants {', '.join(holders)} with different capabilities; "
                        "they are independent roles (a token's roles resolve only in its own tenant)",
                    )
                )
        return out

    # -- inspection ----------------------------------------------------------------------
    @staticmethod
    def effective(cfg: WebMindConfig) -> dict[str, Any]:
        """The effective configuration as JSON-safe data with every sensitive value masked (see ``_mask``)."""

        def walk(value: Any, path: str) -> Any:
            if isinstance(value, dict):
                return {k: walk(v, f"{path}.{k}" if path else k) for k, v in value.items()}
            if isinstance(value, list):
                return [walk(v, f"{path}[{i}]") for i, v in enumerate(value)]
            return _mask(path, value)

        return walk(cfg.model_dump(mode="python"), "")

    # -- changes -------------------------------------------------------------------------
    def _target(self, target: str | Path | None) -> Path:
        main = self._main()
        if target is None:
            return main
        t = Path(target)
        t = t if t.is_absolute() else main.parent / t
        resolved = t.resolve()
        frag_dir = (main.parent / FRAGMENT_DIR).resolve()
        if resolved == main.resolve() or (resolved.parent == frag_dir and resolved.suffix in (".yaml", ".yml")):
            return t
        raise ConfigurationError(
            f"{target}: changes may only target the main configuration file or a {FRAGMENT_DIR}/*.yaml fragment"
        )

    def plan(self, candidate: str, *, target: str | Path | None = None, allow_include: bool = True) -> Plan:
        """What replacing ``target`` (default: the main file) with ``candidate`` would change. Writes nothing."""
        tpath = self._target(target)
        main = self._main()
        current = self.load().config
        raw, origins, _ = self._raw(replace=(tpath, candidate), candidate_includes=allow_include)
        proposed = self.build(raw, main.parent, env_overrides=True, origins=origins)
        before = {k: _comparable(v) for k, v in _flatten(current.model_dump()).items()}
        after_raw = _flatten(proposed.model_dump())
        after = {k: _comparable(v) for k, v in after_raw.items()}
        cur_raw = _flatten(current.model_dump())
        changes = [
            Change(k, _mask(k, cur_raw.get(k, ABSENT)), _mask(k, after_raw.get(k, ABSENT)), _requires(k))
            for k in sorted(set(before) | set(after))
            if before.get(k, ABSENT) != after.get(k, ABSENT)
        ]
        return Plan(self._label(tpath, main), changes, self.check(proposed))

    def apply(
        self, candidate: str, *, target: str | Path | None = None, expected_sha256: str | None = None
    ) -> ApplyResult:
        """Validate the whole candidate set, then atomically replace ``target`` and keep the previous version."""
        tpath = self._target(target)
        plan = self.plan(candidate, target=tpath)
        if plan.blocked:
            raise ConfigurationError(
                "not applied: " + "; ".join(str(f) for f in plan.findings if f.severity == "error")
            )
        old = tpath.read_bytes() if tpath.exists() else None
        if expected_sha256 is not None and (old is None or hashlib.sha256(old).hexdigest() != expected_sha256):
            raise ConfigurationError(f"not applied: {tpath} changed since it was read")
        backup = None
        if old is not None:
            history = self._main().parent / HISTORY_DIR
            history.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
            backup = history / f"{stamp}-{plan.target.replace('/', '__')}"
            backup.write_bytes(old)
        _atomic_write(tpath, candidate.encode("utf-8"))
        return ApplyResult(plan, tpath, backup)


def _atomic_write(path: Path, data: bytes) -> None:
    """Write via a temporary file in the same directory, fsync, then rename over ``path``."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp-{os.getpid()}")
    try:
        with open(tmp, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink()


def sha256_of(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()
