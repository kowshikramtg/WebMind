"""Connector type registry: the one place that knows which source types exist.

A **connector type** (``website``, ``filesystem``, ``database``, or a plugin's) is code: a configuration model, a
factory that builds a :class:`~webmind.ingestion.connectors.base.SourceConnector`, its capabilities and an optional
configuration check. A **source** (a configured connection, ``sources[]``) is an instance of a type with its own id,
tenant, access rules and schedule. A **sync job** is one run of one source under its lease.

The registry holds metadata only, as ``"module:attribute"`` paths resolved on first use, so the core never imports
provider code it does not need. Plugins add types through the ``webmind.connectors`` entry-point group; each entry
point returns a :class:`ConnectorType` (or a list of them). A plugin cannot replace a built-in type.

**Trust.** A plugin is ordinary Python code that runs inside the WebMind process with its privileges: it is not
sandboxed, and installing one is a decision to trust its author (see ``docs/connectors/sdk.md``). The registry
therefore refuses what it can check, instead of loading silently: an incompatible SDK API version, invalid metadata,
a duplicate or built-in type name. ``WEBMIND_CONNECTOR_PLUGINS`` limits which installed plugins load at all
(``none``, or a comma-separated list of entry-point names).

Every type goes through the same engine: WebMind owns synchronization (leases, jobs, recovery, deletion
handling), ingestion (parsing, chunking, embedding, versions), identity and authorization. A connector only lists
and reads its source.
"""

from __future__ import annotations

import importlib
import logging
import os
import re
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal

if TYPE_CHECKING:
    from webmind.core.config import SourceBase, WebMindConfig

log = logging.getLogger(__name__)
ENTRY_POINT_GROUP = "webmind.connectors"
PLUGINS_ENV = "WEBMIND_CONNECTOR_PLUGINS"
TYPE_NAME = re.compile(r"^[a-z][a-z0-9_-]{1,31}$")


@dataclass(frozen=True)
class ConnectorCapabilities:
    """What the engine may rely on. Declared by the type, documented for operators (``connectors types``)."""

    deletions: Literal["full_listing", "confirm", "none"] = "confirm"
    """``full_listing``: a complete discovery lists everything, so unseen resources are deleted; ``confirm``: each
    unseen resource is confirmed missing individually first; ``none``: the source cannot tell (never deleted)."""
    conditional_fetch: bool = False  # unchanged resources are recognized without re-ingesting them
    incremental: bool = False  # change-tracked discovery with checkpoints (only where change tracking is reliable)
    webhooks: bool = False  # supports targeted syncs of given URIs (POST /v1/webhooks/{source_id})
    network: bool = False  # connects to remote systems (health checks may be slow)


@dataclass(frozen=True)
class ConnectorType:
    type: str
    description: str
    config_model: str | type  # "module:Class" or the class (a SourceBase subclass with `type: Literal[...]`)
    factory: str | Callable[..., Any]  # "module:callable" or callable(cfg: WebMindConfig, source) -> SourceConnector
    capabilities: ConnectorCapabilities = field(default_factory=ConnectorCapabilities)
    check_config: str | Callable[..., None] | None = None  # callable(cfg, source) raising ValueError; optional
    builtin: bool = False
    origin: str = "built-in"
    # SDK metadata (see core/connector_compat.py). Built-ins track the platform and declare none of it.
    version: str = ""  # the connector package's own version, for operators (`connectors types`)
    sdk_api: str | None = None  # minimum SDK API the connector was built against, "MAJOR.MINOR"
    min_platform: str | None = None  # minimum WebMind release, e.g. "0.1.0"
    compat: str = "ok"  # ok | unversioned (a plugin that declares no sdk_api); set by the loader

    def model(self) -> type[SourceBase]:
        return _resolve(self.config_model)

    def build(self, cfg: WebMindConfig, source: SourceBase) -> Any:
        return _resolve(self.factory)(cfg, source)

    def validate_in(self, cfg: WebMindConfig, source: SourceBase) -> None:
        if self.check_config is not None:
            _resolve(self.check_config)(cfg, source)


def _resolve(ref: Any) -> Any:
    if not isinstance(ref, str):
        return ref
    module, _, attr = ref.partition(":")
    obj: Any = importlib.import_module(module)
    for part in attr.split("."):
        obj = getattr(obj, part)
    return obj


_BUILTINS = (
    ConnectorType(
        "website",
        "Crawl a website over HTTP(S): sitemap and links, robots.txt, same host only, SSRF-guarded connections",
        "webmind.core.config:WebsiteSourceConfig",
        "webmind.ingestion.connectors.website:WebsiteConnector.from_config",
        ConnectorCapabilities(deletions="confirm", conditional_fetch=True, webhooks=True, network=True),
        builtin=True,
    ),
    ConnectorType(
        "filesystem",
        "Index a directory tree of documents (PDF, DOCX, XLSX, PPTX, Markdown, TXT, HTML): change detection, "
        "renames and deletions, no traversal or symlink escapes",
        "webmind.core.config:FilesystemSourceConfig",
        "webmind.ingestion.connectors.filesystem:FilesystemConnector.from_config",
        ConnectorCapabilities(deletions="full_listing", conditional_fetch=True, webhooks=True),
        check_config="webmind.ingestion.connectors.filesystem:check_config",
        builtin=True,
    ),
    ConnectorType(
        "database",
        "Index rows of database tables (SQLite, PostgreSQL, MySQL) as documents through a read-only connection",
        "webmind.ingestion.connectors.database:DatabaseSourceConfig",
        "webmind.ingestion.connectors.database:DatabaseConnector.from_config",
        ConnectorCapabilities(
            deletions="full_listing", conditional_fetch=True, incremental=True, webhooks=True, network=True
        ),
        check_config="webmind.ingestion.connectors.database:check_config",
        builtin=True,
    ),
    ConnectorType(
        "rest",
        "Index records of a REST/JSON API (configured endpoints, auth, pagination), read-only through a guarded client",
        "webmind.ingestion.connectors.rest:RestSourceConfig",
        "webmind.ingestion.connectors.rest:RestConnector.from_config",
        ConnectorCapabilities(
            deletions="full_listing", conditional_fetch=True, incremental=True, webhooks=True, network=True
        ),
        check_config="webmind.ingestion.connectors.rest:check_config",
        builtin=True,
    ),
)

