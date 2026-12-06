"""The `helpdesk` connector: indexes tickets of a helpdesk API.

It depends on ``webmind.connector_sdk`` (the public SDK API) and nothing else of WebMind. What it demonstrates:

- configuration with a secret, an explicit scope (``queues``) and validation across settings (``acl`` needs policy 2);
- listing with cursor pagination, ids and fields treated as untrusted, loop and size guards;
- an incremental listing through the SDK's ``Watermark`` (only because the API's ``updated_since`` is reliable), with
  periodic full listings that reconcile deletions;
- per-ticket access metadata (watchers) that can only narrow access, and a label (queue) for policy conditions;
- scope enforced on every fetch, including targeted (webhook) fetches;
- health check, diagnostics and error classification without credentials in any message.
"""

from __future__ import annotations

import re
from collections.abc import AsyncIterator
from datetime import datetime, timezone
from typing import Any, Literal

from pydantic import field_validator

from webmind.connector_sdk import (
    ClassifiedError,
    Connector,
    ConnectorCapabilities,
    ConnectorConfig,
    ConnectorContext,
    Field,
    HealthCheck,
    InvalidResponse,
    JsonApi,
    PreviousState,
    ResourceRef,
    RetryPolicy,
    SecretStr,
    Watermark,
    as_list,
    connector_type,
    failed,
    fetched,
    missing,
    redact,
    render_document,
    unchanged,
)

SDK_API = "1.0"  # the SDK API this connector was built and tested against (a literal on purpose)
TICKET_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
QUEUE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._-]{0,63}$")
BASE_URL = re.compile(r"^https?://[^/@?#\s]+(/[^?#\s]*)?$")


class HelpdeskConfig(ConnectorConfig):
    type: Literal["helpdesk"]
    base_url: str
    api_key: SecretStr
    queues: list[str] = Field(default_factory=list)  # scope: only these queues (empty: all the key can see)
    include_closed: bool = False
    acl: bool = False  # map ticket watchers to per-ticket access (needs policy_model: 2)
    incremental: bool = False  # only if the API's `updated_since` filter is reliable (it is, for this API)
    lookback_seconds: float = Field(default=300, ge=0, le=86400)
    full_every: int = Field(default=24, ge=1, le=1000)  # every Nth sync is a full listing (reconciles deletions)
    max_tickets: int = Field(default=100_000, ge=1)  # a listing larger than this fails instead of being cut short
    page_size: int = Field(default=50, ge=1, le=200)
    allow_private_network: bool = False
    timeout_seconds: float = Field(default=20.0, gt=0, le=120)
    max_retries: int = Field(default=3, ge=0, le=10)
    backoff_seconds: float = Field(default=0.5, ge=0, le=30)

    @field_validator("base_url")
    @classmethod
    def _base_url(cls, value: str) -> str:
        if not BASE_URL.match(value):
            raise ValueError("base_url must be an http(s) URL without credentials, query or fragment")
        return value.rstrip("/")

    @field_validator("queues")
    @classmethod
    def _queues(cls, value: list[str]) -> list[str]:
        for q in value:
            if not QUEUE.match(q):
                raise ValueError(f"invalid queue name {q!r}")
        return value


def check_config(source: HelpdeskConfig, context: ConnectorContext) -> None:
    if source.acl and context.policy_model < 2:
        raise ValueError(f"source '{source.id}': acl: true needs policy_model: 2")


def _when(value: Any) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


