"""Pagination strategies for REST sources: page/size, offset/limit, cursor, and Link/URL-based.

A strategy turns "what I asked" and "what came back" into the next request (or ``None`` when the listing is
complete). The driver in ``rest.py`` owns the safety rails that apply to every strategy: ``max_pages``,
``max_records``, repeated-page and repeated-cursor/URL detection, and the transport's request budget. A strategy
never decides that a listing is complete on doubt: it stops only on an explicit end (an empty page, ``has_more``
false, total reached, a missing cursor/link, or, when enabled, a short page).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Annotated, Any, Literal
from urllib.parse import urljoin

from pydantic import Field

from webmind.core.config import ConfigModel

_POINTER = r"^(/[^/]*)*$"


class _Base(ConfigModel):
    has_more: str | None = Field(
        default=None, pattern=_POINTER, description="JSON pointer to a boolean; false ends the listing"
    )
    total: str | None = Field(
        default=None, pattern=_POINTER, description="JSON pointer to the total record count (ends the listing)"
    )
    stop_on_short_page: bool = Field(
        default=False, description="Treat a page smaller than the page size as the last one (only if the API is exact)"
    )


class NoPagination(ConfigModel):
    type: Literal["none"] = "none"


class PagePagination(_Base):
    type: Literal["page"]
    page_param: str = Field(default="page", pattern=r"^[A-Za-z_][A-Za-z0-9_.\[\]-]{0,63}$")
    size_param: str | None = Field(default="per_page", pattern=r"^[A-Za-z_][A-Za-z0-9_.\[\]-]{0,63}$")
    size: int = Field(default=100, ge=1, le=10_000)
    start: int = Field(default=1, ge=0, le=1)


class OffsetPagination(_Base):
    type: Literal["offset"]
    offset_param: str = Field(default="offset", pattern=r"^[A-Za-z_][A-Za-z0-9_.\[\]-]{0,63}$")
    limit_param: str = Field(default="limit", pattern=r"^[A-Za-z_][A-Za-z0-9_.\[\]-]{0,63}$")
    size: int = Field(default=100, ge=1, le=10_000)


class CursorPagination(_Base):
    type: Literal["cursor"]
    cursor_param: str = Field(default="cursor", pattern=r"^[A-Za-z_][A-Za-z0-9_.\[\]-]{0,63}$")
    next_cursor: str = Field(pattern=_POINTER, description="JSON pointer to the next cursor in the response body")
    size_param: str | None = Field(default="limit", pattern=r"^[A-Za-z_][A-Za-z0-9_.\[\]-]{0,63}$")
    size: int = Field(default=100, ge=1, le=10_000)


class LinkPagination(_Base):
    """The next page is a URL: an RFC 8288 ``Link: <url>; rel="next"`` header, or a URL in the body."""

    type: Literal["link"]
    source: Literal["header", "body"] = "header"
    next_url: str | None = Field(default=None, pattern=_POINTER, description="Body pointer when source: body")
    size_param: str | None = Field(default=None, pattern=r"^[A-Za-z_][A-Za-z0-9_.\[\]-]{0,63}$")
    size: int = Field(default=100, ge=1, le=10_000)


Pagination = Annotated[
    NoPagination | PagePagination | OffsetPagination | CursorPagination | LinkPagination, Field(discriminator="type")
]


@dataclass
class PageRequest:
    """The next request: query ``params`` for the configured endpoint, or a full ``url`` (link pagination)."""

    params: dict[str, Any] = field(default_factory=dict)
    url: str | None = None
    key: str = ""  # identity of the request, for loop detection


def pointer_get(doc: Any, pointer: str) -> tuple[bool, Any]:
    """Resolve a JSON pointer ('' = the document). Returns (found, value)."""
    cur = doc
    if pointer == "":
        return True, cur
    for raw in pointer.split("/")[1:]:
        part = raw.replace("~1", "/").replace("~0", "~")
        if isinstance(cur, dict) and part in cur:
            cur = cur[part]
        elif isinstance(cur, list) and part.isdigit() and int(part) < len(cur):
            cur = cur[int(part)]
        else:
            return False, None
    return True, cur


_LINK = re.compile(r"<([^>]*)>\s*((?:;\s*[^;,]+)*)")


def next_link(header: str | None, base: str) -> str | None:
    """The ``rel="next"`` target of a Link header, resolved against ``base``."""
    if not header:
        return None
    for match in _LINK.finditer(header):
        params = match.group(2)
        rels = re.findall(r'rel\s*=\s*"?([^";,]+)"?', params, re.I)
        if any("next" in r.lower().split() for r in rels):
            return urljoin(base, match.group(1))
    return None


class PageState:
    """One listing's pagination progress (a fresh instance per endpoint run)."""

    def __init__(self, cfg: Any) -> None:
        self.cfg = cfg
        self.pages = 0
        self.count = 0  # records seen so far (offset and total checks)
        self.stopped = ""  # why the listing ended

    def first(self) -> PageRequest:
        c = self.cfg
        if isinstance(c, PagePagination):
            params: dict[str, Any] = {c.page_param: c.start}
            if c.size_param:
                params[c.size_param] = c.size
            return PageRequest(params, key=f"page={c.start}")
        if isinstance(c, OffsetPagination):
            return PageRequest({c.offset_param: 0, c.limit_param: c.size}, key="offset=0")
        if isinstance(c, (CursorPagination, LinkPagination)) and c.size_param:
            return PageRequest({c.size_param: c.size}, key="first")
        return PageRequest(key="first")

    def advance(self, req: PageRequest, data: Any, headers: Any, n_records: int, url: str) -> PageRequest | None:
        """The request after a page of ``n_records``, or None when the listing is complete (``stopped`` says why)."""
        c = self.cfg
        self.pages += 1
        self.count += n_records
        if isinstance(c, NoPagination):
            self.stopped = "single page"
            return None
        if n_records == 0:
            self.stopped = "empty page"
            return None
        if c.has_more:
            found, more = pointer_get(data, c.has_more)
            if found and more is False:
                self.stopped = "has_more is false"
                return None
        if c.total:
            found, total = pointer_get(data, c.total)
            if found and isinstance(total, int) and not isinstance(total, bool) and self.count >= total:
                self.stopped = "total reached"
                return None
        if isinstance(c, PagePagination):
            if c.stop_on_short_page and c.size_param and n_records < c.size:
                self.stopped = "short page"
                return None
            page = int(req.params[c.page_param]) + 1
            return PageRequest({**req.params, c.page_param: page}, key=f"page={page}")
        if isinstance(c, OffsetPagination):
            if c.stop_on_short_page and n_records < c.size:
                self.stopped = "short page"
                return None
            offset = int(req.params[c.offset_param]) + n_records
            return PageRequest({**req.params, c.offset_param: offset}, key=f"offset={offset}")
        if isinstance(c, CursorPagination):
            found, cursor = pointer_get(data, c.next_cursor)
            if not found or cursor in (None, "", False):
                self.stopped = "no next cursor"
                return None
            if not isinstance(cursor, (str, int)) or isinstance(cursor, bool) or len(str(cursor)) > 2048:
                raise ValueError("the next cursor is not a string or number")
            return PageRequest({**req.params, c.cursor_param: cursor}, key=f"cursor={cursor}")
        assert isinstance(c, LinkPagination)
        if c.source == "header":
            nxt = next_link(headers.get("link") if headers is not None else None, url)
        else:
            found, value = pointer_get(data, c.next_url or "")
            nxt = urljoin(url, value) if found and isinstance(value, str) and value else None
        if not nxt:
            self.stopped = "no next link"
            return None
        return PageRequest(url=nxt, key=f"url={nxt}")
