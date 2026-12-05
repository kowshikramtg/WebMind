"""G1: per-tenant identity providers, JWKS verification and claim mapping, through the live paths.

Real keys (RSA for the default tenant's provider, EC P-256 for globex's), real JWKS documents and real signature
verification. Only the network is replaced in most tests (an httpx transport serving the JWKS JSON); one test
serves JWKS from a real local HTTP server.
"""

from __future__ import annotations

import base64
import copy
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import httpx
import jwt
import pytest

pytest.importorskip("cryptography", reason="identity providers need the rsa extra (cryptography)")

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from fastapi.testclient import TestClient
from jwt.algorithms import ECAlgorithm, RSAAlgorithm
from tests.conftest import JWT_SECRET
from tests.security.test_governance_v2 import HOST_SECRET, Host
from tests.security.test_tenant_governance import GLOBEX_URL, REPORT, _visible, tenant_dict

from webmind.api.app import create_app
from webmind.cli.main import main as cli
from webmind.core.config import config_from_dict
from webmind.core.config_service import ConfigService
from webmind.core.errors import AuthenticationError, ConfigurationError
from webmind.runtime import WebMindRuntime
from webmind.security.explain import explain_resource, principal_from_args
from webmind.security.identity import issue_token
from webmind.security.policy_tools import decisions

pytestmark = pytest.mark.security

LUMEN_ISS = "https://login.lumen.example/"
LUMEN_JWKS = "https://login.lumen.example/.well-known/jwks.json"
GLOBEX_ISS = "https://globex.okta.example/oauth2/default"
GLOBEX_JWKS = "https://globex.okta.example/oauth2/default/v1/keys"
AUD = "webmind"


# ------------------------------------------------------------------------------------------------ keys and tokens


class Signer:
    """A provider's signing key pair and its public JWKS entry."""

    def __init__(self, kind: str, kid: str):
        self.kind, self.kid = kind, kid
        if kind == "RSA":
            self.private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
            self.alg = "RS256"
            self.jwk = json.loads(RSAAlgorithm.to_jwk(self.private.public_key()))
        else:
            self.private = ec.generate_private_key(ec.SECP256R1())
            self.alg = "ES256"
            self.jwk = json.loads(ECAlgorithm.to_jwk(self.private.public_key()))
        self.jwk.update(kid=kid, use="sig", alg=self.alg)
        self.pem = self.private.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
        )

    def sign(self, claims: dict, *, alg: str | None = None, kid: str | None = "same", headers: dict | None = None):
        h = {"kid": self.kid if kid == "same" else kid, **(headers or {})}
        if h["kid"] is None:
            del h["kid"]
        return jwt.encode(claims, self.pem, algorithm=alg or self.alg, headers=h)


LUMEN_KEY = Signer("RSA", "lumen-2026-1")
GLOBEX_KEY = Signer("EC", "globex-a")


def lumen_claims(sub="dee", roles=("employee",), **extra):
    now = int(time.time())
    return {"iss": LUMEN_ISS, "aud": AUD, "sub": sub, "iat": now, "exp": now + 600, "roles": list(roles), **extra}


def globex_claims(sub="gus", roles=("gx-editor",), **extra):
    now = int(time.time())
    return {
        "iss": GLOBEX_ISS,
        "aud": [AUD, "other-api"],
        "uid": sub,
        "org": "globex",
        "iat": now,
        "exp": now + 600,
        "realm_access": {"roles": list(roles)},
        "dept": "research",
        "groups": ["globex-staff"],
        "email": f"{sub}@globex.example",
        **extra,
    }