class HelpdeskConnector(Connector):
    def __init__(self, config: HelpdeskConfig, context: ConnectorContext) -> None:
        super().__init__(config, context)
        self.api = JsonApi(
            config.base_url,
            headers={"X-Api-Key": config.api_key.get_secret_value()},
            allow_private_network=config.allow_private_network,
            timeout_seconds=config.timeout_seconds,
            retry=RetryPolicy(max_retries=config.max_retries, backoff_seconds=config.backoff_seconds),
        )
        self.marks = Watermark(
            ["tickets"],
            enabled=config.incremental,
            lookback_seconds=config.lookback_seconds,
            full_every=config.full_every,
        )
        self._stats = {"pages": 0, "tickets": 0, "skipped": 0}

    # -- checkpoints (only used when `incremental` is on) --------------------------------------------------------
    def resume(self, checkpoint: dict[str, Any] | None) -> None:
        self.marks.resume(checkpoint)

    def checkpoint(self) -> dict[str, Any] | None:
        return self.marks.checkpoint()

    # -- scope -------------------------------------------------------------------------------------------------
    def _in_scope(self, ticket: dict[str, Any]) -> bool:
        if self.config.queues and ticket.get("queue") not in self.config.queues:
            return False
        return self.config.include_closed or ticket.get("status") != "closed"

    # -- discovery ---------------------------------------------------------------------------------------------
    async def discover(self) -> AsyncIterator[ResourceRef]:
        self.discovery_complete = False
        self.changes_only = self.marks.plan() == "incremental"
        since = self.marks.since("tickets")
        params: dict[str, Any] = {"limit": self.config.page_size}
        if self.config.queues:
            params["queue"] = list(self.config.queues)
        if since:
            params["updated_since"] = since.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        token: str | None = None
        seen_tokens: set[str] = set()
        while True:
            page = await self.api.get("/api/tickets", {**params, **({"page_token": token} if token else {})})
            tickets = page.get("tickets") if isinstance(page, dict) else None
            if not isinstance(tickets, list):
                raise InvalidResponse("expected an object with a `tickets` list")
            self._stats["pages"] += 1
            for t in tickets:
                key = str(t.get("id", "")) if isinstance(t, dict) else ""
                if not TICKET_ID.match(key) or not self._in_scope(t):
                    self._stats["skipped"] += 1
                    continue
                self._stats["tickets"] += 1
                if self._stats["tickets"] > self.config.max_tickets:
                    raise ClassifiedError(f"more than {self.config.max_tickets} tickets", category="limit_exceeded")
                updated = _when(t.get("updated_at"))
                self.marks.observe("tickets", updated)
                yield ResourceRef(
                    uri=key, title=str(t.get("subject") or key)[:300], change_hint=str(t.get("updated_at") or "")
                )
            token = page.get("next_page_token")
            if not token:
                break
            if token in seen_tokens:
                raise InvalidResponse("the provider repeated a page token")
            seen_tokens.add(str(token))
        self.discovery_complete = not self.changes_only  # only a complete full listing may delete

    # -- fetch -------------------------------------------------------------------------------------------------
    async def fetch(self, ref: ResourceRef, previous: PreviousState | None = None):
        if previous is not None and ref.change_hint and previous.change_hint == ref.change_hint:
            return unchanged(ref)
        if not TICKET_ID.match(ref.uri):
            return failed(ref, "not a valid ticket id")
        try:
            ticket = await self.api.get(f"/api/tickets/{ref.uri}")
        except ClassifiedError as exc:
            return missing(ref) if exc.category == "not_found" else failed(ref, str(exc))
        if not isinstance(ticket, dict) or str(ticket.get("id")) != ref.uri:
            return failed(ref, "unexpected ticket format")
        if not self._in_scope(ticket):  # scope holds for targeted fetches too: a ticket moved out of scope is removed
            return missing(ref)
        queue = str(ticket.get("queue") or "")
        html = render_document(
            str(ticket.get("subject") or ref.uri),
            fields=[
                ("Status", str(ticket.get("status") or "")),
                ("Queue", queue),
                ("Requester", str(ticket.get("requester") or "")),
            ],
            content=[str(ticket.get("description") or ""), *[str(c) for c in (ticket.get("comments") or [])[:50]]],
            labels={"queue": queue} if queue else None,
            acl_users=as_list(ticket.get("watchers")) if self.config.acl else (),
        )
        url = ticket.get("url")
        return fetched(
            ref, html, public_url=url if isinstance(url, str) else None, change_hint=str(ticket.get("updated_at") or "")
        )

    # -- operations ---------------------------------------------------------------------------------------------
    async def check(self) -> list[HealthCheck]:
        try:
            await self.api.get("/api/tickets", {"limit": 1})
            return [HealthCheck("api", True, "reachable, API key accepted")]
        except Exception as exc:
            return [HealthCheck("api", False, redact(self.config, str(exc))[:300])]

    def diagnostics(self) -> dict[str, Any]:
        return {**self.api.snapshot(), **self._stats, "mode": self.marks.mode}

    async def aclose(self) -> None:
        await self.api.aclose()


def connector_types():
    return [
        connector_type(
            "helpdesk",
            description="Tickets of a helpdesk API (queues, comments, watchers as access metadata)",
            config=HelpdeskConfig,
            connector=HelpdeskConnector,
            sdk_api=SDK_API,
            version="0.1.0",
            capabilities=ConnectorCapabilities(
                deletions="full_listing", conditional_fetch=True, incremental=True, webhooks=True, network=True
            ),
            check_config=check_config,
        )
    ]
