# REST API

A running server serves interactive OpenAPI docs at `/docs` (schema at `/openapi.json`).
Authentication: `Authorization: Bearer <user token>` (see INTEGRATION.md §4). Requests
without a token are anonymous if `allow_anonymous` is true. Invalid tokens return `401`.
Admin endpoints use `X-WebMind-Admin-Key` and are disabled unless `server.admin_api_key` is set.

| Endpoint | Notes |
| --- | --- |
| `GET /v1/me` | The caller's verified identity (`authenticated`, `user_id`, `roles`, `tenant_id`, `capabilities`). Used by the UI to show "Signed in as ..." / "Public visitor"; it only describes the caller's own token. |
| `POST /v1/chat` | Body `{message, conversation_id?}` → `ChatResponse`: `answer`, `intent`, `citations[]`, `navigation[]`, `table`, `chart`, `export`, `statistics`, `tools[]` (status `ok`/`denied`/`error`), `grounded`, `llm_used`, `warnings[]`. |
| `POST /v1/chat/stream` | Server-sent events: `plan` (carries `conversation_id`), `token`*, `final` (`response` = ChatResponse), or `error`. A stream that ends without `final` is incomplete: clients must not present it as a finished, cited answer. If the client disconnects mid-answer, a signed-in user's question and the partial text are saved as an interrupted message. With `llm.provider: none` the answer arrives as a single `token`. |
| `GET /v1/conversations`, `GET /v1/conversations/{id}`, `DELETE /v1/conversations/{id}` | The signed-in user's own saved conversations (`?limit`, `?offset`). Messages carry `citations[]`, `navigation[]`, `interrupted` (stopped or dropped mid-answer: partial text, no citations) and `withheld`. **Authorization:** only the owner, in the tenant the conversation belongs to; anything else is `404`, identical to a missing id. Anonymous visitors get `403` (they share one key, so there is no per-visitor history). Stored citations are never trusted: each read re-checks every cited source against the caller's *current* access, and if any is no longer readable the whole answer is withheld (`withheld: true`, text replaced, no citations), because its text was written from that content. Needs `chat`. Requires schema revision `0004` (`webmind migrate`). |
| `POST /v1/search` | `{query, top_k?}` → permission-filtered chunks with scores, deep links, freshness. |
| `POST /v1/analytics/query` | `{kind: "records"\|"aggregate", query: {...}}`; specs are validated against dataset allowlists. |
| `POST /v1/exports` | `{query, format: csv\|json\|xlsx\|pdf, title?}` → reference with `download_url`. |
| `GET /v1/exports/{id}/download` | Only the creating user, until `expires_at`. Others get 404. |
| `GET /v1/resources` | Resources visible to the caller. |
| `GET /v1/sync/status` | Needs `sync:status`. Each source has `last_job` (`status` is `succeeded`, `partial`, `failed`, `cancelled`, `running`, or `abandoned` for a job recovered after its sync died; a sync skipped because another held the lease creates no job) and `running` (`job_id`, `since`, `heartbeat_at`, `lease_expires_at` while a sync holds the source's lease, else `null`). Also per source: `health` (`never_synced`, `ok`, `degraded`, `failing`), `last_success_at`, `resources` (counts by status plus `with_errors`), and in `last_job` its `mode` (`full` or `incremental`) and redacted `error`. Connectors that report progress (`rest`) add `last_job.stats.diagnostics`: requests, retries, failures by category, pages per endpoint and, after a failure, `failed_at`; never credentials. |
| `GET /v1/health`, `/v1/health/ready` | Liveness; readiness checks the database and keyword index. |
| `POST /v1/webhooks/{source_id}` | HMAC-signed (`X-WebMind-Signature: sha256=<hex>`); body `{"uris": [...]}` optional. |
| `POST /v1/admin/sync`, `/v1/admin/reembed`, `GET /v1/admin/audit`, `GET /v1/admin/sync/status` | Admin key required. |
| `GET /v1/admin/connectors`, `POST /v1/admin/connectors/{id}/diagnose` | Admin key. Configured sources with health, and a health check with concrete fixes. |
| `GET /v1/admin/status` | Admin key. One view of health (`?window_hours=`, default 24): `status` (`ok`/`degraded`/`failing`), database and schema state, index counts, models, every source's health and last job, question latency percentiles, access decisions, and `attention` (what to fix, most severe first, each with the command that fixes it). Never returns credentials, document text or questions. Same data as `webmind status`. |
| `GET /v1/admin/metrics` | Admin key (`X-WebMind-Admin-Key` or `Authorization: Bearer <key>` for scrapers). Prometheus text format 0.0.4: `webmind_up`, `webmind_status`, `webmind_resources`, `webmind_chunks`, `webmind_source_health`, `webmind_source_last_success_timestamp_seconds`, `webmind_question_latency_ms{quantile}`, audit and sync counts for the last hour. |
| `GET /v1/admin/access` | Admin key (`?tenant=`). Per tenant: roles with inherited roles and capabilities, identity providers (issuer, audiences, algorithms; never keys), and what a user holding only each role can read, as counted by the live authorization engine. Same data as `webmind access`. |
| `POST /v1/admin/access/explain` | Admin key. Body `{user, roles, attributes, tenant, anonymous}` plus exactly one of `resource` (`source`, `action`) or `dataset` (`column`, `action`). The live decision with its reasons (same as `webmind policy explain`). `422` for invalid input. |
| `GET /v1/admin/config` | Admin key. The running effective configuration (sensitive values masked), its `version`/`policy_model`, the files it came from, semantic findings, and `on_disk_differs` (the files changed since start; a restart applies them). |
| `POST /v1/admin/config/validate`, `POST /v1/admin/config/plan` | Admin key. Body `{content, target?}`: a candidate for the main file or a `webmind.d` fragment. Returns validity, findings, and for `plan` the changed setting **paths** and what they need. **Values are never returned:** `${VAR}` placeholders resolve against the server's environment. Invalid candidates get `422` with error locations and types only. `!include` is not allowed in candidates. There is no HTTP `apply` (no hot reload yet): apply on the host with `webmind config apply`. `409` if the server was not started from configuration files. |
| `GET /v1/widget.js` | The embeddable widget. |

Status codes: `401` bad/missing credentials, `403` missing capability, `404` unknown or
not-visible object (no existence oracle), `422` invalid query spec, `429` rate limited.
A denied *tool* inside a chat turn returns `200` with `tools[].status = "denied"` and a
generic message; the detail goes to the audit log.

Query spec examples:

```json
{"kind": "records", "query": {"dataset": "projects", "date_from": "2026-01-01", "date_to": "2026-06-30",
  "filters": [{"column": "status", "op": "eq", "value": "active"}], "limit": 100}}
{"kind": "aggregate", "query": {"dataset": "monthly_metrics", "metrics": [{"fn": "sum", "column": "revenue"}],
  "group_by": ["department"], "time_bucket": "month"}}
```

## Authorization under policy model 2

The endpoints and response shapes are the same under both policy models. With `policy_model: 2`, every document
(`/v1/search`, `/v1/chat`, `/v1/chat/stream`, `/v1/resources`, citations and previews) and every dataset, field and
row decision (`/v1/analytics/query`, `/v1/exports`) is made by the governance engine v2 at request time: rules from
the current configuration with inherited roles, `security.policies` statements, native document ACLs, and the
optional host authorization callback (see [configuration](configuration.md#policy-model-2-governance-engine-v2) and
[the integration contract](product/INTEGRATION_CONTRACT.md)). Denials keep their status codes: `404` for documents
(their existence is never revealed), `403` for datasets and fields. Host-callback outcomes are audited as `host_authz`
events (`GET /v1/admin/audit`).

### Tenant-scoped governance

With `security.tenants` configured, every token must carry the tenant claim of a configured tenant. A missing,
malformed or unknown tenant answers `401`. Responses only ever contain the caller's tenant's documents and datasets.
Another tenant's dataset answers `422` "unknown dataset", exactly like a dataset that does not exist. No endpoint
accepts a tenant parameter for user requests; only the admin-key endpoint `GET /v1/admin/sync/status?tenant=` does.

### Identity-provider tokens

A tenant's identity-provider token is sent like any token: `Authorization: Bearer <token>`. It is verified with
that provider's keys and bound to that provider's tenant ([identity guide](security/IDENTITY.md)). Every rejection is
a `401`, including an unknown or untrusted issuer, wrong audience, algorithm, signature or key id, an expired token,
a tenant-claim mismatch, malformed mapped claims, or an unavailable provider. `GET /v1/me` also returns
`identity_provider`, `email` and `display_name`; these are informational and never used for authorization.
In the Python SDK, `WebMind.verify_token(token)` returns the same canonical principal as the API.
