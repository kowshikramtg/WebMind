# WebMind: Security Review

Audit date: 2026-12-02 · Commit `ec1e3f3` · Scope: `src/webmind`, `sdk/`, `examples/`, CI, packaging.
Method: code tracing, the existing 51-test security suite (all passing), and targeted probes. No secrets appear in this report.

Severity uses impact × likelihood for a typical self-hosted deployment (public website + authenticated host app).

## 1. Threat model summary

| Asset | Threat actors | Trust boundaries |
| --- | --- | --- |
| Indexed restricted documents; analytics rows and protected columns; exports | Anonymous visitors, authenticated low-privilege users, users of another tenant, authors of indexed content (indirect prompt injection), compromised/hostile sites reached by the crawler | Browser → host app (issues JWT) → WebMind API → policy engine → tool registry → storage / read-only analytics DB / LLM provider |
| Signing secret, admin key, webhook secrets, provider API keys, source request headers | Anyone with repo or config access, crawl targets | Env vars → `SecretStr` config |

The core design decision, that **the model never authorizes anything**, holds. Every retrieval and analytics call
goes through `ToolRegistry` → `PolicyEngine` with the verified `Principal`. Model output can choose *which* permitted
tool to call, but cannot widen what the tool returns. This was confirmed by tracing `orchestrator.py` → `tools.py` → `retrieval.py:accessible_resource_ids` / `analytics.py:_scope`.

## 2. Controls verified as sound

| Control | Evidence |
| --- | --- |
| Invalid/expired/malformed tokens → 401, never downgraded to anonymous | `identity.py:60-118`; `test_identity_policy.py` |
| Token hygiene: required `exp`/`iat`/subject, max lifetime, future-`iat` rejection, typed `roles`/`attributes`, tenant regex | `identity.py:69-115` |
| Tenant isolation in FTS, vector and resource queries (`tenant_id` predicate on every path) | `storage/search.py:79,100,185,304`; `retrieval.py:66` |
| Permission pre-filter **before** retrieval (no post-hoc filtering leak via ranking or counts) | `retrieval.py:62-80`; `test_data_boundaries.py` |
| Analytics: no model-written SQL; identifier allow-listing; bound parameters; read-only connections (`PRAGMA query_only`, PG/MySQL timeouts); row caps | `analytics.py:123-141, 420-500` |
| `ORDER BY` via `text()` is safe today: `order_by` must equal a compiled alias built from allow-listed columns (`analytics.py:480-483`) | traced |
| Column-level and row/date policies; executed SQL excluded from responses (`Field(exclude=True)`) | `test_public_analytics.py` (14) |
| Conversation memory stores questions only, so revoked access cannot leak through history | `orchestrator.py:7-10` |
| Exports owner- and tenant-scoped, expiring; CSV/XLSX formula neutralization | `exports.py:36, 187-200` |
| Admin key constant-time comparison; admin disabled when unset; failed attempts audited | `api/app.py:190-198` |
| Webhooks HMAC-SHA256 over raw body, constant-time compare, 1 MB cap, unknown/unsigned sources 404 | `api/app.py:378-405` |
| CORS allow-list with `allow_credentials=False`; `nosniff`, `no-referrer`, `X-Frame-Options: DENY`, `no-store` | `api/app.py:140-160` |
| Filesystem connector rejects paths/symlinks escaping the root | `connectors/filesystem.py:26-55` |
| Widget: Shadow DOM, no `innerHTML`/`eval`, http(s)-only links, stores nothing in browser storage | `widget.test.mjs`; grep of the bundle |
| Server binds `127.0.0.1` by default; `webmind init` generates random admin key and JWT secret | `config.py:40`; `cli/main.py:133-134` |
| Dependency audit in CI (`pip-audit`), npm runtime deps: zero | CI run on `ec1e3f3` |

## 3. Findings

### S1 — Crawler follows off-site redirects before rejecting them (blind SSRF + credential leak) — **High**

