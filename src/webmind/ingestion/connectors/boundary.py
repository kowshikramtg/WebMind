"""The engine's trust boundary for connector output.

A connector is code that WebMind runs, but what it *returns* is treated as untrusted data: it can describe resources
of its own source, nothing else. The engine owns the tenant, the source id, the access rules and every write. This
module vets, before anything is stored or recorded:

- resource URIs (non-empty, bounded, no control characters);
- fetch results (they must belong to the resource that was requested; bounded content and metadata; citation URLs
  limited to http/https);
- checkpoints (JSON, bounded) and diagnostics (JSON, bounded, credential-redacted).

It does **not** sandbox a connector: a plugin runs in-process and can do anything the process can. See
``docs/connectors/sdk.md`` for the trust boundary.
"""

from __future__ import annotations

import json
import math
import re
from typing import Any
from urllib.parse import urlsplit

from webmind.ingestion.connectors.base import FetchResult, ResourceRef, redact

MAX_URI_CHARS = 2048
MAX_META_CHARS = 2048  # etag, last_modified, change_hint, content_type, public_url
MAX_CHECKPOINT_BYTES = 64 * 1024
MAX_DIAGNOSTICS_BYTES = 16 * 1024
FETCH_TIMEOUT_SECONDS = 300.0  # one fetch(): a connector that hangs must not hold the sync lease forever
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")


def uri_problem(uri: object) -> str | None:
    if not isinstance(uri, str) or not uri.strip():
        return "the resource URI is empty"
    if len(uri) > MAX_URI_CHARS:
        return f"the resource URI is longer than {MAX_URI_CHARS} characters"
    if _CONTROL.search(uri):
        return "the resource URI contains control characters"
    return None


def vet_result(ref: ResourceRef, result: object, *, max_bytes: int) -> FetchResult:
    """The connector's result for ``ref``, or an ``error`` result saying why it cannot be used."""

    def bad(why: str) -> FetchResult:
        return FetchResult(status="error", uri=ref.uri, error=f"connector returned an unusable result: {why}")

    if not isinstance(result, FetchResult):
        return bad(f"expected FetchResult, got {type(result).__name__}")
    if result.uri != ref.uri:
        return bad("it answered for a different resource than the one requested")
    if result.status == "ok":
        if not isinstance(result.content, (bytes, bytearray)):
            return bad("status 'ok' without content bytes")
        if len(result.content) > max_bytes:
            return bad(f"content of {len(result.content)} bytes exceeds ingestion.max_document_bytes ({max_bytes})")
    for name in ("etag", "last_modified", "change_hint", "content_type", "public_url"):
        value = getattr(result, name)
        if value is not None and (not isinstance(value, str) or len(value) > MAX_META_CHARS):
            return bad(f"{name} is not a string of at most {MAX_META_CHARS} characters")
    if result.public_url:
        parts = urlsplit(result.public_url)
        if parts.scheme not in ("http", "https") or not parts.netloc or _CONTROL.search(result.public_url):
            return result.model_copy(update={"public_url": None})  # a citation link must be a plain web URL
    return result


def clean_checkpoint(state: object) -> tuple[dict[str, Any] | None, str | None]:
    """(checkpoint, problem). A checkpoint that is not a bounded JSON object is dropped: the next sync is a full one."""
    if state is None:
        return None, None
    if not isinstance(state, dict):
        return None, f"checkpoint must be a JSON object, got {type(state).__name__}"
    try:
        raw = json.dumps(state, allow_nan=False)
    except (TypeError, ValueError) as exc:
        return None, f"checkpoint is not JSON-serializable: {exc}"
    if len(raw) > MAX_CHECKPOINT_BYTES:
        return None, f"checkpoint is larger than {MAX_CHECKPOINT_BYTES} bytes"
    return json.loads(raw), None


def _redacted(source: Any, value: Any, depth: int = 0) -> Any:
    if depth > 8:
        return "..."
    if isinstance(value, str):
        return redact(source, value)
    if isinstance(value, dict):
        return {redact(source, str(k)): _redacted(source, v, depth + 1) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_redacted(source, v, depth + 1) for v in value]
    if isinstance(value, float):
        return value if math.isfinite(value) else None  # NaN/inf are not JSON
    return value if value is None or isinstance(value, (bool, int)) else redact(source, str(value))


def clean_diagnostics(source: Any, diagnostics: object) -> dict[str, Any] | None:
    """Diagnostics as bounded, credential-redacted JSON (anything else is dropped; diagnostics never fail a sync)."""
    if not isinstance(diagnostics, dict):
        return None
    try:
        out = _redacted(source, diagnostics)
        raw = json.dumps(out, allow_nan=False)
    except (TypeError, ValueError):
        return None
    if len(raw) > MAX_DIAGNOSTICS_BYTES:
        return {"truncated": True, "reason": f"diagnostics larger than {MAX_DIAGNOSTICS_BYTES} bytes"}
    return out
