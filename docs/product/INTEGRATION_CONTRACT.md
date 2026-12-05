# WebMind: Integration Contract

Status: design · 2026-12-02 · Code baseline `ec1e3f3`

This document defines what WebMind promises to integrators: what stays stable, what each extension point
receives and must guarantee, and how versions evolve. Items marked **(exists)** are implemented today. **(new)**
items are designed here and scheduled in [IMPLEMENTATION_ROADMAP](IMPLEMENTATION_ROADMAP.md).

## 1. Stability tiers and versioning

| Tier | Covers | Promise |
| --- | --- | --- |
| **Stable** | REST `/v1/*` (non-admin), widget `data-*` attributes, `@webmind/react` exports, `webmind_client` API, `webmind.WebMind` methods, config keys documented in `docs/configuration.md`, token claim contract | SemVer. Pre-1.0: breaking changes only in a minor release, with a CHANGELOG entry, a deprecation warning for at least one minor, and a migration (`webmind config upgrade` / `webmind migrate`) |
| **Provisional** | `/v1/admin/*`, plugin ABCs (until 1.0), policy model 2 | May change in minors with a CHANGELOG entry; plugins declare the `webmind-plugin-api` version they target |
| **Internal** | Everything not listed (`webmind.intelligence.*`, storage models, the generated widget internals) | No promise |

- **Config schema:** top-level `version:` (absent = 1). Every 0.x/1.x release reads every earlier config version, and rejects versions newer than it supports (implemented in C0).
- **Policy model:** top-level `policy_model:` (absent = 1). Only model 1 exists today; an unsupported value is an error, never a silent fallback (implemented in C0).
- **API:** a committed `openapi.json` snapshot is CI-checked.
- **Python:** the public API is declared in `__all__`, and `py.typed` is shipped.

## 2. Host-application contract (identity)

The host never sends WebMind its users or its database. Per request, it presents **one verified identity**.

> **Implemented (G1, 2026-12-05): tenant identity providers.**
> - **Providers:** each tenant may declare its own providers (`security.tenants.<id>.identity.providers`: issuer, audiences, algorithm allowlist, JWKS URL or file, and a claim mapping with JSON-pointer claim paths and `role_map`).
> - **Verification:** a provider token goes to `Authorization: Bearer` exactly like a shared-key token. WebMind verifies it with that provider's keys only, binds it to that provider's tenant, and keeps only mapped claims.
> - **SDK:** use `WebMind.verify_token(token)`.
>
> See [the identity guide](../security/IDENTITY.md). OIDC discovery, `issuer→tenant` lists spanning several tenants, and hierarchical attribute normalisation are not implemented.

| Mode | Host responsibility | WebMind responsibility |
| --- | --- | --- |
| Anonymous | Nothing | Principal with `anonymous_roles` (exists) |
| App-signed JWT (exists) | Mint a short-lived token (≤ 1 h) for the signed-in user from a server-side endpoint (`data-token-url`) | Verify signature, `exp`, `iat`, subject, issuer/audience when configured; invalid → 401, never anonymous |
| OIDC pass-through (new) | Hand the user's existing IdP access/ID token to the widget (same `data-token-url` contract) | Verify against JWKS (cached, `kid` rotation); enforce issuer→tenant binding and audience |

**Claims (defaults are configurable through claim mapping):**

| Claim | Meaning | Example |
| --- | --- | --- |
| `sub` | Stable user id | `"u-1042"` |
| `tenant` | Tenant id; must be allowed for the issuer. **Tenant governance (G3, implemented):** mandatory and must name a configured tenant, or the token is rejected (401) | `"acme"` |
| `roles` / `groups` | Mapped to customer roles via `claims.roles.map` | `["eng-sde2"]` → `sde_2` |
| `attributes` (or top-level claims) | Department, team, projects, campus, … | `{"department": "engineering/payments", "projects": ["p1","p7"]}` |
| `exp`, `iat` | Required | |

**Provisioning tenant identity (G3, as implemented):**
- **Where the tenant comes from:** the host application decides each user's tenant from its own session or membership data. It writes the tenant into the signed token's `tenant` claim (`issue_token(..., tenant="acme")` in the Python SDK); WebMind never reads a tenant from request bodies, query strings or documents.
- **Configuring a tenant's governance:** declare its sources and datasets with `tenant: <id>`, and add `security.tenants.<id>` with its own `roles` (optional) and `policies`. Roles in a token resolve only in that tenant.
- **Embedded SDK:** `WebMind.principal(..., tenant_id=...)` is required in tenant mode, with the same rules as the claim.
- **Host callback:** the request's `subject.tenant` is the verified tenant. The host is only asked about that tenant's resources.

