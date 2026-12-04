"""Optional host-application authorization callback (policy model 2).

The host decides, for resources WebMind policy has *already allowed*, whether its own backend permission
checks agree. It can only narrow access: WebMind never asks about, and never grants, anything its own policy
denied. Every failure denies the whole batch (fail closed).

Request (``POST <url>``, JSON, ``X-WebMind-Signature: sha256=<hex HMAC-SHA256 of the raw body>``,
``X-WebMind-Request-Id``)::

    {"request_id": "6f1c…", "issued_at": 1764660000,
     "subject": {"type": "user", "id": "u-1042", "tenant": "acme", "authenticated": true, "roles": ["sde_2"]},
     "action": {"name": "documents:read"},
     "evaluations": [{"resource": {"type": "document", "id": "kb/4711", "source": "portal"}}, ...]}

Response (HTTP 200)::

    {"request_id": "6f1c…", "evaluations": [{"decision": true}, {"decision": false}, ...]}

The response must echo ``request_id`` and answer every evaluation, in order, with a JSON boolean. Anything
else (timeout, connection error, non-200, invalid JSON, wrong id, missing/extra answers, non-boolean
decisions) denies every item of that request. Results are not cached: a host revocation applies to the next
request. Each call is audited (``host_authz`` events with counts, never resource content).
"""

from __future__ import annotations

import hashlib
import hmac
import json
import time
import uuid
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import httpx

from webmind.core.config import HostAuthorizationConfig
from webmind.core.types import Principal

if TYPE_CHECKING:
    from webmind.security.audit import AuditLogger


@dataclass(frozen=True)
class HostItem:
    type: str  # "document" | "dataset"
    id: str
    source: str | None = None


@dataclass
class HostResult:
    decisions: list[bool]
    outcome: str  # "ok" or why everything was denied


class HostAuthorizer:
    def __init__(
        self,
        cfg: HostAuthorizationConfig,
        *,
        audit: AuditLogger | None = None,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.cfg = cfg
        self.audit = audit
        self._transport = transport  # tests inject a mock transport

    def applies_to_source(self, source_id: str) -> bool:
        return source_id in self.cfg.sources

    def applies_to_dataset(self, dataset_id: str) -> bool:
        return dataset_id in self.cfg.datasets

    def check(self, p: Principal, items: list[HostItem], action: str) -> HostResult:
        decisions: list[bool] = []
        outcomes: list[str] = []
        for start in range(0, len(items), self.cfg.batch_size):
            batch = items[start : start + self.cfg.batch_size]
            got, outcome = self._call(p, batch, action)
            decisions.extend(got)
            outcomes.append(outcome)
        failure = next((o for o in outcomes if o != "ok"), None)
        result = HostResult(decisions, failure or "ok")
        if self.audit is not None and items:
            self.audit.record(
                p,
                "host_authz",
                decision="error" if failure else ("allow" if all(decisions) else "deny"),
                target=action,
                reason=failure,
                details={"items": len(items), "allowed": sum(decisions), "outcome": result.outcome},
            )
        return result

    def _call(self, p: Principal, batch: list[HostItem], action: str) -> tuple[list[bool], str]:
        deny = [False] * len(batch)
        request_id = uuid.uuid4().hex
        payload: dict[str, Any] = {
            "request_id": request_id,
            "issued_at": int(time.time()),
            "subject": {
                "type": "user",
                "id": p.user_id,
                "tenant": p.tenant_id,
                "authenticated": p.authenticated,
                "roles": sorted(p.roles),
            },
            "action": {"name": action},
            "evaluations": [
                {"resource": {"type": i.type, "id": i.id, **({"source": i.source} if i.source else {})}} for i in batch
            ],
        }
        body = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode()
        signature = hmac.new(self.cfg.secret.get_secret_value().encode(), body, hashlib.sha256).hexdigest()
        headers = {
            "Content-Type": "application/json",
            "X-WebMind-Signature": f"sha256={signature}",
            "X-WebMind-Request-Id": request_id,
        }
        try:
            with httpx.Client(
                timeout=self.cfg.timeout_ms / 1000, transport=self._transport, follow_redirects=False, trust_env=False
            ) as client:
                r = client.post(self.cfg.url, content=body, headers=headers)
        except httpx.TimeoutException:
            return deny, "timeout"
        except httpx.HTTPError as exc:
            return deny, f"unreachable ({type(exc).__name__})"
        if r.status_code != 200:
            return deny, f"HTTP {r.status_code}"
        try:
            data = r.json()
        except ValueError:
            return deny, "invalid JSON"
        if not isinstance(data, dict) or data.get("request_id") != request_id:
            return deny, "request_id mismatch"
        answers = data.get("evaluations")
        if not isinstance(answers, list) or len(answers) != len(batch):
            return deny, "wrong number of answers"
        out: list[bool] = []
        for a in answers:
            if not isinstance(a, dict) or not isinstance(a.get("decision"), bool):
                return deny, "non-boolean decision"
            out.append(a["decision"] is True)
        return out, "ok"
