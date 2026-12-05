"""Bounded, fail-closed JWKS key sets for tenant identity providers (G1).

One :class:`JwksKeySet` per configured provider. Keys are fetched from the provider's configured ``jwks_url`` (or
read from ``jwks_file``) only: there is no discovery, no redirect is followed, responses are size- and
count-limited, and only signing keys whose type fits the provider's algorithm allowlist are kept.

Caching and rotation:

- Keys are cached for ``jwks_cache_seconds``. After that they are refetched before use; if the refetch fails,
  verification fails (fail closed): expired keys are never used.
- A token naming an unknown ``kid`` triggers one refetch (rotation), at most once per
  ``jwks_refresh_min_seconds``, so an attacker cannot turn unknown key ids into a request flood. If the key is
  still unknown, the token is rejected.
"""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx

from webmind.core.config import IdentityProviderConfig
from webmind.core.errors import AuthenticationError, ConfigurationError

MAX_JWKS_BYTES = 256 * 1024
MAX_KEYS = 50
_KTY_FOR = {"RS": "RSA", "PS": "RSA", "ES": "EC"}


class JwksUnavailable(AuthenticationError):
    """The provider's keys could not be obtained (network, status, format). Always rejects the token."""


class JwksKeySet:
    def __init__(
        self,
        idp: IdentityProviderConfig,
        *,
        base_dir: str = ".",
        transport: httpx.BaseTransport | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        try:
            import cryptography  # noqa: F401  (RS*/PS*/ES* verification)
        except ImportError as exc:
            raise ConfigurationError(
                f"identity provider '{idp.id}' needs the 'rsa' extra: pip install 'webmind[rsa]'"
            ) from exc
        self.idp = idp
        self.base_dir = base_dir
        self._transport = transport
        self._clock = clock
        self._lock = threading.Lock()
        self._keys: dict[str | None, Any] = {}
        self._fetched_at: float | None = None
        self._last_attempt: float | None = None
        self.fetches = 0  # observability (doctor, tests)
        self._ktys = {_KTY_FOR[a[:2]] for a in idp.algorithms}

    # -- public --------------------------------------------------------------------------
    def key_for(self, kid: str | None) -> Any:
        """The verification key for ``kid``. Raises :class:`AuthenticationError` (fail closed)."""
        with self._lock:
            now = self._clock()
            if self._fetched_at is None or now - self._fetched_at >= self.idp.jwks_cache_seconds:
                self._refresh(now)  # first use, or cache expired: never verify with expired keys
            elif kid not in self._keys and self._may_refresh(now):
                self._refresh(now)  # unknown kid: maybe the provider rotated its keys
            if kid is None:
                if self.idp.require_kid:
                    raise AuthenticationError("invalid token: no key id (kid)")
                if len(self._keys) != 1:
                    raise AuthenticationError("invalid token: no key id (kid) and the provider has several keys")
                return next(iter(self._keys.values()))
            if kid not in self._keys:
                raise AuthenticationError("invalid token: unknown signing key")
            return self._keys[kid]

    def describe(self) -> dict[str, Any]:
        """Key ids and types (public metadata only) for diagnostics."""
        with self._lock:
            self._refresh(self._clock())
            return {"keys": len(self._keys), "kids": sorted(str(k) for k in self._keys)}

    # -- internals ----------------------------------------------------------------------
    def _may_refresh(self, now: float) -> bool:
        return self._last_attempt is None or now - self._last_attempt >= self.idp.jwks_refresh_min_seconds

    def _refresh(self, now: float) -> None:
        self._last_attempt = now
        try:
            raw = self._load()
            keys = self._parse(raw)
        except AuthenticationError:
            self._keys, self._fetched_at = {}, None  # drop expired/unusable keys: fail closed
            raise
        self._keys, self._fetched_at = keys, now
        self.fetches += 1

    def _load(self) -> bytes:
        idp = self.idp
        if idp.jwks_file is not None:
            path = Path(idp.jwks_file)
            if not path.is_absolute():
                path = Path(self.base_dir) / path
            try:
                data = path.read_bytes()
            except OSError as exc:
                raise JwksUnavailable(f"identity provider '{idp.id}': JWKS file unreadable") from exc
            if len(data) > MAX_JWKS_BYTES:
                raise JwksUnavailable(f"identity provider '{idp.id}': JWKS too large")
            return data
        assert idp.jwks_url is not None
        try:
            with (
                httpx.Client(
                    transport=self._transport,
                    timeout=idp.jwks_timeout_ms / 1000,
                    follow_redirects=False,  # a redirect could lead anywhere: never followed
                    trust_env=False,  # no proxy settings from the environment
                ) as client,
                client.stream("GET", idp.jwks_url, headers={"Accept": "application/json"}) as resp,
            ):
                if resp.status_code != 200:
                    raise JwksUnavailable(f"identity provider '{idp.id}': JWKS endpoint answered {resp.status_code}")
                chunks, size = [], 0
                for chunk in resp.iter_bytes():
                    size += len(chunk)
                    if size > MAX_JWKS_BYTES:
                        raise JwksUnavailable(f"identity provider '{idp.id}': JWKS too large")
                    chunks.append(chunk)
                return b"".join(chunks)
        except httpx.HTTPError as exc:
            raise JwksUnavailable(f"identity provider '{idp.id}': JWKS unavailable ({type(exc).__name__})") from exc

    def _parse(self, raw: bytes) -> dict[str | None, Any]:
        from jwt import PyJWK
        from jwt.exceptions import PyJWKError

        idp = self.idp
        try:
            doc = json.loads(raw)
        except ValueError as exc:
            raise JwksUnavailable(f"identity provider '{idp.id}': JWKS is not JSON") from exc
        entries = doc.get("keys") if isinstance(doc, dict) else None
        if not isinstance(entries, list) or len(entries) > MAX_KEYS:
            raise JwksUnavailable(f"identity provider '{idp.id}': JWKS needs a 'keys' list of at most {MAX_KEYS}")
        keys: dict[str | None, Any] = {}
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            if entry.get("kty") not in self._ktys:  # symmetric (oct) and unrelated key types are ignored
                continue
            if entry.get("use", "sig") != "sig":
                continue
            if "d" in entry or "p" in entry:  # never accept private key material as a verification key
                continue
            alg = entry.get("alg")
            if alg is not None and alg not in idp.algorithms:
                continue
            kid = entry.get("kid")
            if kid is not None and not isinstance(kid, str):
                continue
            try:
                jwk = PyJWK(entry, algorithm=alg or self._default_alg(entry))
            except (PyJWKError, ValueError, TypeError):
                continue
            if kid in keys:  # duplicate kid: ambiguous, so the kid is unusable
                keys[kid] = None
                continue
            keys[kid] = (jwk.key, alg)
        usable = {k: v for k, v in keys.items() if v is not None}
        if not usable:
            raise JwksUnavailable(f"identity provider '{idp.id}': JWKS has no usable signing key")
        return usable

    def _default_alg(self, entry: dict[str, Any]) -> str:
        for alg in self.idp.algorithms:
            if _KTY_FOR[alg[:2]] == entry.get("kty"):
                if entry.get("kty") == "EC":
                    want = {"P-256": "ES256", "P-384": "ES384", "P-521": "ES512"}.get(entry.get("crv", ""))
                    if want in self.idp.algorithms:
                        return want
                    continue
                return alg
        raise ValueError("no allowed algorithm for this key")