> **Resolved 2026-12-03 (uncommitted working tree).**
> - Redirects are followed manually, and every hop is validated before it is sent: same host, no https-to-http downgrade, at most 5 hops.
> - Robots and sitemap URLs pass the same check.
> - Source headers are attached only to validated requests.
> - At connect time, a guarded network backend refuses non-public addresses unless `allow_private_network` permits them. It connects to the validated IP itself (pinned), so DNS rebinding cannot slip in between check and connect.
> - Leaving `allow_private_network` unset keeps 0.1 crawls of `localhost` and private IP literals working.
>
> Tests: `tests/security/test_crawler_ssrf.py` (29; the 27 that exercise the fix all fail on the old code). The probe above now sends one request and returns `blocked: 169.254.169.254 is not the configured host`.

**Original status: reproduced.** `WebsiteConnector` created its client with `follow_redirects=True` and
`headers={"User-Agent": …, **cfg.headers}` (`connectors/website.py:53-57`). The off-site check runs only *after* the
redirect chain completes (`website.py:138-140`).

Probe (in-process, `httpx.MockTransport`, no network): a page on the indexed host redirects to
`http://169.254.169.254/latest/meta-data/`. Observed:

```
request -> http://site.example/page                      {'x-api-key': '<configured source header>'}
request -> http://169.254.169.254/latest/meta-data/      {'x-api-key': '<configured source header>'}
connector result: error redirected off-site
```

**Impact.**
- Anyone who can publish a redirect on a crawled site (an open-redirect endpoint, a user-generated page, or a compromised CMS) makes the WebMind host send requests to internal addresses, including cloud metadata and admin consoles. The content is discarded, so the SSRF is blind, but internal side effects still happen.
- Source `headers` (documented for authenticated crawling, e.g. API keys) are forwarded to the redirect target. httpx strips `Authorization` on cross-origin redirects but **not custom headers**.

**Remediation (P0).**
1. Set `follow_redirects=False` and follow redirects manually (maximum 5 hops), validating each hop with `_in_scope` *before* requesting it.
2. Resolve the host and refuse loopback, link-local, private and reserved addresses unless the source sets an explicit `allow_private_network: true` (needed for intranet crawling).
3. Send `cfg.headers` only to the configured origin.
4. Apply the same address policy to `robots.txt` and sitemap fetches, and to `confirm_missing`.

**Acceptance:** a regression test using the probe above asserts that no request reaches the redirect target, and a second test asserts that private-IP targets are refused by default.

### S2 — Rate limiting is per-process and IP-naive — **Medium**

`RateLimiter` (`api/app.py:83-104`) is an in-memory dictionary.
- Behind a reverse proxy without `--proxy-headers`, every anonymous visitor shares the proxy's IP, so one busy user (or a scraper) exhausts the public quota for everyone: an availability failure on a public site.
- With multiple replicas, the effective limit multiplies by the replica count.
- The limiter runs *after* `identity.verify`, so requests with invalid tokens (signature checks, 401s) are never throttled.
- `/v1/webhooks/*` and `/v1/widget.js` are not limited.
- Cost is not weighted: a chat turn that invokes an LLM counts the same as `/v1/me`.

**Remediation:**
- **P1:** make the limiter keyed on trusted-proxy-aware client IP with documented `FORWARDED_ALLOW_IPS`; throttle failed authentications by IP; weight chat/stream requests separately from cheap reads.
- **P2:** add an optional shared backend (Redis or the database) behind a `RateLimitStore` interface. The in-memory store stays the default.

### S3 — Audit and conversation data have no enforced retention; no erasure path — **Medium (privacy/compliance)**

- `retention.audit_days` (default 365) is declared but never applied: `AuditLog.purge()` has no caller.
- `Conversation`/`ConversationMessage` (verbatim user questions, often personal data) and `QueryMetric` rows are kept forever.
- There is no API or CLI to delete one user's data (a GDPR/FERPA "right to erasure" request).
- Configuration that implies a protection it does not provide is itself a finding: operators will believe audit data is pruned.

**Remediation (P1):**
- Add a maintenance task, run by `webmind maintenance` and by the scheduler, that applies `audit_days` plus new `conversation_days` and `metrics_days` settings.
- Add `webmind users forget <tenant> <user_id>` and an admin endpoint that delete conversations, exports and metrics for that `user_key`, and record the erasure in the audit log.
- Document what personal data is stored and where.