class Jwks:
    """The providers' JWKS endpoints (network replaced; documents and keys are real)."""

    def __init__(self):
        self.docs = {LUMEN_JWKS: [LUMEN_KEY.jwk], GLOBEX_JWKS: [GLOBEX_KEY.jwk]}
        self.mode = "ok"
        self.calls: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        self.calls.append(url)
        if self.mode == "down":
            raise httpx.ConnectError("provider down", request=request)
        if self.mode == "500":
            return httpx.Response(503)
        if self.mode == "redirect":
            return httpx.Response(302, headers={"Location": "http://169.254.169.254/latest/meta-data"})
        if self.mode == "huge":
            return httpx.Response(200, content=b"{" + b" " * (300 * 1024) + b"}")
        if url not in self.docs:
            return httpx.Response(404)
        return httpx.Response(200, json={"keys": self.docs[url]})


IDENTITY = {
    "default": {
        "providers": [
            {
                "id": "lumen-idp",
                "issuer": LUMEN_ISS,
                "audiences": [AUD],
                "algorithms": ["RS256"],
                "jwks_url": LUMEN_JWKS,
                "claims": {"roles": "roles", "attributes": {"department": "department", "account": "account"}},
            }
        ]
    },
    "globex": {
        "providers": [
            {
                "id": "globex-okta",
                "issuer": GLOBEX_ISS,
                "audiences": [AUD],
                "algorithms": ["ES256"],
                "jwks_url": GLOBEX_JWKS,
                "claims": {
                    "subject": "uid",
                    "tenant": "org",
                    "roles": "/realm_access/roles",
                    "role_map": {"gx-editor": "editor", "gx-auditor": "auditor", "gx-staff": "employee"},
                    "groups": "groups",
                    "email": "email",
                    "attributes": {"department": "dept"},
                },
            }
        ]
    },
}


def fed_dict(demo_dir: Path, *, identity=None, shared: bool = True, host=None) -> dict:
    data = tenant_dict(demo_dir, host=host)
    data["security"]["authentication"]["mode"] = "host_application"
    data["security"]["authentication"]["jwt"]["enabled"] = shared
    for tenant, block in copy.deepcopy(IDENTITY if identity is None else identity).items():
        data["security"]["tenants"].setdefault(tenant, {})["identity"] = block
    return data


async def make_rt(demo_dir: Path, data: dict, jwks: Jwks, *, sync: bool = True) -> WebMindRuntime:
    rt = WebMindRuntime(config_from_dict(data, base_dir=demo_dir), llm=False, reranker=False)
    for _, _, keys in rt.identity.providers.values():
        keys._transport = httpx.MockTransport(jwks)
    await rt.initialize()
    if sync:
        await rt.sync()
    return rt


@pytest.fixture
def jwks():
    return Jwks()


@pytest.fixture
async def fed(demo_dir, jwks):
    rt = await make_rt(demo_dir, fed_dict(demo_dir), jwks)
    yield rt
    await rt.close()


def rejected(rt, token, match=""):
    with pytest.raises(AuthenticationError, match=match):
        rt.identity.verify(token)


# ------------------------------------------------------------------------------------------------ configuration


def _cfg(demo_dir, mutate):
    data = fed_dict(demo_dir)
    mutate(data)
    return config_from_dict(data, base_dir=demo_dir)


def _gx(d):
    return d["security"]["tenants"]["globex"]["identity"]["providers"][0]


