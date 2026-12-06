"""Rendering of structured records (database rows, API records) as documents for the parsers.

One implementation, so every structured connector forges nothing: all values are HTML-escaped (a value cannot add
markup, meta tags or script), and access metadata is emitted only from the columns/fields the *operator* mapped
(``webmind:acl:*`` narrows access under policy model 2; ``webmind:label:*`` feeds G2 conditions). An empty ACL
means "no row-level restriction": the source's access rules still apply.
"""

from __future__ import annotations

import html
import re
from collections.abc import Iterable, Mapping, Sequence


def as_list(value: object) -> list[str]:
    """A list of non-empty strings from a list/array value or a comma-separated string."""
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        return [str(x).strip() for x in value if str(x).strip()]
    return [x.strip() for x in str(value).split(",") if x.strip()]


def render_document(
    title: str,
    *,
    fields: Iterable[tuple[str, str]] = (),
    content: Sequence[str] = (),
    labels: Mapping[str, str] | None = None,
    acl_users: Iterable[str] = (),
    acl_groups: Iterable[str] = (),
) -> str:
    esc = html.escape
    head = [f"<title>{esc(title)}</title>"]
    for kind, values in (("users", list(acl_users)), ("groups", list(acl_groups))):
        if values:
            head.append(f'<meta name="webmind:acl:{kind}" content="{esc(",".join(values))}">')
    for label, value in sorted((labels or {}).items()):
        head.append(f'<meta name="webmind:label:{esc(label)}" content="{esc(value)}">')
    body = [f"<h1>{esc(title)}</h1>"]
    items = "".join(f"<li>{esc(name)}: {esc(value)}</li>" for name, value in fields)
    if items:
        body.append(f"<ul>{items}</ul>")
    for text in content:
        if text:
            paragraphs = "".join(f"<p>{esc(p)}</p>" for p in re.split(r"\n\s*\n", text) if p.strip())
            body.append(f"<section>{paragraphs}</section>")
    return f"<!doctype html><html><head>{''.join(head)}</head><body>{''.join(body)}</body></html>"