### S4 — Single shared HS256 secret; no JWKS, key rotation or per-tenant issuers — **Medium**

The tenant is taken from a claim in a token signed with one deployment-wide key (`identity.py:113`). That is
correct for one host application. It is **unsafe for the multi-tenant goal** whenever different organizations'
host apps would need the key: any holder can mint tokens for any tenant. Other gaps:
- `audience` defaults to `None`, so tokens are not bound to WebMind when the secret is shared with other services.
- Rotation requires a hard cut-over, because only one key is accepted.
- RS*/ES* support exists, but no test exercises it.

**Remediation:**
- **P1:** accept a key set (`kid`-selected) and a JWKS URL with caching, which enables OIDC providers (Entra ID, Okta, Keycloak, university SSO).
- **P1:** optionally bind `tenant → allowed issuers/keys` so a tenant claim must match the key that signed it.
- **P1:** require `audience` when `environment: production`.
- **P1:** add RS256/ES256 tests.

### S5 — Concurrent syncs of the same source are unguarded — **Medium (integrity)**

> **Resolved 2026-12-03 (P0-2).**
> - Every sync holds a database lease per source: atomic conditional acquisition, a heartbeat thread, and a generation fencing token.
> - Only the lease owner completes its job, and a sync that loses its lease stops.
> - Expired leases free crashed syncs, and their jobs are marked `abandoned`.
> - A leader lease elects one scheduler.
>
> Before the fix: two processes syncing one source both ran and split the work (two `succeeded` jobs). After: one runs, one reports `skipped`. Tests: `tests/integration/test_sync_leases.py` (18 on SQLite, with threads and OS processes; 9 PostgreSQL variants run in CI only).

Admin sync, webhook sync and the scheduler can all start `rt.sync()` for the same source simultaneously
(`api/app.py:334-345, 405`; `runtime.py:116`). Neither `SyncEngine.sync_source` nor the runtime holds a lock or a
"running" check. With N API replicas and `scheduler: true`, every replica runs every scheduled sync.

Likely failures:
- Duplicate chunk inserts or a version race on one resource.
- One run's `_mark_deleted` interleaving with another's upsert, which can leave a resource active with no chunks.
- Doubled crawl load on the target site.

This is not a confidentiality issue, because every write is tenant-scoped, but it threatens index integrity.

**Remediation (P0 for multi-replica, P1 otherwise):**
- Add a per-source lease row (`sync_locks` with an expiry, using `SELECT … FOR UPDATE SKIP LOCKED` on PostgreSQL and a single-writer guard on SQLite).
- Skip or queue a request when a lease is held.
- Make `scheduler` safe under replicas through leader election by the same lease.

### S6 — Anonymous visitors share one `user_key` — **Low**

Every anonymous principal has `user_key == "anonymous"` (`core/types.py:33`).
- **Conversations:** ownership checks compare `user_key` (`orchestrator.py:106`), so any anonymous visitor who learns another visitor's `conversation_id` can continue that conversation, and the server will use the prior questions and last structured query as context.
- **Exports:** if an operator grants `export` to the public role, the same applies to export downloads.

IDs are `uuid4` hex, so this is not guessable, but IDs travel in client logs, referrers or screenshots. Public visitors don't get `export` in shipped configs.

**Remediation (P2):** issue a random per-session anonymous key (`anon:<uuid>`) bound to the conversation at creation, or require the client to present a conversation secret.

### S7 — Indirect prompt injection can shape answer content — **Low–Medium (residual)**

Indexed pages are untrusted. The system prompt says so (`rag.py:24`), and permissions cannot be escalated (see §1).
Residual risks:
- A malicious page can induce misleading answers or include persuasive off-site links, which the widget will render as clickable http(s) links.
- It can make the LLM planner choose unhelpful tools.
- No test exercises adversarial documents.

**Remediation (P2):**
- Add an injection test corpus to the evaluation set.
- Add an option to restrict answer links to cited source URLs or an allow-listed domain set.
- Show the link domain in the UI.

### S8 — Egress from operator-configured URLs is unrestricted — **Low**