@pytest.mark.parametrize(
    "mutate, match",
    [
        (lambda d: _gx(d).update(jwks_url="http://globex.okta.example/keys"), "must use https"),
        (
            lambda d: _gx(d).update(jwks_url="https://169.254.169.254/keys", jwks_hosts=["169.254.169.254"]),
            "private, link-local or reserved",
        ),
        (lambda d: _gx(d).update(jwks_url="https://evil.example/keys"), "neither the issuer's host"),
        (lambda d: _gx(d).update(jwks_url="https://user:pw@globex.okta.example/k"), "credentials"),
        (lambda d: _gx(d).update(jwks_file="keys.json"), "exactly one of jwks_url or jwks_file"),
        (lambda d: _gx(d).update(algorithms=["HS256"]), "algorithms"),
        (lambda d: _gx(d).update(algorithms=["none"]), "algorithms"),
        (
            lambda d: _gx(d).update(issuer=LUMEN_ISS, audiences=[AUD], jwks_hosts=["globex.okta.example"]),
            "both accept issuer",
        ),
        (
            lambda d: _gx(d)["claims"]["role_map"].update({"gx-root": "manager"}),
            "only roles of tenant 'globex' can be mapped",
        ),
        (lambda d: _gx(d)["claims"]["attributes"].update(groups="grp"), "'groups' is reserved"),
        (lambda d: _gx(d)["claims"].update(required=["name"]), "claims.name is not mapped"),
        (lambda d: d["security"]["authentication"]["jwt"].update(issuer=GLOBEX_ISS), "must be distinguishable"),
        (
            lambda d: d["app"].update(environment="production") or _gx(d).update(jwks_url="http://127.0.0.1:9/k"),
            "not allowed in production",
        ),
        (lambda d: d["security"]["authentication"].update(mode="public"), "need security.authentication.mode"),
        (
            lambda d: (
                [d["security"]["tenants"][t].pop("identity") for t in ("default", "globex")]
                and d["security"]["authentication"]["jwt"].update(enabled=False)
            ),
            "no token could ever be accepted",
        ),
        (lambda d: _gx(d).update(id="lumen-idp"), "provider ids must be unique"),
    ],
)
def test_unsafe_or_ambiguous_provider_configuration_is_rejected(demo_dir, mutate, match):
    with pytest.raises(ConfigurationError, match=match):
        _cfg(demo_dir, mutate)


def test_identity_findings(demo_dir):
    data = fed_dict(demo_dir)
    data["security"]["tenants"]["default"]["identity"]["allow_shared_secret"] = True
    data["security"]["tenants"]["globex"]["identity"]["providers"][0]["claims"]["attributes"] = {}
    data["security"]["tenants"]["globex"]["policies"].append(
        {"id": "gx-dept", "effect": "deny", "subjects": {"attributes": {"clearance": ["low"]}},
         "resources": {"sources": ["globex_docs"]}}
    )  # fmt: skip
    found = [str(f) for f in ConfigService.check(config_from_dict(data, base_dir=demo_dir))]
    assert any("allow_shared_secret: true" in f for f in found)
    assert any("attribute 'clearance' is used" in f and "globex-okta" in f for f in found)
    assert any("values are used as role names directly" in f and "lumen-idp" in f for f in found)


# ------------------------------------------------------------------------------------------------ verification


async def test_each_tenant_trusts_only_its_own_provider(fed):
    d = fed.identity.verify(LUMEN_KEY.sign(lumen_claims(department="research", clearance="top")))
    assert (d.tenant_id, d.user_id, d.identity_provider, d.issuer) == ("default", "dee", "lumen-idp", LUMEN_ISS)
    assert d.roles == {"employee"} and "records:read" in d.capabilities
    assert d.attributes == {"department": "research"}  # `clearance` is not mapped: never an attribute
    g = fed.identity.verify(GLOBEX_KEY.sign(globex_claims(roles=["gx-editor", "gx-superadmin", "admin"])))
    assert (g.tenant_id, g.user_id, g.identity_provider, g.email) == (
        "globex",
        "gus",
        "globex-okta",
        "gus@globex.example",
    )
    assert g.roles == {"editor"}  # role_map: unmapped provider roles (even one named "admin") are dropped
    assert g.attributes == {"department": "research", "groups": ["globex-staff"]}
    # Same user id and role name in both tenants: two unrelated principals.
    a = fed.identity.verify(LUMEN_KEY.sign(lumen_claims(sub="alex", roles=["employee"])))
    b = fed.identity.verify(GLOBEX_KEY.sign(globex_claims(sub="alex", roles=["gx-staff"])))
    assert a.roles == b.roles == {"employee"} and a.tenant_id != b.tenant_id
    assert "records:read" in a.capabilities and "records:read" not in b.capabilities


