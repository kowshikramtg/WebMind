"""REST API source connector: configuration-driven extraction of JSON records into WebMind documents.

Layers (each independently testable):

- **Transport** (``rest_transport.py``): the guarded client, authentication, bounded retries, limits, categories.
- **Pagination** (``rest_pagination.py``): page/size, offset/limit, cursor, and Link/URL strategies.
- **Endpoint configuration and mapping** (this module): which paths are read, which JSON pointers become the
  resource key, title, content, fields, labels and optional row ACL. Only mapped values are ever indexed.
- **Synchronization**: nothing here. The connector lists and reads; WebMind's engine owns leases, jobs, deletion,
  checkpoints storage, ingestion, identity and authorization.

Resource identity: ``<endpoint id>/<quoted key>`` inside (tenant, source id); neither the endpoint configuration nor
a response can choose the tenant, the source, the URI prefix, or grant access. ACL/label values come only from the
pointers the operator mapped, are HTML-escaped (see ``render.py``), and can only narrow access (policy model 2).

Deletions and checkpoints:

- A **complete full listing** (every endpoint ended on its own explicit end condition) lets the engine delete
  unseen resources. A failed, truncated (``on_limit: truncate``) or suspiciously empty listing never deletes.
- **Incremental** sync exists only where the operator declared reliable change tracking (``since_param`` plus an
  ``updated`` field). It lists only changes (``changes_only``), so deletions wait for the next full sync, run every
  ``incremental.full_every`` syncs. The checkpoint (highest ``updated`` value per endpoint) is stored by the engine
  only if the whole sync succeeded; truncated listings record none.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import datetime, timedelta, timezone
from typing import Any, Literal
from urllib.parse import quote, unquote, urlsplit

import httpx
from pydantic import Field, field_validator, model_validator

from webmind.core.config import ConfigModel, SourceBase, WebMindConfig
from webmind.ingestion.connectors.base import (
    FetchResult,
    HealthCheck,
    ResourceRef,
    SourceConnector,
    redact,
)
from webmind.ingestion.connectors.render import as_list, render_document
from webmind.ingestion.connectors.rest_pagination import NoPagination, PageRequest, PageState, Pagination, pointer_get
from webmind.ingestion.connectors.rest_transport import (
    NoAuth,
    OAuth2ClientCredentials,
    RestAuth,
    RestError,
    RestTransport,
    RetryConfig,
)
from webmind.ingestion.connectors.website import Resolver, private_network_allowed_for

_POINTER = r"^(/[^/]*)*$"
_NAME = r"^[A-Za-z_][A-Za-z0-9_.\[\]-]{0,63}$"
_PATH = re.compile(r"^/[A-Za-z0-9._~!$&'()*+,;=:@%/{}-]*$")
_HEADER_NAME = re.compile(r"^[A-Za-z][A-Za-z0-9-]{0,63}$")
_FORBIDDEN_HEADERS = {
    "host",
    "content-length",
    "transfer-encoding",
    "connection",
    "authorization",
    "proxy-authorization",
    "cookie",
    "set-cookie",
    "te",
    "upgrade",
    "forwarded",
    "x-forwarded-for",
    "x-forwarded-host",
}
# Query/body parameters that look like credentials belong in `auth` (they would be shown in configuration output).
_SECRETISH = re.compile(r"token|secret|passw|api[_-]?key|apikey|credential|signature|authoriz|access[_-]?key", re.I)
_PLACEHOLDER = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}")
_RENDER_VERSION = 1
_Scalar = str | int | float | bool


class RestEndpoint(ConfigModel):
    id: str = Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_\-]{0,63}$", description="URI prefix of its resources")
    path: str = Field(description="Path below base_url, e.g. /v2/articles")
    method: Literal["GET", "POST"] = "GET"
    read_only_post: bool = Field(
        default=False, description="Acknowledge that this POST is a read-only query (required for POST)"
    )
    params: dict[str, _Scalar] = Field(default_factory=dict, description="Fixed query parameters (no secrets)")
    body: dict[str, Any] | None = Field(default=None, description="JSON body of a read-only POST query")
    records: str = Field(default="", pattern=_POINTER, description="JSON pointer to the list of records ('' = root)")
    key: str = Field(pattern=_POINTER, description="Pointer (in a record) to its unique id")
    title: str | None = Field(default=None, pattern=_POINTER)
    content: list[str] = Field(min_length=1, description="Pointers to text values forming the document body")
    fields: dict[str, str] = Field(default_factory=dict, description="label -> pointer, shown as 'label: value'")
    updated: str | None = Field(default=None, pattern=_POINTER, description="Pointer to the last-modified value")
    url: str | None = Field(default=None, description="Public URL template with {key} and {field label}")
    labels: dict[str, str] = Field(default_factory=dict, description="label key -> pointer (webmind:label:*)")
    acl_users: str | None = Field(default=None, pattern=_POINTER, description="Pointer to user ids (row ACL)")
    acl_groups: str | None = Field(default=None, pattern=_POINTER, description="Pointer to groups (row ACL)")
    pagination: Pagination = Field(default_factory=NoPagination)
    max_pages: int = Field(default=100, ge=1, le=100_000)
    max_records: int = Field(default=100_000, ge=1, le=10_000_000)
    on_limit: Literal["fail", "truncate"] = Field(
        default="fail", description="fail: the sync fails; truncate: index what was read, never delete"
    )
    allow_empty: bool = Field(
        default=False, description="A full listing with no records may delete everything already indexed"
    )
    since_param: str | None = Field(default=None, pattern=_NAME, description="Provider's updated-since parameter")
    since_format: Literal["iso", "epoch", "epoch_ms", "date"] = "iso"
    item_path: str | None = Field(default=None, description="Path of one record, with {key} (targeted syncs)")
    item_records: str = Field(default="", pattern=_POINTER, description="Pointer to the record in an item response")

    @field_validator("path")
    @classmethod
    def _path(cls, v: str) -> str:
        if not _PATH.match(v) or ".." in v or "//" in v or "{" in v:
            raise ValueError("path must be a plain path like /v2/articles (no query, no '..', no placeholders)")
        return v

    @field_validator("item_path")
    @classmethod
    def _item_path(cls, v: str | None) -> str | None:
        if v is None:
            return v
        if (
            not _PATH.match(v)
            or ".." in v
            or "//" in v
            or v.count("{key}") != 1
            or re.sub(r"\{key\}", "", v).count("{")
        ):
            raise ValueError("item_path must be a plain path with exactly one {key} placeholder")
        return v

    @field_validator("params")
    @classmethod
    def _params(cls, v: dict[str, _Scalar]) -> dict[str, _Scalar]:
        for name in v:
            if not re.match(_NAME, name) or _SECRETISH.search(name):
                raise ValueError(f"parameter '{name}' is invalid or looks like a credential (use `auth`)")
        return v

    @model_validator(mode="after")
    def _check(self) -> RestEndpoint:
        pointers = [self.key, *self.content, *self.fields.values(), *self.labels.values()]
        pointers += [p for p in (self.title, self.updated, self.acl_users, self.acl_groups) if p]
        for p in pointers:
            if not re.match(_POINTER, p):
                raise ValueError(f"endpoint '{self.id}': invalid JSON pointer '{p}'")
        for name in [*self.fields, *self.labels]:
            if not name or len(name) > 64 or "\n" in name or "<" in name:
                raise ValueError(f"endpoint '{self.id}': invalid field or label name '{name}'")
        for k in self.labels:
            if not re.match(r"^[a-z0-9_.-]{1,64}$", k):
                raise ValueError(f"endpoint '{self.id}': invalid label key '{k}' (lowercase letters, digits, _.-)")
        if self.method == "POST" and not self.read_only_post:
            raise ValueError(f"endpoint '{self.id}': POST needs read_only_post: true (reads only; never writes)")
        if self.method == "GET" and self.body is not None:
            raise ValueError(f"endpoint '{self.id}': body is only for POST")
        if self.body is not None and _SECRETISH.search(json.dumps(self.body)):
            raise ValueError(f"endpoint '{self.id}': body looks like it carries credentials (use `auth`)")
        if self.url is not None:
            if not re.match(r"^https?://", self.url):
                raise ValueError(f"endpoint '{self.id}': url must start with http:// or https://")
            allowed = {"key", *self.fields}
            for name in _PLACEHOLDER.findall(self.url):
                if name not in allowed:
                    raise ValueError(f"endpoint '{self.id}': url placeholder '{{{name}}}' is not key or a field")
        if self.since_param is not None and self.updated is None:
            raise ValueError(f"endpoint '{self.id}': since_param needs an `updated` pointer")
        return self


class RestIncremental(ConfigModel):
    enabled: bool = False
    lookback_seconds: int = Field(default=300, ge=0, le=86_400)
    full_every: int = Field(default=24, ge=1, le=10_000, description="Every Nth sync is a full reconciliation")


class RestSourceConfig(SourceBase):
    type: Literal["rest"]
    base_url: str = Field(description="https://api.example.com/v2 (http only for local/private APIs)")
    allow_private_network: bool | None = Field(
        default=None, description="Unset: allowed only if base_url is localhost or a private IP literal"
    )
    auth: RestAuth = Field(default_factory=NoAuth)
    auth_hosts: list[str] = Field(
        default_factory=list, description="Extra hosts allowed for the OAuth token endpoint only"
    )
    headers: dict[str, str] = Field(default_factory=dict, description="Static headers (treated as secret)")
    user_agent: str = "WebMind-REST/1.0 (+self-hosted)"
    timeout_seconds: float = Field(default=30.0, gt=0, le=300, description="Deadline of one request attempt")
    max_response_bytes: int = Field(default=5_000_000, ge=1_024, le=50_000_000)
    max_requests: int = Field(default=2_000, ge=1, le=100_000, description="Requests (with retries) per sync")
    max_redirects: int = Field(default=3, ge=0, le=5)
    request_delay_seconds: float = Field(default=0.0, ge=0, le=60)
    retry: RetryConfig = Field(default_factory=RetryConfig)
    endpoints: list[RestEndpoint] = Field(min_length=1)
    incremental: RestIncremental = Field(default_factory=RestIncremental)

    @field_validator("base_url")
    @classmethod
    def _base(cls, v: str) -> str:
        u = urlsplit(v)
        if u.scheme not in ("http", "https") or not u.hostname:
            raise ValueError("base_url must be an http(s) URL")
        if u.username or u.password:
            raise ValueError("base_url must not contain credentials (use `auth`)")
        if u.query or u.fragment:
            raise ValueError("base_url must not contain a query or fragment")
        return v.rstrip("/")

    @field_validator("headers")
    @classmethod
    def _headers(cls, v: dict[str, str]) -> dict[str, str]:
        for name, value in v.items():
            if not _HEADER_NAME.match(name) or name.lower() in _FORBIDDEN_HEADERS:
                raise ValueError(f"header '{name}' is invalid or not allowed (credentials go in `auth`)")
            if any(c in value for c in "\r\n\x00"):
                raise ValueError(f"header '{name}' contains control characters")
        return v

    @model_validator(mode="after")
    def _check(self) -> RestSourceConfig:
        u = urlsplit(self.base_url)
        private = private_network_allowed_for(self.base_url, self.allow_private_network)
        if u.scheme == "http" and not private:
            raise ValueError("plain http is only allowed for local or private APIs (use https)")
        ids = [e.id for e in self.endpoints]
        if len(set(ids)) != len(ids):
            raise ValueError("endpoint ids (URI prefixes) must be unique")
        for host in self.auth_hosts:
            if not re.match(r"^[A-Za-z0-9]([A-Za-z0-9.-]{0,253}[A-Za-z0-9])?$", host):
                raise ValueError(f"auth_hosts: invalid host '{host}'")
        if isinstance(self.auth, OAuth2ClientCredentials):
            t = urlsplit(self.auth.token_url)
            same_origin = (t.hostname or "").lower() == (u.hostname or "").lower() and (t.port or 0) == (u.port or 0)
            if not same_origin and (t.hostname or "").lower() not in {h.lower() for h in self.auth_hosts}:
                raise ValueError("auth.token_url host must be the API origin or listed in auth_hosts")
            if t.scheme == "http" and not private_network_allowed_for(self.auth.token_url, self.allow_private_network):
                raise ValueError("auth.token_url must use https (http only for local or private servers)")
        if self.incremental.enabled:
            missing = [e.id for e in self.endpoints if not (e.updated and e.since_param)]
            if missing:
                raise ValueError(
                    f"incremental sync needs `updated` and `since_param` on every endpoint (missing: {missing})"
                )
        return self


def check_config(cfg: WebMindConfig, source: RestSourceConfig) -> None:
    """Row ACL pointers are enforced by policy model 2 only; under model 1 they would be silently ignored."""
    if cfg.policy_model == 1 and any(e.acl_users or e.acl_groups for e in source.endpoints):
        raise ValueError(
            f"source '{source.id}': acl_users/acl_groups need `policy_model: 2` (policy model 1 ignores native ACLs)"
        )


# ------------------------------------------------------------------------------------------------ mapping


def _text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (str, int, float)):
        return str(value)
    if isinstance(value, list) and all(isinstance(x, (str, int, float, bool)) for x in value):
        return ", ".join(_text(x) for x in value)
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str)[:2000]


def _get(record: dict[str, Any], pointer: str | None) -> Any:
    if not pointer:
        return None
    found, value = pointer_get(record, pointer)
    return value if found else None


def _parse_time(value: Any, fmt: str) -> datetime | None:
    try:
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            ms = fmt == "epoch_ms" or abs(value) > 1e11
            return datetime.fromtimestamp(value / 1000 if ms else value, tz=timezone.utc)
        if isinstance(value, str) and value:
            dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
            return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except (ValueError, OverflowError, OSError):
        return None
    return None


def _format_time(dt: datetime, fmt: str) -> str | int:
    dt = dt.astimezone(timezone.utc)
    if fmt == "epoch":
        return int(dt.timestamp())
    if fmt == "epoch_ms":
        return int(dt.timestamp() * 1000)
    if fmt == "date":
        return dt.strftime("%Y-%m-%d")
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


class _Mapped:
    __slots__ = (
        "acl_groups",
        "acl_users",
        "content",
        "fields",
        "hint",
        "key",
        "labels",
        "public_url",
        "title",
        "updated",
    )

    def __init__(self, **kw: Any) -> None:
        for name in self.__slots__:
            setattr(self, name, kw.get(name))


class RestConnector(SourceConnector):
    type = "rest"

    @classmethod
    def from_config(cls, cfg: WebMindConfig, source: RestSourceConfig) -> RestConnector:
        return cls(source, max_bytes=cfg.ingestion.max_document_bytes)

    def __init__(
        self,
        cfg: RestSourceConfig,
        *,
        max_bytes: int = 10_000_000,
        resolver: Resolver | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        super().__init__(cfg.id)
        self.cfg = cfg
        self.max_bytes = max_bytes
        self.endpoints = {e.id: e for e in cfg.endpoints}
        u = urlsplit(cfg.base_url)
        self._origin = f"{u.scheme}://{u.netloc}"
        self._base_path = u.path.rstrip("/")
        self.transport = RestTransport(
            base_url=cfg.base_url,
            auth=cfg.auth,
            headers=cfg.headers,
            user_agent=cfg.user_agent,
            timeout_seconds=cfg.timeout_seconds,
            max_response_bytes=cfg.max_response_bytes,
            max_requests=cfg.max_requests,
            max_redirects=cfg.max_redirects,
            retry=cfg.retry,
            allow_private=private_network_allowed_for(cfg.base_url, cfg.allow_private_network),
            token_hosts={h for h in cfg.auth_hosts},
            request_delay_seconds=cfg.request_delay_seconds,
            resolver=resolver,
            sleep=sleep,
            client=client,
        )
        self._pending: dict[str, _Mapped] = {}
        self._resume: dict[str, Any] | None = None
        self._next: dict[str, Any] | None = None
        self.mode: Literal["full", "incremental"] = "full"
        self._diag: dict[str, Any] = {}

    # -- redaction --------------------------------------------------------------------------------------
    def _clean(self, text: str) -> str:
        text = redact(self.cfg, text)
        for secret in self.transport.runtime_secrets():
            text = text.replace(secret, "***")
        return text

    # -- checkpoints ------------------------------------------------------------------------------------
    def resume(self, checkpoint: dict[str, Any] | None) -> None:
        self._resume = checkpoint

    def checkpoint(self) -> dict[str, Any] | None:
        return self._next if self.cfg.incremental.enabled else None

    def _since(self, ep: RestEndpoint) -> datetime | None:
        entry = ((self._resume or {}).get("endpoints") or {}).get(ep.id)
        if isinstance(entry, dict) and entry.get("kind") == "datetime" and isinstance(entry.get("value"), str):
            try:
                value = datetime.fromisoformat(entry["value"])
            except ValueError:
                return None
            return value - timedelta(seconds=self.cfg.incremental.lookback_seconds)
        return None

    def _plan_mode(self) -> None:
        inc = self.cfg.incremental
        since_full = (self._resume or {}).get("since_full")
        usable = (
            inc.enabled
            and isinstance(since_full, int)
            and since_full + 1 < inc.full_every
            and all(self._since(e) is not None for e in self.cfg.endpoints)
        )
        self.mode = "incremental" if usable else "full"
        self._next = {"endpoints": {}, "since_full": (since_full + 1) if usable else 0}

    def _track(self, ep: RestEndpoint, when: datetime | None) -> None:
        if when is None or self._next is None:
            return
        prev = self._next["endpoints"].get(ep.id)
        if prev is None or datetime.fromisoformat(prev["value"]) < when:
            self._next["endpoints"][ep.id] = {"kind": "datetime", "value": when.isoformat()}

    # -- urls ---------------------------------------------------------------------------------------------
    def _url(self, path: str) -> str:
        return f"{self._origin}{self._base_path}{path}"

    def diagnostics(self) -> dict[str, Any] | None:
        return {**self._diag, "mode": self.mode, **self.transport.counters.snapshot()}

    # -- mapping --------------------------------------------------------------------------------------------
    def _map(self, ep: RestEndpoint, record: Any) -> _Mapped | None:
        if not isinstance(record, dict):
            return None
        raw = _get(record, ep.key)
        if isinstance(raw, bool) or not isinstance(raw, (str, int)):
            return None
        key = str(raw)
        if not key or len(key) > 256 or any(ord(c) < 32 for c in key):
            return None
        title = _text(_get(record, ep.title)) or f"{ep.id} {key}"
        fields = [(label, _text(_get(record, ptr))) for label, ptr in ep.fields.items()]
        labels = {label: _text(_get(record, ptr)) for label, ptr in ep.labels.items()}
        content = [_text(_get(record, ptr)) for ptr in ep.content]
        acl_users = as_list(_get(record, ep.acl_users)) if ep.acl_users else []
        acl_groups = as_list(_get(record, ep.acl_groups)) if ep.acl_groups else []
        public_url = None
        if ep.url:
            values = {"key": key, **dict(fields)}
            public_url = _PLACEHOLDER.sub(lambda m: quote(values.get(m.group(1), ""), safe=""), ep.url)
        updated = _parse_time(_get(record, ep.updated), ep.since_format) if ep.updated else None
        material = {
            "v": _RENDER_VERSION,
            "t": title,
            "f": fields,
            "c": content,
            "l": labels,
            "u": acl_users,
            "g": acl_groups,
            "p": public_url,
        }
        hint = hashlib.sha256(json.dumps(material, sort_keys=True, default=str).encode()).hexdigest()[:32]
        return _Mapped(
            key=key,
            title=title,
            fields=fields,
            content=content,
            labels=labels,
            acl_users=acl_users,
            acl_groups=acl_groups,
            public_url=public_url,
            updated=updated,
            hint=hint,
        )

    @staticmethod
    def _uri(ep: RestEndpoint, key: str) -> str:
        return f"{ep.id}/{quote(key, safe='')}"

    def _render(self, m: _Mapped) -> str:
        return render_document(
            m.title,
            fields=m.fields,
            content=m.content,
            labels=m.labels,
            acl_users=m.acl_users,
            acl_groups=m.acl_groups,
        )

    # -- listing ----------------------------------------------------------------------------------------------
    async def _listing(
        self, ep: RestEndpoint, since: datetime | None, stats: dict[str, Any]
    ) -> AsyncIterator[list[Any]]:
        """Pages of raw records of one endpoint, ending only on an explicit end condition or a limit."""
        state = PageState(ep.pagination)
        req: PageRequest | None = state.first()
        if since is not None and ep.since_param:
            req.params[ep.since_param] = _format_time(since, ep.since_format)
        seen: set[str] = set()
        previous_page: tuple[str, ...] | None = None
        url = self._url(ep.path)
        while req is not None:
            if req.key in seen:
                raise RestError(
                    "pagination_loop", f"endpoint {ep.id}: the same page was requested twice ({req.key[:80]})"
                )
            seen.add(req.key)
            if state.pages >= ep.max_pages:
                stats["stopped"] = f"max_pages ({ep.max_pages})"
                self._limit(ep, stats, f"more than {ep.max_pages} pages")
                return
            if req.url is not None:
                self.transport.check_url(req.url)  # pagination links stay on the API host
            response = await self.transport.request_json(
                ep.method,
                req.url or url,
                params=None if req.url else {**ep.params, **req.params},
                body=ep.body,
            )
            found, records = pointer_get(response.data, ep.records)
            if not found or not isinstance(records, list):
                raise RestError("invalid_response", f"endpoint {ep.id}: `records` did not resolve to a list")
            ids = tuple(_text(_get(r, ep.key)) if isinstance(r, dict) else "" for r in records)
            if ids and ids == previous_page:
                raise RestError(
                    "pagination_loop", f"endpoint {ep.id}: consecutive pages are identical (parameters ignored?)"
                )
            previous_page = ids
            room = ep.max_records - stats["records"]
            if len(records) > room:
                stats["records"] += max(room, 0)
                if room > 0:
                    yield records[:room]
                stats["stopped"] = f"max_records ({ep.max_records})"
                self._limit(ep, stats, f"more than {ep.max_records} records")
                return
            stats["records"] += len(records)
            stats["pages"] = state.pages + 1
            yield records
            try:
                req = state.advance(req, response.data, response.headers, len(records), response.url)
            except ValueError as exc:
                raise RestError("invalid_response", f"endpoint {ep.id}: {exc}") from None
        stats["stopped"] = state.stopped

    def _limit(self, ep: RestEndpoint, stats: dict[str, Any], what: str) -> None:
        if ep.on_limit == "fail":
            raise RestError("limit_exceeded", f"endpoint {ep.id}: {what} (raise the limit or set on_limit: truncate)")
        stats["truncated"] = True

    async def discover(self) -> AsyncIterator[ResourceRef]:
        self.discovery_complete = False
        self.changes_only = False
        self._plan_mode()
        self._diag = {"endpoints": {}}
        incomplete = False
        for ep in self.cfg.endpoints:
            stats: dict[str, Any] = {"pages": 0, "records": 0, "duplicates": 0, "skipped": 0, "truncated": False}
            self._diag["endpoints"][ep.id] = stats
            since = self._since(ep) if self.mode == "incremental" else None
            if self.mode == "incremental" and self._next is not None:
                prev = ((self._resume or {}).get("endpoints") or {}).get(ep.id)
                if prev is not None:
                    self._next["endpoints"][ep.id] = prev  # nothing newer than this unless records say so
            seen: set[str] = set()
            try:
                async for page in self._listing(ep, since, stats):
                    for record in page:
                        mapped = self._map(ep, record)
                        if mapped is None:
                            stats["skipped"] += 1
                            continue
                        uri = self._uri(ep, mapped.key)
                        if uri in seen:
                            stats["duplicates"] += 1  # the first occurrence wins; later ones are ignored
                            continue
                        seen.add(uri)
                        self._track(ep, mapped.updated)
                        self._pending = {uri: mapped}
                        yield ResourceRef(uri=uri, title=mapped.title, change_hint=mapped.hint)
            except RestError as exc:
                self._diag["failed_at"] = {"endpoint": ep.id, "page": stats["pages"] + 1, "category": exc.category}
                raise
            if stats["truncated"]:
                incomplete = True
            elif not seen and self.mode == "full" and not ep.allow_empty and self._has_previous(ep):
                # A listing that suddenly returns nothing (permissions, outage, wrong filter) must not wipe the index.
                stats["empty_listing_suppressed"] = True
                incomplete = True
        self._pending = {}
        if incomplete:
            self._next = None  # an incomplete listing never advances the checkpoint
        if self.mode == "incremental":
            self.changes_only = True  # unlisted records are unchanged; deletions wait for the next full sync
        else:
            self.discovery_complete = not incomplete

    def _has_previous(self, ep: RestEndpoint) -> bool:
        prefix = f"{ep.id}/"
        return any(uri.startswith(prefix) for uri in self.previous)

    # -- fetch ----------------------------------------------------------------------------------------------------
    def _locate(self, uri: str) -> tuple[RestEndpoint, str] | None:
        prefix, _, raw = uri.partition("/")
        ep = self.endpoints.get(prefix)
        if ep is None or not raw:
            return None
        key = unquote(raw)
        if key in (".", "..") or any(c in key for c in "/\\\x00") or len(key) > 256:
            return None
        return ep, key

    async def _load_item(self, ep: RestEndpoint, key: str) -> _Mapped | None:
        """Read one record from the endpoint's item path. None when the API says it does not exist."""
        assert ep.item_path is not None
        url = self._url(ep.item_path.replace("{key}", quote(key, safe="")))
        try:
            response = await self.transport.request_json("GET", url, params=ep.params or None)
        except RestError as exc:
            if exc.category == "not_found":
                return None
            raise
        found, record = pointer_get(response.data, ep.item_records)
        mapped = self._map(ep, record) if found else None
        if mapped is None:
            raise RestError("invalid_response", f"endpoint {ep.id}: the item response has no mappable record")
        if mapped.key != key:
            raise RestError("invalid_response", f"endpoint {ep.id}: the item response is for a different record")
        return mapped

    async def fetch(self, ref: ResourceRef, previous: Any | None = None) -> FetchResult:
        now = datetime.now(timezone.utc)
        mapped = self._pending.pop(ref.uri, None)
        if mapped is None:  # targeted sync (webhook): read the record from its item path
            located = self._locate(ref.uri)
            if located is None:
                return FetchResult(status="error", uri=ref.uri, error="not a resource of this source", fetched_at=now)
            ep, key = located
            if ep.item_path is None:
                return FetchResult(
                    status="error",
                    uri=ref.uri,
                    error=f"endpoint {ep.id} has no item_path (targeted sync)",
                    fetched_at=now,
                )
            try:
                mapped = await self._load_item(ep, key)
            except RestError as exc:
                return FetchResult(status="error", uri=ref.uri, error=self._clean(str(exc)), fetched_at=now)
            if mapped is None:
                return FetchResult(status="gone", uri=ref.uri, fetched_at=now)
        if previous is not None and previous.change_hint == mapped.hint:
            return FetchResult(status="not_modified", uri=ref.uri, change_hint=mapped.hint, fetched_at=now)
        content = self._render(mapped).encode("utf-8")
        if len(content) > self.max_bytes:
            return FetchResult(
                status="error", uri=ref.uri, error=f"record exceeds {self.max_bytes} bytes", fetched_at=now
            )
        return FetchResult(
            status="ok",
            uri=ref.uri,
            content=content,
            content_type="text/html",
            change_hint=mapped.hint,
            public_url=mapped.public_url,
            fetched_at=now,
        )

    async def confirm_missing(self, uri: str) -> bool:
        located = self._locate(uri)
        if located is None or located[0].item_path is None:
            return False  # cannot tell: keep it
        try:
            return await self._load_item(*located) is None
        except Exception:
            return False

    # -- health ---------------------------------------------------------------------------------------------
    async def check(self) -> list[HealthCheck]:
        checks: list[HealthCheck] = []
        if isinstance(self.cfg.auth, OAuth2ClientCredentials):
            try:
                await self.transport.access_token()
                checks.append(HealthCheck("oauth2 token", True, "access token obtained"))
            except RestError as exc:
                return [HealthCheck("oauth2 token", False, self._clean(str(exc)))]
        for ep in self.cfg.endpoints:
            state = PageState(ep.pagination)
            first = state.first()
            try:
                response = await self.transport.request_json(
                    ep.method, self._url(ep.path), params={**ep.params, **first.params}, body=ep.body
                )
                found, records = pointer_get(response.data, ep.records)
                if not found or not isinstance(records, list):
                    checks.append(HealthCheck(f"endpoint {ep.id}", False, "`records` did not resolve to a list"))
                    continue
                mapped = [self._map(ep, r) for r in records[:5]]
                if records and not any(mapped):
                    checks.append(HealthCheck(f"endpoint {ep.id}", False, "no record has a usable `key`"))
                    continue
                checks.append(
                    HealthCheck(
                        f"endpoint {ep.id}", True, f"HTTP {response.status}, {len(records)} record(s) on page 1"
                    )
                )
            except RestError as exc:
                checks.append(HealthCheck(f"endpoint {ep.id}", False, self._clean(str(exc))))
        return checks

    async def aclose(self) -> None:
        await self.transport.aclose()