Provider `base_url`s, source URLs and `examples/` configs are operator-controlled, so this is not attacker-reachable
by default. It becomes relevant if a future admin UI or API lets less-trusted users add sources: S1's address
policy should then apply to every outbound fetch.

### S9 — Committed demo secrets — **Low / Informational**

`examples/run_demo.py` and `examples/basic-website/DEMO.md` contain clearly labeled localhost demo values for the
JWT secret and admin key. They protect only fictional data. Risk: someone deploys the demo host app publicly with
these defaults.

**Remediation (P2):** have `run_demo.py` and the host app refuse to bind a non-loopback interface while the demo secret is in use, and have `doctor` warn when either value is configured.

### S10 — Supply chain and release integrity — **Low (pre-launch Medium)**

- There is no Python lockfile, so CI resolves the latest dependencies on each run and builds are not reproducible.
- There is no Dependabot/Renovate configuration.
- There is no SBOM, release signing or PyPI Trusted Publishing yet.
- `pip-audit` runs in CI (good).

**Remediation (P1 before launch):**
- Publish through Trusted Publishing (OIDC) from a tagged-release workflow, with build provenance attestations.
- Enable Dependabot for pip, npm and GitHub Actions.
- Keep a constraints/lock file for CI.

### S11 — Admin plane is global, not tenant-scoped — **Low**

A single static `X-WebMind-Admin-Key` controls sync, re-embed and audit reads for **all** tenants
(`api/app.py:334-376`). The audit endpoint returns every tenant's events. That is acceptable for single-operator
deployments, but insufficient for hosted multi-tenant use.

**Remediation (P2):**
- Add tenant-scoped admin roles through the same JWT path (`admin:<tenant>` capability).
- Support multiple named admin keys with rotation.

### S12 — Policy tightening does not reach unchanged, already-indexed content — **High**

*Added 2026-12-03 during the product/governance design pass ([docs/product](../product/IMPLEMENTATION_ROADMAP.md)).*

> **Resolved 2026-12-03 (uncommitted working tree), short-term fix.**
> - Each source's access-policy fingerprint is stored.
> - At start-up and before every sync, a changed fingerprint re-derives every stored rule from the current config, without fetching.
> - The not-modified path also refreshes the rule.
>
> Tests: `tests/security/test_access_policy_refresh.py` (7). The structural fix (query-time evaluation, product roadmap G2) remains planned.

**Original status: reproduced** (isolated temporary directory, in-process):
1. A public Markdown file was indexed.
2. A `path_rule` restricting it to role `hr` was added, and the source was re-synced.
3. Anonymous retrieval **still returned the file**.
4. The file disappeared only after its content changed.

**Cause:**
- Resource ACLs are snapshotted at ingest (`access_for`, `ingestion/sync.py:320`).
- When a connector reports `not_modified` (the filesystem `change_hint`, or HTTP 304), `_touch` (`sync.py:262`) refreshes timestamps but never `access`.
- The comment "policy changes apply without re-indexing" (`sync.py:329`) is true only for content that is re-fetched and found identical.

**Impact:**
- Revoking access through configuration silently fails for unchanged content. This is the most common case: an administrator restricts an existing folder.
- Until each file changes, or `--rebuild` runs, restricted documents remain retrievable by principals the new policy excludes.

**Remediation:**
- **P0-3, short term:** refresh `access` on the `not_modified` path, and recompute ACLs for all resources of a source whenever its policy hash changes (startup or reload), without refetching.
- **G2, structural:** evaluate policies at query time over stored resource descriptors (see GOVERNANCE_MODEL §9).

**Acceptance:** the reproduction becomes a `security` test, and passes both after a re-sync and after a restart with no sync.

Related, lower severity: role inheritance applies to capabilities but not to access rules (`policy.py:can_access`
compares raw token roles). It fails closed, so it is not a leak, but it makes hierarchies error-prone. Tracked as G2.

### S13 — Removing a source from configuration did not revoke access to its indexed content — **High**

*Found 2026-12-03 while verifying P0-3; resolved the same day (uncommitted working tree).*