async def test_cross_tenant_replay_and_key_confusion_are_rejected(fed):
    # Signed by default's key, claiming globex's issuer: globex's JWKS does not know the key.
    rejected(fed, LUMEN_KEY.sign(globex_claims(), alg="RS256"), "algorithm not allowed")
    forged_kid = LUMEN_KEY.sign(globex_claims(), alg="RS256", kid=GLOBEX_KEY.kid)
    rejected(fed, forged_kid, "not allowed")
    other_ec = Signer("EC", GLOBEX_KEY.kid)  # an attacker's key reusing globex's kid
    rejected(fed, other_ec.sign(globex_claims()), "Signature verification failed")
    # Lumen's valid token cannot be made a globex token: the tenant is bound to the provider, not the claims.
    d = fed.identity.verify(LUMEN_KEY.sign(lumen_claims(tenant="globex", org="globex")))
    assert d.tenant_id == "default"
    # Globex's provider requires its tenant claim to match.
    rejected(fed, GLOBEX_KEY.sign(globex_claims(org="default")), "does not match the identity provider's tenant")
    rejected(fed, GLOBEX_KEY.sign({k: v for k, v in globex_claims().items() if k != "org"}), "tenant claim is missing")
    # A token of one tenant's audience presented with another's: rejected, not re-routed.
    rejected(fed, LUMEN_KEY.sign(lumen_claims(aud="other-api")), "audience not accepted")


@pytest.mark.parametrize(
    "make, match",
    [
        # an issuer no provider trusts goes to the shared key, which only accepts HS256: rejected
        (lambda: LUMEN_KEY.sign(lumen_claims(iss="https://login.lumen.example")), "alg value is not allowed"),
        (lambda: LUMEN_KEY.sign(lumen_claims(exp=int(time.time()) - 120)), "expired"),
        (lambda: LUMEN_KEY.sign(lumen_claims(nbf=int(time.time()) + 600)), "not yet valid"),
        (
            lambda: LUMEN_KEY.sign(lumen_claims(iat=int(time.time()) + 600, exp=int(time.time()) + 900)),
            "issued in the future|not yet valid",
        ),
        (lambda: LUMEN_KEY.sign(lumen_claims(exp=int(time.time()) + 7200)), "lifetime"),
        (lambda: LUMEN_KEY.sign({k: v for k, v in lumen_claims().items() if k != "exp"}), "exp"),
        (lambda: LUMEN_KEY.sign(lumen_claims(), alg="RS512"), "algorithm not allowed"),
        (lambda: LUMEN_KEY.sign(lumen_claims(), kid="unknown-kid"), "unknown signing key"),
        (lambda: LUMEN_KEY.sign(lumen_claims(), kid=None), "no key id"),
        (lambda: jwt.encode(lumen_claims(), None, algorithm="none"), "algorithm not allowed"),
        (lambda: _tamper(LUMEN_KEY.sign(lumen_claims(roles=["employee"])), roles=["admin"]), "Signature"),
        (lambda: _alg_confusion(), "algorithm not allowed"),
        (lambda: LUMEN_KEY.sign(lumen_claims(sub="")), "subject"),
        (lambda: LUMEN_KEY.sign(lumen_claims(roles=[1, 2])), "roles must be a string or a list"),
        (lambda: LUMEN_KEY.sign(lumen_claims(department={"nested": "x"})), "unsupported type"),
        (lambda: _duplicate_claims(), "duplicate claim names"),
    ],
)
async def test_invalid_tokens_are_rejected(fed, make, match):
    rejected(fed, make(), match)


def _tamper(token: str, **changes) -> str:
    head, payload, sig = token.split(".")
    claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    claims.update(changes)
    body = base64.urlsafe_b64encode(json.dumps(claims).encode()).rstrip(b"=").decode()
    return f"{head}.{body}.{sig}"