**Token endpoint response (exists):** `GET <data-token-url>` (with the host's own cookies) returns `{"token": "<jwt>"}`.
It is sent with `Cache-Control: no-store`.

## 3. Host authorization callback contract (implemented in G2, policy model 2)

> **As implemented (2026-12-04):**
> - **Configuration:** `security.host_authorization` with `url`, `secret` (≥ 32 chars; HMAC-SHA256 over the raw body in `X-WebMind-Signature`), `timeout_ms` (default 500), `batch_size` (default 100), and the `sources` / `datasets` it applies to.
> - **Request:** carries `request_id`, `issued_at`, `subject` (`type`, `id`, `tenant`, `authenticated`, `roles`), `action` and `evaluations` (`resource.type` `document`/`dataset`, `id` = document URI or dataset id, `source`).
> - **Response:** `{request_id, evaluations: [{decision: true|false}]}`, positional and complete, with JSON booleans only. Anything else, a non-200 status or a timeout denies every item of the request.
> - **Narrowing only:** the host is never asked about resources WebMind policy denied.
> - **No caching:** a host revocation applies to the next request.
> - **Audit:** each call is audited (`host_authz`: counts and outcome).
>
> The design text below remains the reference for intent; a per-statement `when.external` is not implemented (the callback applies per source/dataset).

Used only for sources or datasets whose policy statements say `when: {external: <id>}` ([GOVERNANCE_MODEL §8](GOVERNANCE_MODEL.md#83-chosen-architecture-policy-engine-as-the-single-decision-point-host-facts-as-inputs-hybrid-d--c1--c2--c3)).
The shape follows the batch "evaluations" style of the OpenID AuthZEN authorization API, so an existing PDP can answer.

```http
POST https://app.example.com/internal/webmind/authorize
Content-Type: application/json
X-WebMind-Signature: sha256=<HMAC of body>      (or Authorization: Bearer <private_key_jwt>)
X-WebMind-Request-Id: 6f1c…

{
  "subject":   { "type": "user", "id": "u-1042", "tenant": "acme" },
  "action":    { "name": "read" },
  "evaluations": [
    { "resource": { "type": "document", "id": "kb/4711", "source": "customer-portal" } },
    { "resource": { "type": "document", "id": "kb/4712", "source": "customer-portal" } }
  ],
  "context": { "request_id": "6f1c…", "issued_at": 1764660000 }
}
```
Response:
```json
{ "request_id": "6f1c…", "evaluations": [ { "decision": true }, { "decision": false } ] }
```

**Rules:**
- **Positional and complete:** the response must answer every evaluation, in order. A missing answer, an extra answer, the wrong `request_id`, a non-2xx status, a timeout (default 300 ms) or invalid JSON means **deny all**.
- **Narrowing only:** `true` cannot grant what WebMind policy did not already allow.
- **Content:** WebMind sends resource ids only, never content.
- **Caching:** per `(policy_version, tenant, user, resource)`, for at most `cache_seconds` (default 30, maximum 300). The cache is per process.
- **Tooling:** a contract test kit (`webmind authz-callback test <url>`) runs conformance checks against a host implementation, including signature verification and deny-on-error behavior.

## 4. REST API (`/v1`)

**Existing stable endpoints:**

| Endpoint | Purpose |
| --- | --- |
| `POST /v1/chat` | Single chat turn |
| `POST /v1/chat/stream` | SSE chat turn |
| `POST /v1/search` | Direct retrieval |
| `POST /v1/analytics/query` | Analytics query |
| `POST /v1/exports` | Create an export |
| `GET /v1/exports/{id}/download` | Download an export |
| `GET /v1/resources` | List resources the caller can access |
| `GET /v1/sync/status` | Sync status |
| `GET /v1/me` | The caller's verified identity |
| `GET /v1/health` and `GET /v1/health/ready` | Liveness and readiness |
| `POST /v1/webhooks/{source}` | Signed sync webhook |
| `GET /v1/widget.js` | The embeddable widget |

**Changes and additions:**

| Change | Tier |
| --- | --- |
| Error body `{ "error": { "code": "forbidden.field", "message": "…", "request_id": "…" } }`; `detail` kept for one minor | Stable (new) |
| `X-Request-ID` echoed on every response | Stable (new) |
| `GET /v1/me` adds `policy_version`, `tenant_display_name` | Stable (additive) |
| `POST /v1/admin/config/validate`, `/plan`, `GET /v1/admin/config` (secrets redacted; no values in plan responses) | Provisional (**done in C1**); `/apply` deferred to C1b with hot reload |
| `POST /v1/admin/connections/{id}/test`, `GET /v1/admin/connections` | Provisional (new) |
| `POST /v1/admin/policy/lint`, `/explain`, `/simulate`, `/who`, `/diff` | Provisional (new) |
| `POST /v1/admin/users/{user_key}/forget`, `POST /v1/admin/maintenance` | Provisional (new) |
| `GET /metrics` (protected; Prometheus text) | Provisional (new) |

**Admin authentication:** the static admin key (exists), *or* a JWT carrying capability `admin` or `admin:<tenant>` (new). Tenant-scoped admins see only their tenant.

## 5. SDKs

| Package | Public surface | Status |
| --- | --- | --- |
| `webmind` (PyPI) | CLI `webmind`; `webmind.WebMind` (`initialize`, `ask`, `ask_stream`, `search`, `sync`, `close`); `webmind.api.app.create_app` (to be re-exported as `webmind.create_app`); `webmind.load_config` / `config_from_dict` (to be re-exported) | exists; re-exports new |
| `webmind-client` (PyPI) | `WebMindClient`, `AsyncWebMindClient` (`chat`, `stream`, `search`, …), `WebMindAPIError` (gains `.code`), `sign_user_token` | exists |
| React SDK (npm; final name pending, see audit LAUNCH_READINESS B4) | `WebMindProvider`, `useWebMind`, `WebMindChat`, `WebMindFloating`, `WebMindClient`, UI parts, `styles.css` | exists |
| Script widget | `data-endpoint`, `data-token-url`, `data-login-url`, `data-title`, `data-subtitle`, `data-position`, `data-theme`, `data-accent`, `data-suggestions`, `data-client-exports`, `data-streaming`, `data-open` | exists |

**Snippets** are generated by `webmind integrate` from the live config, and CI-tested the same way the README is today (`tests/unit/test_readme.py` pattern).

## 6. Plugin contract (new; Provisional until 1.0)

Plugins are ordinary Python distributions that declare entry points:

```toml
[project.entry-points."webmind.connectors"]
sharepoint = "webmind_sharepoint:SharePointConnector"
```

| Group | Base class | Receives | Must return / guarantee |
| --- | --- | --- | --- |
| `webmind.connectors` | `SourceConnector` (exists) | Its validated config model, a `SecretResolver`, an HTTP client factory that applies WebMind's egress policy | `discover()` → `ResourceRef`s; `fetch()` → `FetchResult` with content, `public_url`, optional `labels` and `native_acl` (principals: `user:<id>`, `group:<name>`, `role:<name>`). **Never** an access decision |
| `webmind.llm` | `LLMProvider` (exists) | Messages already built from authorized content | Text / stream; must not log prompt content unless debug is explicitly enabled |
| `webmind.embeddings` | `EmbeddingProvider` (exists) | Text | Vectors of the declared dimension; stable `model_id` |
| `webmind.rerankers` | `Reranker` (exists) | Query + already-authorized candidates | Scores for exactly those candidates |
| `webmind.vectorstores` | `VectorStore` (formalize existing) | Vectors plus `tenant_id`, `resource_ids` (the **allowed** set) | Results only from the allowed set. Core re-checks and drops any foreign id, and records a `plugin_violation` audit event |
| `webmind.parsers` | `Parser` (new) | Bytes + content type | `ParsedDocument` |
| `webmind.secrets` | `SecretProvider` (new) | Reference name | Secret value; never cached to disk |
| `webmind.authz` | `ExternalAuthorizer` (new) | Subject + resource ids | Decisions (narrowing only); the default implementation is the HTTP callback in §3 |

Each plugin declares:
- `name`;
- `plugin_api` (for example `"1"`);
- `config_model` (a Pydantic model with `extra=forbid`);
- optional `async test(config) -> TestReport`, which the Connection Hub uses.

**Trust model (stated plainly):**
- Plugins run in-process with WebMind's privileges, so installing one is equivalent to trusting its code. WebMind does not sandbox plugins.
- WebMind does **structurally** limit what a correct plugin can affect:
  - Connectors never see principals.
  - Query-time plugins only see authorized data.
  - Every result passes core re-checks.
- `webmind plugins list` shows each plugin's distribution, version and entry point. `security.plugins.allow` (an allow-list) can restrict which installed plugins load.

**Contract test kit:** `webmind.testing.plugins` provides parametrized pytest suites per group, including the
security cases. Plugin authors run it in their CI.

## 7. Configuration contract

- **Files:** `webmind.yaml` + `webmind.d/*.yaml` (lexical order) + `policies/**/*.yaml` via `!include` (new). Duplicate keys across files are an error.
- **Environment:** `${VAR}` and `${VAR:-default}` (exists); `WEBMIND_CONFIG` selects the file; `WEBMIND__SECTION__KEY` overrides individual scalar keys for container deployments (new; documented allow-list of keys).
- **Secrets:** `${ENV}` or `secret://<provider>/<name>` (new); literals that look like credentials are rejected in production.
- **Validation:** one entry point, `ConfigService.validate()`, used by the CLI, the Admin API, the setup UI and `serve`. Unknown keys are always errors (exists: `extra=forbid`). Plugin config is validated by the plugin's model.
- **Compatibility:** `webmind config upgrade [--policy-model 2]` rewrites to the newest schema and prints the policy diff of any decision change. Old files keep working without an upgrade.

## 8. What integrators never need to do

- Clone or modify the WebMind repository.
- Migrate users, groups or passwords into WebMind.
- Copy their databases into WebMind. Analytics query the source read-only; indexing stores derived text and vectors only.
- Expose secrets to browsers.
- Run Docker, Redis, a message queue or a cloud service. All of them are optional.