**Reproduced:** a source was indexed, then deleted from `sources:`, and the server restarted. Anonymous users still retrieved
its documents through search, chat, streaming chat, navigation answers and `/v1/resources`. Retrieval filtered by tenant and
status only (`Retriever.accessible_resource_ids`), never by whether the resource's source is still configured. The same
gap let content of a source moved to another tenant stay visible in the old tenant.

**Resolution:**
- **Hide, don't delete.** `accessible_resource_ids`, the pre-filter behind every retrieval path, now admits only resources whose `(tenant, source)` pair is currently configured. `runtime.resource_chunks` applies the same check.
- **Reversible.** Content stays on disk, so an accidental or temporary removal is undone by re-adding the source, with no re-sync and no data loss.
- **Operator signal.** Start-up logs a warning naming each unconfigured source and its hidden resource count.

**Tests:** `tests/security/test_source_removal.py` (5): every retrieval path for anonymous and admin principals; reversibility; a sync after removal; a tenant move; the warning.

**Remaining:** a purge command for permanently removing hidden content is not implemented (P1-6 retention/erasure scope).

### S14 — Dataset queries name another tenant's dataset in their denial — **Low**

*Found 2026-12-03 while implementing `webmind policy explain` (G0); not changed, because G0 must not alter live authorization behaviour.*

**Behaviour:**
- `POST /v1/analytics/query` for a dataset that belongs to another tenant returns 403 "access to dataset 'X' denied (tenant mismatch)".
- For a dataset that does not exist, it returns 422 "unknown dataset 'X'".
- No data or rule is disclosed, but the two answers differ, so a caller can confirm that another tenant has a dataset with a guessed id.

`webmind policy explain` already reports both cases identically.

**Remediation (P2, with G3 per-tenant governance):** resolve datasets within the caller's tenant only (`DatasetRegistry.get(principal, id)`), and answer the same "unknown dataset" in both cases.

### Policy model 2 (G2, 2026-12-04): security properties and decisions

- **Fail-closed:**
  - Default deny; deny overrides allow.
  - A missing attribute never satisfies a subject, condition or allow row scope. It removes every row in a deny scope.
  - Every host-callback failure (timeout, transport error, non-200, invalid JSON, wrong `request_id`, missing/extra/non-boolean answers) denies the checked resources.
- **The host can only narrow:** it is never asked about resources WebMind denied, and a `true` cannot override a WebMind denial (tested with a host that answers yes to everything).
- **Query time:** model 2 does not read the stored ACL snapshot (tested by overwriting it). This removes the class of stale-snapshot defects behind S12.
- **No silent widening:**
  - Model 1 rejects v2-only keys instead of ignoring them.
  - `unless_roles` exemptions stay exact-role. During G2 an inherited exemption was found to lift the demo reviewer's date window, so it was rejected and covered by a regression test.
  - Inheritance widening of *rules* is intentional and is reported by `webmind policy diff --policy-model 2`.
- **Labels (new, Low):** `webmind:label:*` metadata is set by whoever can publish to a source. `allow` statements that depend on labels are only as trustworthy as those authors; `policy validate` warns. Native ACLs can only narrow, so they carry no such risk.
- **No caching:** neither the host callback nor policy decisions are cached between requests, so revocations apply to the next request (configuration changes after a restart).

### Tenant-scoped governance (G3, 2026-12-04): security properties and decisions

- **No cross-tenant governance:**
  - Roles resolve only in the principal's tenant namespace.
  - Statements come only from the principal's tenant, plus deny-only `all_tenants` baselines.
  - Cross-tenant inheritance and cross-tenant references (statements, rules, exemptions) are configuration errors.
  - Tests show that a globex `manager` token gets no capabilities, even though `manager` exists in the default tenant.
- **No ambiguous scope:** in tenant mode an unscoped `security.policies` statement is rejected, never treated as global, and a cross-tenant `allow` is impossible.
- **Tenant context fails closed:**
  - In tenant mode the tenant comes only from the verified token.
  - It is mandatory and must be configured; there is no default fallback.
  - Request parameters are ignored.
  - A principal of an unknown tenant built in-process is denied every document and dataset, and has no rows in scope.