def _alg_confusion() -> str:
    """HS256 signed with the provider's public key as the HMAC secret (the classic confusion attack)."""
    pub = LUMEN_KEY.private.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    header = {"alg": "HS256", "typ": "JWT", "kid": LUMEN_KEY.kid}
    seg = lambda b: base64.urlsafe_b64encode(b).rstrip(b"=").decode()  # noqa: E731
    signing = f"{seg(json.dumps(header).encode())}.{seg(json.dumps(lumen_claims(roles=['admin'])).encode())}"
    import hashlib
    import hmac

    return f"{signing}.{seg(hmac.new(pub, signing.encode(), hashlib.sha256).digest())}"


def _duplicate_claims() -> str:
    """A correctly signed token whose payload names `roles` twice (parsers disagree on which one wins)."""
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import padding

    c = lumen_claims()
    body = json.dumps(c)[:-1] + ', "roles": ["admin"]}'
    seg = lambda b: base64.urlsafe_b64encode(b).rstrip(b"=").decode()  # noqa: E731
    signing = f"{seg(json.dumps({'alg': 'RS256', 'kid': LUMEN_KEY.kid}).encode())}.{seg(body.encode())}"
    sig = LUMEN_KEY.private.sign(signing.encode(), padding.PKCS1v15(), hashes.SHA256())
    return f"{signing}.{seg(sig)}"


# ------------------------------------------------------------------------------------------------ claim mapping


async def test_missing_empty_null_and_required_claims(demo_dir, jwks):
    ident = copy.deepcopy(IDENTITY)
    ident["globex"]["providers"][0]["claims"]["required"] = ["groups", "email"]
    rt = await make_rt(demo_dir, fed_dict(demo_dir, identity=ident), jwks, sync=False)
    try:
        base = globex_claims()
        no_roles = {k: v for k, v in base.items() if k != "realm_access"}
        assert rt.identity.verify(GLOBEX_KEY.sign(no_roles)).roles == frozenset()  # missing roles: none
        p = rt.identity.verify(GLOBEX_KEY.sign(dict(base, groups=[])))
        assert p.attributes["groups"] == []  # present but empty: kept as empty (missing would be absent)
        rejected(rt, GLOBEX_KEY.sign({k: v for k, v in base.items() if k != "groups"}), "required claim for groups")
        rejected(rt, GLOBEX_KEY.sign(dict(base, email=None)), "required claim for email")  # null is missing
        p = rt.identity.verify(GLOBEX_KEY.sign(dict(base, dept=None)))
        assert "department" not in p.attributes  # null attribute: absent
        dup = rt.identity.verify(GLOBEX_KEY.sign(dict(base, realm_access={"roles": ["gx-editor", "gx-editor", ""]})))
        assert dup.roles == {"editor"}
        rejected(rt, GLOBEX_KEY.sign(dict(base, email=["a@b"])), "email must be a string")
    finally:
        await rt.close()


async def test_untrusted_claims_never_become_attributes_and_cannot_widen_access(fed):
    # The 0.1 `attributes` claim object is not part of this provider's mapping: ignored entirely.
    p = fed.identity.verify(LUMEN_KEY.sign(lumen_claims(attributes={"department": "research"})))
    assert p.attributes == {}
    e = explain_resource(fed, p, REPORT, source_id="documents")
    assert e.decision == "DENY"  # the research report needs department, which the token did not verifiably carry
    ok = fed.identity.verify(LUMEN_KEY.sign(lumen_claims(department="research")))
    assert explain_resource(fed, ok, REPORT, source_id="documents").decision == "ALLOW"


# ------------------------------------------------------------------------------------------------ JWKS behaviour


def _keys(rt, provider):
    return rt.identity.providers[provider][2]


