"""Conversation history for the signed-in user: list, read, delete, and record interrupted answers.

Authorization rules (all enforced here, not in the HTTP layer):

- Only the user who owns a conversation, in the tenant it belongs to, can read or delete it. Anything else is
  reported exactly like a missing conversation, so ids cannot be probed.
- Anonymous visitors have no history. They all share one key (``anonymous``); listing or reading by that key would
  show one visitor's questions to another.
- Stored citations are never trusted. When a conversation is read, every source the answer was written from is
  checked against the reader's *current* access (``retriever.accessible_resource_ids``, which also applies policy
  model 2 and the configured sources). That is every passage the model was given, not only the cited ones, and
  also for an answer that was interrupted (its partial text has no citations). If any is no longer readable, the
  whole answer is withheld: its text was written from that content, so showing the text would show the content.
- An answer built from a dataset (a table, chart or statistic) depends on field- and row-level rules that cannot be
  re-evaluated without re-running the query. It records the roles and attributes it was produced for, and is
  withheld if the reader's roles or attributes are now different, or the dataset is no longer accessible to them.
  Changes to the *configuration* of dataset rules are not detected (limitation).
- Messages stored before this existed have no source list: only their citations are re-checked.
"""

from __future__ import annotations

import hashlib
import json
import re
from typing import TYPE_CHECKING, Any

from sqlalchemy import delete, func, select

from webmind.core.types import Principal
from webmind.storage.models import Conversation, ConversationMessage

if TYPE_CHECKING:
    from webmind.runtime import WebMindRuntime

WITHHELD = "This answer used a source you can no longer access, so it is not shown."
_MARKER = re.compile(r"\s?\[\d+\]")


class HistoryUnavailable(Exception):
    """The caller has no conversation history (anonymous visitors)."""


def context_fingerprint(principal: Principal) -> str:
    """A stable digest of what the dataset rules saw: tenant, roles and attributes (never the user id)."""
    raw = json.dumps(
        {"t": principal.tenant_id, "r": sorted(principal.roles), "a": principal.attributes}, sort_keys=True, default=str
    )
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


def _require_user(principal: Principal) -> None:
    if not principal.authenticated or not principal.user_id:
        raise HistoryUnavailable("conversation history requires a signed-in user")


class ConversationHistory:
    def __init__(self, runtime: WebMindRuntime) -> None:
        self.rt = runtime

    def list(self, principal: Principal, limit: int = 50, offset: int = 0) -> list[dict[str, Any]]:
        _require_user(principal)
        limit = max(1, min(limit, 200))
        with self.rt.db.session() as s:
            convs = (
                s.execute(
                    select(Conversation)
                    .where(Conversation.tenant_id == principal.tenant_id, Conversation.user_key == principal.user_key)
                    .where(
                        select(ConversationMessage.id)
                        .where(ConversationMessage.conversation_id == Conversation.id)
                        .exists()
                    )
                    .order_by(Conversation.updated_at.desc(), Conversation.id)
                    .limit(limit)
                    .offset(max(0, offset))
                )
                .scalars()
                .all()
            )
            out = []
            for c in convs:
                first = s.execute(
                    select(ConversationMessage.content)
                    .where(ConversationMessage.conversation_id == c.id, ConversationMessage.role == "user")
                    .order_by(ConversationMessage.created_at)
                    .limit(1)
                ).scalar_one_or_none()
                n = s.execute(
                    select(func.count())
                    .select_from(ConversationMessage)
                    .where(ConversationMessage.conversation_id == c.id)
                ).scalar_one()
                out.append(
                    {
                        "id": c.id,
                        "title": (first or "")[:80],
                        "updated_at": c.updated_at.isoformat() if c.updated_at else None,
                        "messages": int(n),
                    }
                )
            return out

    def _owned(self, s: Any, principal: Principal, conversation_id: str) -> Conversation | None:
        conv = s.get(Conversation, conversation_id)
        if conv is None or conv.tenant_id != principal.tenant_id or conv.user_key != principal.user_key:
            return None
        return conv

    def get(self, principal: Principal, conversation_id: str) -> dict[str, Any] | None:
        """The conversation with citations re-authorized for ``principal``, or None if it is not theirs."""
        _require_user(principal)
        with self.rt.db.session() as s:
            conv = self._owned(s, principal, conversation_id)
            if conv is None:
                return None
            rows = (
                s.execute(
                    select(ConversationMessage)
                    .where(ConversationMessage.conversation_id == conv.id)
                    .order_by(ConversationMessage.created_at, ConversationMessage.role.desc())
                )
                .scalars()
                .all()
            )
            raw = [
                {
                    "id": m.id,
                    "role": m.role,
                    "content": m.content,
                    "intent": m.intent,
                    "created_at": m.created_at.isoformat() if m.created_at else None,
                    "meta": dict(m.meta or {}),
                }
                for m in rows
            ]
            updated = conv.updated_at.isoformat() if conv.updated_at else None

        def needed(meta: dict[str, Any]) -> set[str]:
            ids = {c.get("resource_id") for c in meta.get("citations", [])}
            ids |= {n.get("resource_id") for n in meta.get("navigation", [])}
            ids |= set(meta.get("sources", []))
            ids.discard(None)
            return ids  # type: ignore[return-value]

        cited: set[str] = set().union(*(needed(m["meta"]) for m in raw)) if raw else set()
        allowed = set(self.rt.retriever.accessible_resource_ids(principal)) if cited else set()
        datasets_ok = {d.id for d in self.rt.datasets.accessible(principal)}
        here = context_fingerprint(principal)
        messages = []
        for m in raw:
            meta = m.pop("meta")
            citations = meta.get("citations", [])
            navigation = meta.get("navigation", [])
            used = meta.get("datasets", [])
            stale = ("context" in meta and meta["context"] != here) or not set(used) <= datasets_ok
            withheld = m["role"] == "assistant" and (not needed(meta) <= allowed or stale)
            if withheld:
                m["content"], citations, navigation = WITHHELD, [], []
            messages.append(
                {
                    **m,
                    "citations": citations,
                    "navigation": navigation,
                    "interrupted": bool(meta.get("interrupted")),
                    "withheld": withheld,
                }
            )
        return {"id": conversation_id, "updated_at": updated, "messages": messages}

    def delete(self, principal: Principal, conversation_id: str) -> bool:
        _require_user(principal)
        with self.rt.db.session() as s:
            conv = self._owned(s, principal, conversation_id)
            if conv is None:
                return False
            # Explicit, so it does not depend on the database enforcing the foreign key's ON DELETE CASCADE.
            s.execute(delete(ConversationMessage).where(ConversationMessage.conversation_id == conv.id))
            s.delete(conv)
            return True

    def record_interrupted(
        self, principal: Principal, conversation_id: str, question: str, partial: str, sources: list[str] | None = None
    ) -> None:
        """Keep the question and whatever was generated when the client stopped or dropped. Markers like [2] are
        removed: no citation list was produced, so they would point at nothing."""
        text = _MARKER.sub("", partial).strip()
        with self.rt.db.session() as s:
            conv = self._owned(s, principal, conversation_id) if principal.authenticated else None
            if conv is None and principal.authenticated:
                return
            if conv is not None:
                s.add(ConversationMessage(conversation_id=conv.id, role="user", content=question))
                s.add(
                    ConversationMessage(
                        conversation_id=conv.id,
                        role="assistant",
                        content=text[:20000],
                        meta={
                            "citations": [],
                            "navigation": [],
                            "sources": sorted(set(sources or [])),
                            "interrupted": True,
                        },
                    )
                )