_lock = threading.Lock()
_types: dict[str, ConnectorType] = {t.type: t for t in _BUILTINS}
_plugin_errors: dict[str, str] = {}
_plugin_types: set[str] = set()
_plugin_skipped: set[str] = set()
_plugins_loaded = False


def register(spec: ConnectorType) -> None:
    """Register a connector type (plugins, tests). Built-in types cannot be replaced; type names are unique."""
    with _lock:
        existing = _types.get(spec.type)
        if existing is not None and existing is not spec:
            raise ValueError(f"connector type '{spec.type}' is already registered ({existing.origin})")
        _types[spec.type] = spec


def unregister(type_name: str) -> None:
    """Remove a non-built-in type (tests)."""
    with _lock:
        spec = _types.get(type_name)
        if spec is not None and not spec.builtin:
            del _types[type_name]


def metadata_problems(spec: ConnectorType) -> list[str]:
    """Cheap, import-free checks of a type's metadata (the full contract is checked by `webmind connector check`)."""
    from webmind.core.connector_compat import check_platform, check_sdk_api

    problems: list[str] = []
    if not isinstance(spec.type, str) or not TYPE_NAME.match(spec.type):
        problems.append(f"type name {spec.type!r} must match {TYPE_NAME.pattern}")
    if not isinstance(spec.description, str) or not spec.description.strip() or len(spec.description) > 300:
        problems.append("description is required (1-300 characters)")
    if not isinstance(spec.capabilities, ConnectorCapabilities):
        problems.append("capabilities must be a ConnectorCapabilities")
    elif spec.capabilities.deletions not in ("full_listing", "confirm", "none"):
        problems.append(f"capabilities.deletions {spec.capabilities.deletions!r} is not full_listing|confirm|none")
    if not isinstance(spec.version, str):
        problems.append("version must be a string")
    for check in (check_sdk_api(spec.sdk_api), check_platform(spec.min_platform)):
        if not check.loadable:
            problems.append(check.detail)
    return problems


def _entry_points() -> Any:
    from importlib.metadata import entry_points

    return entry_points(group=ENTRY_POINT_GROUP)


def _plugin_filter() -> tuple[bool, set[str]]:
    """(all plugins allowed, allowed entry-point names) from ``WEBMIND_CONNECTOR_PLUGINS``."""
    raw = os.environ.get(PLUGINS_ENV, "").strip()
    if not raw:
        return True, set()
    if raw.lower() == "none":
        return False, set()
    return False, {x.strip() for x in raw.split(",") if x.strip()}


def _load_plugins() -> None:
    global _plugins_loaded
    if _plugins_loaded:
        return
    _plugins_loaded = True
    from webmind.core.connector_compat import check_sdk_api

    allow_all, allowed = _plugin_filter()
    for ep in _entry_points():
        if not allow_all and ep.name not in allowed:
            _plugin_skipped.add(ep.name)
            continue
        try:
            loaded = ep.load()
            specs = loaded() if callable(loaded) and not isinstance(loaded, ConnectorType) else loaded
            for spec in specs if isinstance(specs, (list, tuple)) else [specs]:
                if not isinstance(spec, ConnectorType):
                    raise TypeError("entry point must return ConnectorType objects")
                dist = getattr(getattr(ep, "dist", None), "name", None)
                origin = f"plugin {ep.value}" + (f" ({dist})" if dist else "")
                if problems := metadata_problems(spec):
                    raise ValueError(f"connector type {spec.type!r} refused: " + "; ".join(problems))
                compat = check_sdk_api(spec.sdk_api).status
                register(ConnectorType(**{**spec.__dict__, "builtin": False, "origin": origin, "compat": compat}))
                _plugin_types.add(spec.type)
                if compat == "unversioned":
                    log.warning("connector plugin %s declares no sdk_api; loaded on trust", ep.name)
        except Exception as exc:  # a broken plugin must not break configuration loading for other types
            _plugin_errors[ep.name] = f"{type(exc).__name__}: {exc}"
            log.warning("connector plugin %s failed to load: %s", ep.name, exc)


def reload_plugins() -> None:
    """Forget the plugin types and scan the entry points again (tests, tools that install a package at runtime)."""
    global _plugins_loaded
    with _lock:
        for name in _plugin_types:
            spec = _types.get(name)
            if spec is not None and not spec.builtin:
                del _types[name]
        _plugin_types.clear()
        _plugin_errors.clear()
        _plugin_skipped.clear()
        _plugins_loaded = False
    _load_plugins()


def plugin_skipped() -> list[str]:
    """Installed plugins that ``WEBMIND_CONNECTOR_PLUGINS`` kept from loading."""
    _load_plugins()
    return sorted(_plugin_skipped)


def get(type_name: str) -> ConnectorType | None:
    _load_plugins()
    return _types.get(type_name)


def all_types() -> list[ConnectorType]:
    _load_plugins()
    return sorted(_types.values(), key=lambda t: (not t.builtin, t.type))


def plugin_errors() -> dict[str, str]:
    _load_plugins()
    return dict(_plugin_errors)
