"""Source connector contract.

A connector knows how to *discover* resources in a source and *fetch* their current
content. Connectors are read-only by construction: the interface has no write methods.

The engine (``ingestion/sync.py``) owns everything else: leases and jobs, deletion handling, ingestion, versions,
access metadata, identity and authorization. Contract summary:

- ``discover()`` yields :class:`ResourceRef`; set ``discovery_complete`` only after a complete listing, and
  ``changes_only`` for a change-tracked (incremental) listing, in which case unseen resources are left alone.
- ``fetch()`` returns ``ok`` / ``not_modified`` / ``gone`` (definitive absence only) / ``error`` (keeps the index).
- ``resume(checkpoint)`` receives the checkpoint of the last fully successful sync (or ``None``: do a full run);
  ``checkpoint()`` returns the one to store. The engine stores it only when the whole sync succeeded under its
  lease, so an interrupted, failed or partial run repeats from the previous checkpoint.
- ``diagnostics()`` returns credential-free progress details for the job record.
- ``check()`` is a read-only health check (``webmind connectors test``, ``doctor``).
- Errors must not contain credentials; the engine additionally redacts every error with :func:`redact`.
"""

from __future__ import annotations

import re
from abc import ABC, abstractmethod
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, SecretStr

_URL_PASSWORD = re.compile(r"(?P<head>[a-z][a-z0-9+.-]*://[^/\s:@]*:)(?P<pw>[^/\s@]+)(?P<tail>@)", re.I)


def _secrets(value: Any) -> list[str]:
    out: list[str] = []
    if isinstance(value, SecretStr):
        out.append(value.get_secret_value())
    elif isinstance(value, BaseModel):
        for name in type(value).model_fields:
            key = name.lower()
            v = getattr(value, name)
            if name == "headers" and isinstance(v, dict):
                out += [str(x) for x in v.values()]  # source headers usually carry credentials
            elif isinstance(v, str) and any(k in key for k in ("secret", "password", "token", "api_key")):
                out.append(v)
            else:
                out += _secrets(v)
    elif isinstance(value, dict):
        for v in value.values():
            out += _secrets(v)
    elif isinstance(value, (list, tuple)):
        for v in value:
            out += _secrets(v)
    return [x for x in out if x and len(x) >= 4]


def redact(source: Any, text: str) -> str:
    """Remove the source's credentials (secret fields, header values, URL passwords) from ``text``."""
    for secret in sorted(set(_secrets(source)), key=len, reverse=True):
        text = text.replace(secret, "***")
    return _URL_PASSWORD.sub(r"\g<head>***\g<tail>", text)


@dataclass(frozen=True)
class HealthCheck:
    name: str
    ok: bool
    detail: str


class ResourceRef(BaseModel):
    uri: str
    title: str | None = None
    etag: str | None = None
    last_modified: str | None = None
    # Cheap change hint supplied during discovery (e.g. mtime+size); optional.
    change_hint: str | None = None


class PreviousState(BaseModel):
    """What WebMind already knows about a resource, used for conditional fetches."""

    etag: str | None = None
    last_modified: str | None = None
    change_hint: str | None = None
    content_hash: str | None = None
    links: list[str] = []


class FetchResult(BaseModel):
    status: Literal["ok", "not_modified", "gone", "error"]
    uri: str
    content: bytes | None = None
    content_type: str | None = None
    etag: str | None = None
    last_modified: str | None = None
    change_hint: str | None = None
    public_url: str | None = None
    error: str | None = None
    fetched_at: datetime | None = None


class SourceConnector(ABC):
    type: str = "abstract"

    def __init__(self, source_id: str) -> None:
        self.source_id = source_id
        # Set by discover(); when True the discovery covered the whole source, so
        # resources that were not seen can be treated as deleted.
        self.discovery_complete = False
        # Set by discover() for a change-tracked listing: resources not listed are unchanged, not deleted.
        self.changes_only = False
        self.previous: dict[str, PreviousState] = {}

    @abstractmethod
    def discover(self) -> AsyncIterator[ResourceRef]:
        """Yield references to all resources currently available in the source."""

    @abstractmethod
    async def fetch(self, ref: ResourceRef, previous: PreviousState | None = None) -> FetchResult:
        """Fetch a resource, using ``previous`` for conditional requests where supported."""

    def prepare(self, previous: dict[str, PreviousState]) -> None:
        """Receive known state for all resources of this source before discovery."""
        self.previous = previous

    async def confirm_missing(self, uri: str) -> bool:
        """Return True only if the resource is definitively gone from the source."""
        result = await self.fetch(ResourceRef(uri=uri))
        return result.status == "gone"

    def resume(self, checkpoint: dict[str, Any] | None) -> None:
        """Receive the checkpoint of the last fully successful sync (``None``: run a full sync)."""
        return None

    def checkpoint(self) -> dict[str, Any] | None:
        """The checkpoint to store if this sync succeeds completely (``None``: the type keeps none)."""
        return None

    def diagnostics(self) -> dict[str, Any] | None:
        """Credential-free progress and failure details of the last run (requests, pages, retries, failure
        category ...). Stored in the job's stats and shown by `connectors status` and the status API."""
        return None

    async def check(self) -> list[HealthCheck]:
        """Read-only health check. Default: discovery yields without error (only the first resource is read)."""
        try:
            async for ref in self.discover():
                return [HealthCheck("discovery", True, f"first resource: {ref.uri}")]
            return [HealthCheck("discovery", True, "the source is reachable but currently empty")]
        except Exception as exc:
            return [HealthCheck("discovery", False, f"{type(exc).__name__}: {exc}")]

    async def aclose(self) -> None:
        return None
