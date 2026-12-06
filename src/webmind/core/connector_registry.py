"""Connector type registry: the one place that knows which source types exist.

A **connector type** (``website``, ``filesystem``, ``database``, or a plugin's) is code: a configuration model, a
factory that builds a :class:`~webmind.ingestion.connectors.base.SourceConnector`, its capabilities and an optional
configuration check. A **source** (a configured connection, ``sources[]``) is an instance of a type with its own id,
tenant, access rules and schedule. A **sync job** is one run of one source under its lease.

The registry holds metadata only, as ``"module:attribute"`` paths resolved on first use, so the core never imports
provider code it does not need. Plugins add types through the ``webmind.connectors`` entry-point group; each entry
point returns a :class:`ConnectorType` (or a list of them). A plugin cannot replace a built-in type.

Every type goes through the same engine: WebMind owns synchronization (leases, jobs, recovery, deletion
handling), ingestion (parsing, chunking, embedding, versions), identity and authorization. A connector only lists
and reads its source.
"""

from __future__ import annotations

import importlib
import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal

if TYPE_CHECKING:
    from webmind.core.config import SourceBase, WebMindConfig

log = logging.getLogger(__name__)
ENTRY_POINT_GROUP = "webmind.connectors"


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
        "Read files from a local directory (patterns, no symlink escapes)",
        "webmind.core.config:FilesystemSourceConfig",
        "webmind.ingestion.connectors.filesystem:FilesystemConnector.from_config",
        ConnectorCapabilities(deletions="full_listing", conditional_fetch=True, webhooks=True),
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


def _load_plugins() -> None:
    global _plugins_loaded
    if _plugins_loaded:
        return
    _plugins_loaded = True
    from importlib.metadata import entry_points

    for ep in entry_points(group=ENTRY_POINT_GROUP):
        try:
            loaded = ep.load()
            specs = loaded() if callable(loaded) and not isinstance(loaded, ConnectorType) else loaded
            for spec in specs if isinstance(specs, (list, tuple)) else [specs]:
                if not isinstance(spec, ConnectorType):
                    raise TypeError("entry point must return ConnectorType objects")
                register(ConnectorType(**{**spec.__dict__, "builtin": False, "origin": f"plugin {ep.value}"}))
        except Exception as exc:  # a broken plugin must not break configuration loading for other types
            _plugin_errors[ep.name] = f"{type(exc).__name__}: {exc}"
            log.warning("connector plugin %s failed to load: %s", ep.name, exc)


def get(type_name: str) -> ConnectorType | None:
    _load_plugins()
    return _types.get(type_name)


def all_types() -> list[ConnectorType]:
    _load_plugins()
    return sorted(_types.values(), key=lambda t: (not t.builtin, t.type))


def plugin_errors() -> dict[str, str]:
    _load_plugins()
    return dict(_plugin_errors)