- **S14 closed in tenant mode:** another tenant's dataset answers 422 "unknown dataset", identical to a missing one. Without `security.tenants`, the G2/model 1 behaviour is unchanged (403 "tenant mismatch"), for compatibility.
- **Residual risk:**
  - Tenants without their own `roles` share `security.roles`, by design; `policy validate` warns when several tenants share it.
  - The admin API is still one static key that sees every tenant. A tenant-scoped admin identity is not implemented.

### Tenant identity providers (G1, 2026-12-05): security properties and decisions

- **Keys per tenant:**
  - A token is verified only with the keys of the provider its `(iss, aud)` selects, and its tenant is that provider's tenant.
  - Tests cover cross-tenant replay, a foreign key reusing another tenant's `kid`, and audience swaps. A tenant claim can only confirm the binding.
- **Algorithms:**
  - Explicit asymmetric allowlists per provider.
  - `none`, HS* and the RS→HS confusion attack are rejected (tested with a token HMAC-signed with the public key).
  - The key's `alg` must match the token's.
- **Fail closed:**
  - JWKS outage, error status, redirect (never followed), oversize documents, unusable keys and unknown `kid`s all reject.
  - Expired caches are not used.
  - Provider tokens never fall back to the shared key.
- **Network constraints:**
  - https only (http on loopback outside production).
  - The JWKS host must be the issuer's or listed explicitly; private, link-local and reserved IP literals are rejected.
  - There is no discovery, and token-supplied key URLs (`jku`/`x5u`) are ignored.
  - Residual: DNS resolution is not pinned, so restrict egress where internal hostnames are a concern.
- **Claim trust:**
  - Only mapped claims reach the principal; the 0.1 free-form `attributes` object is ignored for providers.
  - Malformed values, nested attribute values and duplicate claim names reject the token. Silently dropping them could defeat deny statements.
  - `role_map` limits a provider to listed roles, and `validate` warns when roles are passed through unmapped.
- **Authorization unchanged:** providers produce the same principal type that G2/G3 evaluate. Decisions for a verified principal equal those of the equivalent principal (tested). The host callback receives only the normalized subject.
- **Shared-key path:** unchanged for tenants without providers. Tenants with providers reject it unless `allow_shared_secret` is set (migration), and `jwt.enabled: false` removes it.

## 4. Areas checked with no finding

- **SQL injection** through analytics filters, columns, group-by and order-by: no injection path found (all identifiers allow-listed, values bound).
- **Path traversal** in the filesystem connector and export downloads: not exploitable (export IDs are looked up in the database, not the filesystem).
- **XSS** in widget/React rendering of answers, citations and table cells: inert by construction (tested).
- **CORS:** no wildcard with credentials.
- **Webhooks:** forged webhooks are rejected and audited.
- **Cross-tenant** retrieval and analytics: covered by `test_data_boundaries.py`, and passes on PostgreSQL in CI.

## 5. Severity summary

| ID | Title | Severity | Roadmap |
| --- | --- | --- | --- |
| S1 | Crawler redirect SSRF + header leak | High | P0-1 · **resolved 2026-12-03** |
| S12 | Policy tightening ignored for unchanged indexed content (added 2026-12-03) | High | P0-3 · **resolved 2026-12-03** |
| S13 | Source removal did not revoke indexed content (added 2026-12-03) | High | P0-4 · **resolved 2026-12-03** |
| S14 | Cross-tenant dataset existence revealed by denial wording (added 2026-12-03) | Low | **Fixed under tenant governance (G3, 2026-12-04)**; unchanged without `security.tenants` |
| S5 | Unguarded concurrent syncs (index integrity) | Medium | P0-2 · **resolved 2026-12-03** (P0-2) |
| S2 | Rate limiter per-process / proxy-naive | Medium | P1 |
| S3 | No enforced retention / erasure | Medium | P1 |
| S4 | Single signing key, no JWKS/rotation/issuer binding | Medium | P1 |
| S10 | Release supply chain | Low (Medium at launch) | P1 |
| S7 | Indirect prompt injection residual | Low–Medium | P2 |
| S6 | Shared anonymous `user_key` | Low | P2 |
| S11 | Global admin plane | Low | P2 |
| S9 | Demo secrets deployable | Low | P2 |
| S8 | Unrestricted operator egress | Low | P3 |
