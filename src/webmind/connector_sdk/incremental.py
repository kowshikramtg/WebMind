"""Checkpoint helper for change-tracked (incremental) listings.

Use it only when the provider can reliably list "everything changed since T" (an ``updated_since`` filter, a change
feed ...). It implements the engine's checkpoint contract once, so connectors do not each re-invent it:

- the checkpoint is a small JSON object stored by the engine **only** when the whole sync succeeded, so a failed,
  interrupted or truncated sync repeats from the previous checkpoint;
- an incremental listing sets ``changes_only`` and therefore never deletes; every ``full_every``-th sync is a full
  listing that reconciles deletions;
- a ``lookback`` re-reads a little before the checkpoint, to survive clock skew and late-arriving updates.

Typical use::

    class MyConnector(Connector):
        def __init__(self, config, context):
            super().__init__(config, context)
            self.marks = Watermark(["tickets"], enabled=config.incremental, full_every=24)

        def resume(self, checkpoint):  self.marks.resume(checkpoint)
        def checkpoint(self):          return self.marks.checkpoint()

        async def discover(self):
            self.discovery_complete = False
            self.changes_only = self.marks.plan() == "incremental"
            since = self.marks.since("tickets")           # None in a full listing
            async for item in provider.list(updated_since=since):
                self.marks.observe("tickets", item.updated_at)
                yield ResourceRef(uri=item.id, ...)
            self.discovery_complete = not self.changes_only   # only a complete *full* listing may delete
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timedelta, timezone
from typing import Any


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


class Watermark:
    """Per-stream "highest update time seen" watermarks with periodic full reconciliation."""

    def __init__(
        self,
        streams: Sequence[str],
        *,
        enabled: bool = True,
        lookback_seconds: float = 300,
        full_every: int = 24,
    ) -> None:
        if full_every < 1:
            raise ValueError("full_every must be >= 1")
        self.streams = list(streams)
        self.enabled = enabled
        self.lookback = timedelta(seconds=max(0.0, lookback_seconds))
        self.full_every = full_every
        self.mode = "full"
        self._resume: dict[str, Any] | None = None
        self._next: dict[str, Any] | None = None

    def resume(self, checkpoint: dict[str, Any] | None) -> None:
        """Receive the engine's checkpoint (``None``: the first run, a rebuild or a changed configuration)."""
        self._resume = checkpoint if isinstance(checkpoint, dict) else None

    def _stored(self, stream: str) -> datetime | None:
        entry = ((self._resume or {}).get("streams") or {}).get(stream)
        if isinstance(entry, dict) and isinstance(entry.get("value"), str):
            try:
                return _aware(datetime.fromisoformat(entry["value"]))
            except ValueError:
                return None
        return None

    def plan(self) -> str:
        """Decide this run: ``"incremental"`` only if a valid checkpoint exists for every stream and the periodic
        full listing is not due; otherwise ``"full"``. Call at the start of ``discover()``."""
        since_full = (self._resume or {}).get("since_full")
        usable = (
            self.enabled
            and isinstance(since_full, int)
            and since_full + 1 < self.full_every
            and all(self._stored(s) is not None for s in self.streams)
        )
        self.mode = "incremental" if usable else "full"
        self._next = {"streams": {}, "since_full": (since_full + 1) if usable else 0}
        if usable:  # a stream with no changes keeps its watermark
            for stream in self.streams:
                self._next["streams"][stream] = {"value": self._stored(stream).isoformat()}  # type: ignore[union-attr]
        return self.mode

    def since(self, stream: str) -> datetime | None:
        """Where an incremental listing of ``stream`` starts (checkpoint minus lookback); ``None`` in a full one."""
        if self.mode != "incremental":
            return None
        stored = self._stored(stream)
        return stored - self.lookback if stored else None

    def observe(self, stream: str, when: datetime | None) -> None:
        """Record the update time of a listed record; the checkpoint becomes the highest one seen."""
        if when is None or self._next is None:
            return
        when = _aware(when)
        prev = self._next["streams"].get(stream)
        if prev is None or datetime.fromisoformat(prev["value"]) < when:
            self._next["streams"][stream] = {"value": when.isoformat()}

    def checkpoint(self) -> dict[str, Any] | None:
        """The checkpoint to return from ``Connector.checkpoint()`` (``None`` while disabled or before ``plan()``)."""
        if not self.enabled or self._next is None:
            return None
        return self._next