async def test_jwks_rotation_caching_and_refresh_limits(fed, jwks):
    ks = _keys(fed, "lumen-idp")
    now = [1000.0]
    ks._clock = lambda: now[0]
    ks._fetched_at = None
    assert fed.identity.verify(LUMEN_KEY.sign(lumen_claims()))
    first = ks.fetches
    for _ in range(5):
        fed.identity.verify(LUMEN_KEY.sign(lumen_claims()))
    assert ks.fetches == first  # cached
    # Rotation: the provider publishes a new key; a token with the new kid triggers one refresh.
    new = Signer("RSA", "lumen-2026-2")
    jwks.docs[LUMEN_JWKS] = [LUMEN_KEY.jwk, new.jwk]
    now[0] += 61
    assert fed.identity.verify(new.sign(lumen_claims())).user_id == "dee"
    assert ks.fetches == first + 1
    # Unknown key ids cannot force refetches faster than jwks_refresh_min_seconds.
    for i in range(20):
        rejected(fed, new.sign(lumen_claims(), kid=f"bogus-{i}"), "unknown signing key")
    assert ks.fetches == first + 1
    # The old key is retired; once the cache is refreshed, tokens signed with it fail.
    jwks.docs[LUMEN_JWKS] = [new.jwk]
    now[0] += 901
    rejected(fed, LUMEN_KEY.sign(lumen_claims()), "unknown signing key")


@pytest.mark.parametrize("mode", ["down", "500", "redirect", "huge"])
async def test_provider_outage_fails_closed_without_shared_key_fallback(fed, jwks, mode):
    ks = _keys(fed, "lumen-idp")
    now = [5000.0]
    ks._clock = lambda: now[0]
    ks._fetched_at = None
    token = LUMEN_KEY.sign(lumen_claims())
    assert fed.identity.verify(token)
    jwks.mode = mode
    assert fed.identity.verify(token)  # within the cache lifetime: the cached keys are still valid
    now[0] += 901  # cache expired and the provider is unavailable: fail closed
    rejected(fed, token, "identity provider 'lumen-idp'")
    # The shared key is enabled here, yet a provider token never falls back to it.
    assert fed.cfg.security.authentication.jwt.enabled
    rejected(fed, token, "identity provider 'lumen-idp'")
    if mode == "redirect":
        assert all("169.254" not in c for c in jwks.calls)  # the redirect was never followed


async def test_unusable_jwks_documents(demo_dir, jwks):
    priv = dict(LUMEN_KEY.jwk, **json.loads(RSAAlgorithm.to_jwk(LUMEN_KEY.private)))  # includes private parts
    oct_key = {"kty": "oct", "k": base64.urlsafe_b64encode(b"s" * 32).decode(), "kid": "lumen-2026-1"}
    for doc, match in [([priv], "no usable signing key"), ([oct_key], "no usable signing key"),
                       ([LUMEN_KEY.jwk, LUMEN_KEY.jwk], "no usable signing key"),
                       ([dict(LUMEN_KEY.jwk, use="enc")], "no usable signing key")]:  # fmt: skip
        jwks.docs[LUMEN_JWKS] = doc
        rt = await make_rt(demo_dir, fed_dict(demo_dir), jwks, sync=False)
        try:
            rejected(rt, LUMEN_KEY.sign(lumen_claims()), match)
        finally:
            await rt.close()


