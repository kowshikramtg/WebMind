"""Connection Hub helpers: troubleshooting and reconfiguring existing sources.

Everything here composes what already exists: the connector's own read-only health check
(``WebMindRuntime.check_source``), the sync status (``WebMindRuntime.sync_status``) and ConfigService for every
configuration change (the caller validates the whole set and writes atomically). Nothing here talks to a source
directly, and no output contains credentials (health details are already scrubbed by the connectors).
"""

from __future__ import annotations

import re
from typing import Any

# (pattern in the lower-cased failure text, what to do). First match wins; order is most specific first.
_HINTS: list[tuple[re.Pattern[str], str]] = [
    (
        re.compile(r"outside the allowed|file_roots"),
        "add the folder's parent to `ingestion.file_roots`, or move the content under an allowed root",
    ),
    (
        re.compile(r"does not exist|no such file|not a directory|is not a directory"),
        "fix the location: `webmind connectors update --id {id} --path <folder>` (or --url)",
    ),
    (
        re.compile(r"permission|access is denied|not permitted|unreadable"),
        "grant the WebMind process read access to the folder and its files",
    ),
    (
        re.compile(r"no parser for .*pip install"),
        "install the parser named in the message, then re-run `webmind connectors test --id {id}`",
    ),
    (
        re.compile(r"robots\.txt disallows"),
        "the site's robots.txt forbids crawling this start page; use a start URL it allows, or ask the site owner",
    ),
    (
        re.compile(r"\b401\b|\b403\b|unauthori[sz]ed|forbidden|invalid.*(token|credential|key)|authentication"),
        "the credentials were rejected: check the environment variable the source references (in .env or your environment) and that it has read access",
    ),
    (
        re.compile(r"certificate|ssl|tls"),
        "TLS verification failed: check the URL scheme and the server's certificate chain (do not disable verification)",
    ),
    (
        re.compile(r"private|blocked|not allowed.*(network|address)|ssrf"),
        "the address resolved to a private network, which WebMind blocks by default; if the source is intentionally internal, set `allow_private_network` on this source",
    ),
    (
        re.compile(r"getaddrinfo|name or service|resolve|dns|nodename"),
        "the host name did not resolve: check the URL for typos and that this machine has DNS access",
    ),
    (
        re.compile(r"refused|timed out|timeout|unreachable|connect"),
        "the source could not be reached: check that it is running, the address and port, firewalls and proxies",
    ),
    (re.compile(r"\b404\b|not found"), "the address was not found: check the URL or path"),
    (
        re.compile(r"\b429\b|rate.?limit|too many requests"),
        "the source is rate limiting WebMind: lower the request rate or sync less often",
    ),
    (
        re.compile(r"\b5\d\d\b|server error"),
        "the source reported a server error: retry later; if it persists, check the source's own status",
    ),
    (
        re.compile(r"records.*did not resolve|no record has a usable|endpoint"),
        "check the endpoint's `records` and `key` paths against a real response (`webmind connectors inspect --id {id}`)",
    ),
    (re.compile(r"syncing elsewhere|lease"), "another sync is running for this source; wait for it or use --wait"),
]


def hint_for(detail: str, source_id: str) -> str | None:
    """A concrete next step for a failure message, or None when nothing specific is known."""
    text = (detail or "").lower()
    for pattern, hint in _HINTS:
        if pattern.search(text):
            return hint.format(id=source_id)
    return None


def summarize(source_id: str, checks: list[dict[str, Any]], status: dict[str, Any] | None) -> dict[str, Any]:
    """One report from a source's health checks and its sync status. ``fixes`` is ordered by importance."""
    fixes: list[str] = []
    rows = []
    for c in checks:
        fix = None if c["ok"] else hint_for(str(c["detail"]), source_id)
        rows.append({"name": c["name"], "ok": bool(c["ok"]), "detail": c["detail"], "fix": fix})
        if fix and fix not in fixes:
            fixes.append(fix)
    job = (status or {}).get("last_job") or {}
    if job.get("status") == "failed" and job.get("error"):
        fix = hint_for(str(job["error"]), source_id)
        if fix and fix not in fixes:
            fixes.append(fix)
    resources = (status or {}).get("resources") or {}
    if status is not None and not job:
        fixes.append(f"nothing has been synchronized yet: run `webmind connectors sync --id {source_id}`")
    elif resources.get("with_errors"):
        fixes.append(
            f"{resources['with_errors']} document(s) were indexed with extraction problems: "
            f"`webmind connectors status --id {source_id}` shows the details"
        )
    healthy = all(r["ok"] for r in rows) and (status is None or status.get("health") != "failing")
    return {
        "source": source_id,
        "healthy": healthy,
        "health": (status or {}).get("health"),
        "checks": rows,
        "last_job": {k: job.get(k) for k in ("status", "mode", "finished_at", "error")} if job else None,
        "fixes": fixes,
    }


_UPDATABLE = {
    "website": ("url",),
    "filesystem": ("path", "patterns"),
}


def apply_update(
    entry: dict[str, Any],
    *,
    url: str | None,
    path: str | None,
    patterns: list[str] | None,
    visibility: str | None,
    roles: list[str] | None,
    interval_minutes: int | None,
) -> list[str]:
    """Change the named settings of one raw source mapping in place; return a description of each change.
    Settings the connector type does not have are refused rather than silently stored. The tenant is never changed:
    indexed content is stored under it, so moving a source means removing it and adding it again."""
    kind = str(entry.get("type"))
    allowed = _UPDATABLE.get(kind, ())
    changes: list[str] = []
    for key, value in (("url", url), ("path", path), ("patterns", patterns)):
        if value in (None, []):
            continue
        if key not in allowed:
            raise ValueError(
                f"`--{key}` does not apply to {kind} sources; edit the source in webmind.yaml (or use --from-file)"
            )
        entry[key] = value
        changes.append(f"{key} -> {value}")
    access = dict(entry.get("access") or {})
    if visibility is not None:
        access["visibility"] = visibility
        if visibility == "public":
            access.pop("roles", None)
        changes.append(f"visibility -> {visibility}")
    if roles is not None:
        if (visibility or access.get("visibility")) != "restricted":
            raise ValueError("--roles only applies to restricted sources")
        access["roles"] = roles
        changes.append(f"roles -> {roles}")
    if visibility is not None or roles is not None:
        entry["access"] = access
    if interval_minutes is not None:
        sync = dict(entry.get("sync") or {})
        sync["interval_minutes"] = interval_minutes
        entry["sync"] = sync
        changes.append(f"sync.interval_minutes -> {interval_minutes}")
    return changes
