"""The connector base class, the platform context and the registration helper."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from webmind.core.connector_registry import ConnectorCapabilities, ConnectorType
from webmind.ingestion.connectors.base import FetchResult, ResourceRef, SourceConnector, redact


@dataclass(frozen=True)
class ConnectorContext:
    """What the platform tells a connector about its environment. Read-only; extended only by adding fields."""

    max_document_bytes: int  # larger documents are rejected by the engine: skip or truncate them yourself
    policy_model: int = 1  # 2 enables row-level ACL metadata (`webmind:acl:*`) in documents


class Connector(SourceConnector):
    """Base class of every connector (a read-only view of one *source*).

    One instance serves one sync (or one health check); the engine creates it from the validated configuration, calls
    ``prepare`` / ``resume`` / ``discover`` / ``fetch`` / ``checkpoint`` / ``diagnostics`` and finally ``aclose``.
    The platform owns tenant, source id, access rules, deletion handling, ingestion and checkpoints storage: a
    connector only lists and reads.

    Override, in order of importance:

    ``discover()``  async generator of :class:`ResourceRef`; set ``self.discovery_complete = True`` only after a
                    complete listing (the engine then deletes what was not listed), ``self.changes_only = True`` for
                    an incremental listing (nothing is deleted).
    ``fetch()``     return one of :func:`fetched`, :func:`unchanged`, :func:`missing`, :func:`failed`.
    ``check()``     read-only health check (``HealthCheck`` list). The default lists the first resource.
    ``resume()`` / ``checkpoint()``  only for incremental listings (see :class:`Watermark`).
    ``diagnostics()``  credential-free progress for ``connectors status``.
    ``aclose()``    release connections (called once; must be safe to call twice).
    """

    type = "abstract"

    def __init__(self, config: Any, context: ConnectorContext) -> None:
        super().__init__(config.id)
        self.config = config
        self.context = context

    def redact(self, text: str) -> str:
        """``text`` without this source's credentials."""
        return redact(self.config, text)


def fetched(
    ref: ResourceRef,
    content: str | bytes,
    *,
    content_type: str = "text/html",
    public_url: str | None = None,
    etag: str | None = None,
    last_modified: str | None = None,
    change_hint: str | None = None,
) -> FetchResult:
    """The current content of ``ref`` (``text/html``, ``text/markdown``, ``text/plain`` ...; see ``render_document``)."""
    body = content.encode("utf-8") if isinstance(content, str) else content
    return FetchResult(
        status="ok",
        uri=ref.uri,
        content=body,
        content_type=content_type,
        public_url=public_url,
        etag=etag if etag is not None else ref.etag,
        last_modified=last_modified if last_modified is not None else ref.last_modified,
        change_hint=change_hint if change_hint is not None else ref.change_hint,
    )


def unchanged(ref: ResourceRef) -> FetchResult:
    """Nothing changed since the ``previous`` state: the engine keeps the indexed version."""
    return FetchResult(status="not_modified", uri=ref.uri, etag=ref.etag, change_hint=ref.change_hint)


def missing(ref: ResourceRef) -> FetchResult:
    """The resource is **definitively** gone (the provider said so). The engine deletes it from the index.
    A timeout or an error response is not "gone": use :func:`failed`."""
    return FetchResult(status="gone", uri=ref.uri)


def failed(ref: ResourceRef, message: str) -> FetchResult:
    """This resource could not be read now. The index keeps its previous version; the sync reports a partial result."""
    return FetchResult(status="error", uri=ref.uri, error=message)


def connector_type(
    name: str,
    *,
    description: str,
    config: type,
    connector: type[Connector],
    sdk_api: str,
    capabilities: ConnectorCapabilities | None = None,
    version: str = "",
    min_platform: str | None = None,
    check_config: Callable[[Any, ConnectorContext], None] | None = None,
) -> ConnectorType:
    """The :class:`ConnectorType` an entry point returns.

    ``sdk_api`` is the SDK API version (``"1.0"``) you **built and tested against**: write it as a literal, do not
    import it from the SDK (the check exists to catch a platform that provides less than you need). WebMind refuses
    a connector whose major version it does not support, or whose minor version is newer than its own.

    ``check_config(source, context)`` may reject combinations the model alone cannot (raise ``ValueError``).
    """

    def factory(cfg: Any, source: Any) -> Connector:
        return connector(source, ConnectorContext(cfg.ingestion.max_document_bytes, int(cfg.policy_model)))

    checker = None
    if check_config is not None:

        def checker(cfg: Any, source: Any) -> None:
            check_config(source, ConnectorContext(cfg.ingestion.max_document_bytes, int(cfg.policy_model)))

    connector.type = name
    return ConnectorType(
        name,
        description,
        config,
        factory,
        capabilities or ConnectorCapabilities(),
        check_config=checker,
        version=version,
        sdk_api=sdk_api,
        min_platform=min_platform,
    )