async def test_jwks_from_a_real_local_http_server(demo_dir):
    body = json.dumps({"keys": [GLOBEX_KEY.jwk]}).encode()
    hits = []

    class H(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            hits.append(self.path)
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    server = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        ident = copy.deepcopy(IDENTITY)
        ident["globex"]["providers"][0]["jwks_url"] = f"http://127.0.0.1:{server.server_address[1]}/keys"
        rt = WebMindRuntime(config_from_dict(fed_dict(demo_dir, identity=ident), base_dir=demo_dir), llm=False)
        try:
            assert rt.identity.verify(GLOBEX_KEY.sign(globex_claims())).tenant_id == "globex"
            assert hits == ["/keys"]
        finally:
            rt.db.dispose()
    finally:
        server.shutdown()


# ------------------------------------------------------------------------------------------------ shared-key compatibility


async def test_shared_key_tokens_follow_each_tenants_migration_setting(demo_dir, jwks):
    legacy = lambda tenant, roles=("employee",): issue_token(  # noqa: E731
        JWT_SECRET, user_id="old", roles=list(roles), tenant=tenant, attributes={"department": "research"}
    )
    ident = copy.deepcopy(IDENTITY)
    ident["default"]["allow_shared_secret"] = True  # default is migrating; globex is providers-only
    rt = await make_rt(demo_dir, fed_dict(demo_dir, identity=ident), jwks, sync=False)
    try:
        p = rt.identity.verify(legacy("default"))
        assert p.tenant_id == "default" and p.identity_provider is None
        assert p.attributes == {"department": "research"}  # the 0.1 path keeps its 0.1 attribute handling
        rejected(rt, legacy("globex", ["editor"]), "accepts tokens from its identity providers only")
        # A token claiming a provider's issuer is never accepted by the shared key, even if HS-signed with it.
        hs = jwt.encode(lumen_claims(), JWT_SECRET, algorithm="HS256", headers={"kid": LUMEN_KEY.kid})
        rejected(rt, hs, "algorithm not allowed")
    finally:
        await rt.close()
    rt = await make_rt(demo_dir, fed_dict(demo_dir, shared=False), jwks, sync=False)
    try:
        rejected(rt, legacy("default"), "not a trusted identity provider")
        assert rt.identity.verify(LUMEN_KEY.sign(lumen_claims())).tenant_id == "default"
    finally:
        await rt.close()


# ------------------------------------------------------------------------------------------------ every path


async def test_api_sdk_cli_and_explain_produce_the_same_principal(fed, demo_dir, monkeypatch, capsys):
    token = GLOBEX_KEY.sign(globex_claims(sub="ann", roles=["gx-auditor"]))
    with TestClient(create_app(runtime=fed)) as client:
        me = client.get("/v1/me", headers={"Authorization": f"Bearer {token}"}).json()
    from webmind.sdk import WebMind

    sdk = WebMind.__new__(WebMind)
    sdk.runtime, sdk.config = fed, fed.cfg
    via_sdk = sdk.verify_token(token)
    via_explain = principal_from_args(fed, token=token)
    assert me["tenant_id"] == via_sdk.tenant_id == via_explain.tenant_id == "globex"
    assert me["roles"] == sorted(via_sdk.roles) == ["auditor"] and me["identity_provider"] == "globex-okta"
    assert via_sdk == via_explain
    # G2/G3 decisions for the verified principal equal those of the equivalent principal built directly.
    built = principal_from_args(
        fed,
        user="ann",
        tenant="globex",
        roles=["auditor"],
        attributes={"department": "research", "groups": ["globex-staff"]},
    )
    assert decisions(fed, via_sdk) == decisions(fed, built)
    assert _visible(fed, via_sdk) == _visible(fed, built) and f"globex_docs:{REPORT}" in _visible(fed, via_sdk)


def test_auth_cli_validate_verify_and_doctor(demo_dir, monkeypatch, capsys):
    import yaml

    jwks_file = demo_dir / "globex-jwks.json"
    jwks_file.write_text(json.dumps({"keys": [GLOBEX_KEY.jwk]}), encoding="utf-8")
    ident = copy.deepcopy(IDENTITY)
    ident["globex"]["providers"][0].pop("jwks_url")
    ident["globex"]["providers"][0]["jwks_file"] = "globex-jwks.json"
    ident["default"]["providers"][0].pop("jwks_url")
    ident["default"]["providers"][0]["jwks_file"] = "missing-jwks.json"
    data = fed_dict(demo_dir, identity=ident)
    path = demo_dir / "webmind-idp.yaml"
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    c = ["-c", str(path)]

    assert cli(["auth", "validate", *c, "--fetch"]) == 1  # default's JWKS file is missing
    out = capsys.readouterr().out
    assert "provider globex-okta: issuer https://globex.okta.example/oauth2/default" in out
    assert "JWKS: 1 key(s) ['globex-a']" in out and "jwks_file 'missing-jwks.json' does not exist" in out
    assert JWT_SECRET not in out
    assert cli(["auth", "validate", *c, "--tenant", "globex", "--fetch", "--json"]) == 1  # findings are global
    info = json.loads(capsys.readouterr().out)
    assert info["tenants"]["globex"]["accepts_shared_key_tokens"] is False

    token = GLOBEX_KEY.sign(globex_claims(sub="ann", roles=["gx-auditor"]))
    tf = demo_dir / "token.txt"
    tf.write_text(token, encoding="utf-8")
    assert cli(["auth", "verify", *c, "--token-file", str(tf), "--json"]) == 0
    out = capsys.readouterr().out
    v = json.loads(out)
    assert v["tenant_id"] == "globex" and v["roles"] == ["auditor"] and token not in out
    tf.write_text(GLOBEX_KEY.sign(globex_claims(org="default")), encoding="utf-8")
    assert cli(["auth", "verify", *c, "--token-file", str(tf)]) == 1
    assert "REJECTED" in capsys.readouterr().out

    assert cli(["doctor", *c]) == 1
    out = capsys.readouterr().out
    assert "identity provider 'globex-okta' (tenant globex): JWKS file usable, 1 signing key(s)" in out
    assert "identity provider 'lumen-idp': JWKS file unreadable (tenant default)" in out and "cannot sign in" in out
    assert JWT_SECRET not in out


async def test_every_retrieval_path_with_provider_tokens(fed):
    q = "research report quarterly findings"
    with TestClient(create_app(runtime=fed)) as client:

        def bodies(token) -> dict[str, str]:
            h = {"Authorization": f"Bearer {token}"}
            return {
                "search": client.post("/v1/search", json={"query": q}, headers=h).text,
                "chat": client.post("/v1/chat", json={"message": f"What does the {q} say?"}, headers=h).text,
                "stream": client.post("/v1/chat/stream", json={"message": f"Summarise the {q}"}, headers=h).text,
                "resources": client.get("/v1/resources", headers=h).text,
                "analytics": client.post("/v1/analytics/query", headers=h, json={
                    "kind": "aggregate", "query": {"dataset": "globex_projects", "metrics": [{"fn": "count"}]}}).text,
            }  # fmt: skip

        lumen = bodies(LUMEN_KEY.sign(lumen_claims(roles=["admin"], department="research")))
        assert all(GLOBEX_URL not in b for b in lumen.values()) and "unknown dataset" in lumen["analytics"]
        globex = bodies(GLOBEX_KEY.sign(globex_claims(roles=["gx-editor"])))
        assert all("localhost:8000" not in b for b in globex.values())
        assert GLOBEX_URL in globex["search"] and "count_records" in globex["analytics"]
        bad = client.get(
            "/v1/resources", headers={"Authorization": f"Bearer {LUMEN_KEY.sign(lumen_claims(), kid='x')}"}
        )
        assert bad.status_code == 401


async def test_host_callback_receives_only_the_verified_normalized_identity(demo_dir, jwks):
    host_cfg = {"url": "https://host.example/authz", "secret": HOST_SECRET, "timeout_ms": 200,
                "sources": ["globex_docs"], "datasets": []}  # fmt: skip
    rt = await make_rt(demo_dir, fed_dict(demo_dir, host=host_cfg), jwks)
    try:
        host = Host(decide=lambda r: True)
        rt.host_authz._transport = httpx.MockTransport(host)
        p = rt.identity.verify(GLOBEX_KEY.sign(globex_claims(sub="gus", roles=["gx-editor", "gx-root"],
                                                             org="globex", secret_claim="s3")))  # fmt: skip
        assert _visible(rt, p)
        subjects = [body["subject"] for _, body in host.requests]
        assert subjects and all(
            s == {"type": "user", "id": "gus", "tenant": "globex", "authenticated": True, "roles": ["editor"]}
            for s in subjects
        )
        raw = json.dumps([b for _, b in host.requests])
        assert "secret_claim" not in raw and "realm_access" not in raw and "gx-root" not in raw
    finally:
        await rt.close()
