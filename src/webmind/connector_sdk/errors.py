"""Error classification and retry semantics of the connector SDK.

Raise (or let propagate) errors that say *what kind* of failure it was, so the engine, ``connectors status`` and the
retry helper can treat them correctly:

=============== ========================================================== =========
category        meaning                                                    retried?
=============== ========================================================== =========
rate_limited    the provider asked you to slow down (HTTP 429, quota)      yes (honour ``retry_after``); safe for any operation
server_error    the provider failed temporarily (HTTP 5xx)                 yes, for idempotent (read) operations
timeout         no answer in time                                          yes, for idempotent operations
connection      DNS, refused, reset, TLS                                   yes, for idempotent operations
auth            credentials rejected or expired                            no
blocked         refused by a network or security policy                    no
invalid_response the provider answered, but not as documented             no
limit_exceeded  a size, page or request limit of the connector was hit     no
not_found       the resource or endpoint does not exist                    no
client_error    the request was rejected (HTTP 4xx other than the above)   no
unexpected      anything else (a bug)                                      no
=============== ========================================================== =========

Messages must never contain credentials: build them from the category, a status code and a host/path. The engine
redacts every error with :func:`webmind.connector_sdk.redact` as a second line of defence, not the first.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass

from webmind.core.errors import ConnectorError

CATEGORIES = (
    "rate_limited",
    "server_error",
    "timeout",
    "connection",
    "auth",
    "blocked",
    "invalid_response",
    "limit_exceeded",
    "not_found",
    "client_error",
    "unexpected",
)
RETRYABLE = frozenset({"rate_limited", "server_error", "timeout", "connection"})


class ClassifiedError(ConnectorError):
    """A connector failure with a category. The category prefixes the message: ``[auth] token rejected``."""

    category = "unexpected"

    def __init__(self, message: str, *, category: str | None = None, retry_after: float | None = None) -> None:
        self.category = category or type(self).category
        if self.category not in CATEGORIES:
            raise ValueError(f"unknown error category {self.category!r}; use one of {', '.join(CATEGORIES)}")
        self.retry_after = retry_after
        super().__init__(f"[{self.category}] {message}")

    @property
    def retryable(self) -> bool:
        return self.category in RETRYABLE


class AuthError(ClassifiedError):
    category = "auth"


class RateLimited(ClassifiedError):
    category = "rate_limited"


class TransientError(ClassifiedError):
    """A temporary provider failure (5xx, overloaded). Pass ``category="timeout"`` or ``"connection"`` if more exact."""

    category = "server_error"


class InvalidResponse(ClassifiedError):
    category = "invalid_response"


class PermanentError(ClassifiedError):
    """The request was rejected and repeating it will not help."""

    category = "client_error"


@dataclass(frozen=True)
class ErrorInfo:
    category: str
    retryable: bool
    retry_after: float | None = None


def classify(exc: BaseException) -> ErrorInfo:
    """Category and retry semantics of any exception: SDK errors, built-in connectors' errors (anything with a
    ``category``), and the usual network exceptions."""
    category = getattr(exc, "category", None)
    if isinstance(category, str) and category in CATEGORIES:
        retry_after = getattr(exc, "retry_after", None)
        retryable = getattr(exc, "retryable", None)
        return ErrorInfo(
            category,
            bool(retryable) if isinstance(retryable, bool) else category in RETRYABLE,
            float(retry_after) if isinstance(retry_after, (int, float)) else None,
        )
    if isinstance(exc, (asyncio.TimeoutError, TimeoutError)):
        return ErrorInfo("timeout", True)
    if isinstance(exc, (ConnectionError, OSError)):
        return ErrorInfo("connection", True)
    name = type(exc).__name__
    if "Timeout" in name:
        return ErrorInfo("timeout", True)
    if "Connect" in name or "Network" in name:
        return ErrorInfo("connection", True)
    return ErrorInfo("unexpected", False)
