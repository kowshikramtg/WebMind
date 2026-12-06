"""WebMind Connector SDK: the public, versioned API for writing source connectors as separate packages.

A connector package depends on **this module only**; everything else under ``webmind.*`` is internal and may change
in any release. The API version is :data:`SDK_API_VERSION` (``MAJOR.MINOR``; see ``docs/connectors/sdk.md`` for the
compatibility rules). Names not listed in ``__all__`` are not part of the contract.

Minimal connector::

    from typing import Literal
    from webmind.connector_sdk import (Connector, ConnectorCapabilities, ConnectorConfig, ResourceRef, connector_type,
                                       fetched, render_document, SecretStr)

    class WikiConfig(ConnectorConfig):          # id, tenant, access, path_rules, sync come from ConnectorConfig
        type: Literal["wiki"]
        base_url: str
        token: SecretStr                        # secrets: masked in every output, redacted from errors

    class WikiConnector(Connector):
        async def discover(self):
            async for page in self.api.pages():
                yield ResourceRef(uri=page.slug, title=page.title, change_hint=page.rev)
            self.discovery_complete = True      # only after a complete listing

        async def fetch(self, ref, previous=None):
            page = await self.api.page(ref.uri)
            return fetched(ref, render_document(page.title, content=[page.text]))

    def connector_types():                      # the entry point: [project.entry-points."webmind.connectors"]
        return [connector_type("wiki", description="Wiki pages", config=WikiConfig, connector=WikiConnector,
                               sdk_api="1.0", version="0.1.0",
                               capabilities=ConnectorCapabilities(deletions="full_listing", network=True))]
"""

from pydantic import Field, SecretStr

from webmind.connector_sdk.base import (
    Connector,
    ConnectorContext,
    connector_type,
    failed,
    fetched,
    missing,
    unchanged,
)
from webmind.connector_sdk.errors import (
    CATEGORIES,
    AuthError,
    ClassifiedError,
    ErrorInfo,
    InvalidResponse,
    PermanentError,
    RateLimited,
    TransientError,
    classify,
)
from webmind.connector_sdk.http import JsonApi
from webmind.connector_sdk.incremental import Watermark
from webmind.connector_sdk.retry import RetryPolicy, retry_async
from webmind.core.config import SourceBase as ConnectorConfig
from webmind.core.connector_compat import SDK_API_VERSION
from webmind.core.connector_registry import ConnectorCapabilities, ConnectorType
from webmind.core.errors import ConnectorError
from webmind.ingestion.connectors.base import (
    FetchResult,
    HealthCheck,
    PreviousState,
    ResourceRef,
    redact,
)
from webmind.ingestion.connectors.base import _secrets as secret_values
from webmind.ingestion.connectors.render import as_list, render_document
from webmind.ingestion.connectors.website import guarded_http_client

__all__ = [
    "CATEGORIES",
    "SDK_API_VERSION",
    "AuthError",
    "ClassifiedError",
    "Connector",
    "ConnectorCapabilities",
    "ConnectorConfig",
    "ConnectorContext",
    "ConnectorError",
    "ConnectorType",
    "ErrorInfo",
    "FetchResult",
    "Field",
    "HealthCheck",
    "InvalidResponse",
    "JsonApi",
    "PermanentError",
    "PreviousState",
    "RateLimited",
    "ResourceRef",
    "RetryPolicy",
    "SecretStr",
    "TransientError",
    "Watermark",
    "as_list",
    "classify",
    "connector_type",
    "failed",
    "fetched",
    "guarded_http_client",
    "missing",
    "redact",
    "render_document",
    "retry_async",
    "secret_values",
    "unchanged",
]
