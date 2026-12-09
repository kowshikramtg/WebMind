# WebMind: Roadmap

Audit date: 2026-12-02 · Commit `ec1e3f3` · Inputs: [CURRENT_STATE](CURRENT_STATE.md), [GAP_ANALYSIS](GAP_ANALYSIS.md),
[SECURITY_REVIEW](SECURITY_REVIEW.md), [TARGET_ARCHITECTURE](TARGET_ARCHITECTURE.md)

**Priority key:**
- **P0:** critical correctness, security or data-isolation defects.
- **P1:** essential product completeness and reliability.
- **P2:** observability, scale, integrations and developer experience.
- **P3:** advanced capabilities, post-launch.

**LB** marks a mandatory **launch blocker** for the first public `pip install webmind` release (0.2.0). Every other task is optional for launch.

Effort sizes: S ≤ 2 days · M ≤ 1 week · L ≤ 3 weeks (one engineer).

## P0 — correctness and security

### P0-1 Crawler redirect SSRF and header leak · LB · S — **done 2026-12-03** (uncommitted; SECURITY S1)
- **Current:** off-site redirects are followed before rejection, and configured source headers are forwarded (SECURITY S1, reproduced).
- **Rationale:** a crawled site can make WebMind call internal addresses and receive the source's credentials.
- **Scope:**
  - Follow redirects manually, with per-hop `_in_scope` validation.
  - Apply an address policy that refuses loopback, link-local, private and reserved addresses unless the source sets `allow_private_network: true`.
  - Send source headers only to the configured origin.
  - Apply the same policy to robots, sitemap and `confirm_missing` fetches.
- **Dependencies:** none.
- **Acceptance:**
  - A security test reproduces the probe and asserts zero requests to the redirect target.
  - A security test asserts a private-IP URL is refused by default and allowed only with the flag.
  - Existing crawler tests pass.

### P0-2 Exclusive sync per source · LB · M — **done 2026-12-03**
> **Delivered:**
> - Migration `0002_sync_leases`.
> - `webmind.storage.leases` (atomic acquire, heartbeat thread, fencing generation, owner-only job completion).
> - Abandoned-job recovery at start-up and before each sync.
> - Scheduler leader lease, plus a due re-check under the source lease.
> - Webhook, admin and CLI syncs wait (`lease_wait_seconds`, `--wait`).
>
> **Acceptance:** met on SQLite: concurrent syncs run once; one scheduled job per interval across runtimes; a killed process leaves no permanent lock or `running` job. PostgreSQL variants exist and run in CI only (not executed locally: no PostgreSQL available).
- **Current:** admin, webhook and scheduler syncs can run concurrently on one source (S5). Jobs stuck in `running` are never reaped.
- **Rationale:** concurrent syncs threaten index integrity, and they become certain with more than one replica plus `scheduler: true`.
- **Scope:**
  - A DB-backed `LeaseStore` (a lease row with an expiry).
  - `sync_source` acquires the lease or returns `skipped: already running`.
  - The scheduler takes a leader lease.
  - A startup or maintenance reaper marks expired `running` jobs `failed`.
- **Dependencies:** P1-1 (migrations) if the lease table is added after the 0.1 baseline. Otherwise, ship it as part of the baseline.
- **Acceptance:**
  - A test starts two concurrent syncs of one source: one runs, one reports skipped, and the chunk count equals the single-run count.
  - A test runs two app instances with the scheduler on a shared DB, and only one sync job row is created per interval.
  - A killed-process simulation leaves no permanent `running` rows after maintenance.

### P0-3 Policy revocation for unchanged content · LB · S  *(added 2026-12-03)* — **done 2026-12-03** (uncommitted; short-term fix)
- **Current:** a tightened `path_rule` or source access does not apply to already-indexed content that has not changed (SECURITY S12, reproduced).
- **Scope:**
  - Refresh `access` on the `not_modified` path.
  - Recompute ACLs per source when its policy hash changes (startup or reload), without fetching.
  - Fix the misleading comment at `sync.py:329`.
  - Structural fix: query-time policy evaluation (product roadmap G2).
- **Dependencies:** P1-1 (stores the policy hash).
- **Acceptance:**
  - A security test reproduces the probe: no hits for excluded principals after re-sync, and after a restart with no sync.

### P0-4 Source removal revokes indexed content · LB · S  *(added and done 2026-12-03, uncommitted)*
- **Was:** deleting a source from configuration left its indexed documents retrievable (SECURITY S13, reproduced).
- **Done:**
  - Retrieval admits only resources of currently configured `(tenant, source)` pairs.
  - Content is kept, so re-adding the source restores it.
  - Start-up logs a warning.
- **Acceptance (met):** `tests/security/test_source_removal.py` covers all retrieval paths, reversibility and a tenant move.
- **Follow-up:** permanently purging hidden content belongs to P1-6.

> **Sequencing note (2026-12-03):** the product definition in [docs/product](../product/IMPLEMENTATION_ROADMAP.md) adds
> governance v2, a shared configuration engine, onboarding and four product surfaces. That document re-sequences
> this roadmap into phases (Milestone 1 → 0.2.0 → surfaces). It keeps every task, ID and acceptance criterion here, and
> it promotes P2-4, P2-8 and P2-9.

## P1 — product completeness and reliability

### P1-1 Schema migrations (Alembic) · LB · M — **done 2026-12-03** (uncommitted)
> **Delivered:**
> - Baseline `0001_baseline`, frozen to the 0.1 schema, including the keyword index.
> - Verified, data-preserving adoption of unversioned 0.1 databases.
> - `webmind migrate [--status|--sql|--no-backup]`.
> - Start-up refuses outdated, newer and unrecognized schemas. `database.auto_migrate: true` replaces the planned `--auto-migrate` flag, so it also covers `ask`/`index`/`doctor`.
> - Atomic, locked upgrades with an automatic SQLite backup and a keyword-index invariant check.
>
> **Evidence:** `tests/integration/test_migrations.py` (15 SQLite tests, plus 2 PostgreSQL tests that run in CI only). They use a real 0.1 database produced by the committed 0.1 code, and include a hard-killed migration process. **Not yet met:** running the PostgreSQL upgrade test against a real server (CI-only; not run locally).
- **Current:** `create_all` only.
- **Rationale:** without migrations, the first post-launch release strands every user's data.
- **Scope:**
  - Alembic environment packaged in the wheel, with the current schema as the baseline revision.
  - A `webmind migrate` command.
  - `serve` and `index` refuse to run on an outdated schema (or migrate with `--auto-migrate`).
  - Pre-baseline 0.1 databases are detected and stamped.
- **Dependencies:** none. Do this first in P1.
- **Acceptance:**
  - CI creates a 0.1 database, upgrades it to head on SQLite and PostgreSQL, and runs the demo scenario tests against it.
  - Downgrades are documented as unsupported.

### P1-2 Registry publication and release pipeline · LB · M
- **Current:** nothing is published. The npm `webmind` org/user already exists. There is no CHANGELOG, tag or release workflow.
- **Scope:** see [LAUNCH_READINESS](LAUNCH_READINESS.md):
  - Resolve the npm scope (own it or rename, e.g. `webmind-react`).
  - Register the PyPI names.
  - Add a tag-triggered workflow: build, test, `twine check`, Trusted Publishing, provenance.
  - Add a CHANGELOG and SemVer policy.
  - Bundle `py.typed`.
  - Remove `hello.md` and tighten the sdist includes.
- **Dependencies:** P0-1, P0-2, P1-1.
- **Acceptance:**
  - The README's install section is `pip install webmind` / `npm install <name>`.
  - A fresh-machine smoke job in CI installs the published artifacts from TestPyPI and the npm `next` tag, then runs `init → index → ask → serve → widget.js → /v1/me`.

### P1-3 Plugin registry (entry points) · LB · L
> **Status (2026-12-05, Integration Platform v1):** done for connectors: `core/connector_registry.py`, built-ins registered through the same path, plugin-supplied Pydantic models via the `webmind.connectors` entry-point group, `webmind connectors types`. Plugin resources go through the unchanged engine (`access_for`, tenant assignment; tested with a test plugin). Still open: the other entry-point groups (`.llm`, `.embeddings`, ...), `webmind plugins list` and the example plugin package.

- **Current:** connectors and providers are closed sets (GAP F2/F3).
- **Rationale:** this is the north-star requirement of "without modifying WebMind's source". It is cheaper to establish before 1.0 than after users depend on the closed config schema.
- **Scope:**
  - Entry-point groups: `webmind.connectors`, `.llm`, `.embeddings`, `.rerankers`, `.vectorstores`, `.parsers`.
  - Plugin-supplied Pydantic config models.
  - Built-ins registered through the same path.
  - `webmind plugins list`.
  - A cookiecutter-style example plugin in `examples/plugin-connector/`.
- **Dependencies:** none (independent of P0).
- **Acceptance:**
  - An external package installed with `pip install ./examples/plugin-connector` adds a source type usable from YAML, without any core edit.
  - A security test proves plugin resources still pass through `access_for` and tenant assignment.
  - Unknown types still fail validation with a clear message.

### P1-4 Database-rows and HTTP-JSON sources · LB · M
> **Status (2026-12-05):** the `database` source is done (read-only connection, configured tables instead of free SQL, column mapping, `updated` watermark with lookback and periodic full reconciliation, row ACL/label columns; SQLite and PostgreSQL tested). The `http_json` source is delivered as the generic `rest` connector (V2.1, 2026-12-06): configured endpoints, bearer/API-key/basic/OAuth2 auth, four pagination strategies, bounded retries, `updated`-watermark incremental sync, row ACL pointers, under the V1 address policy. See `docs/connectors/README.md`.

- **Current:** missing. SQL is analytics-only.
- **Rationale:** "dynamic data platforms" (catalogs, course listings, directories) are a primary audience.
- **Scope:**
  - The `database` source: a read-only connection, a query, column mapping to title, body and URL, an `updated_at` watermark, and an access expression from row columns.
  - The `http_json` source: a paginated GET, JSONPath-style mapping, the same watermark, and the P0-1 address policy.
- **Dependencies:** P1-3 (implemented as built-in plugins); P0-1 for the address policy.
- **Acceptance:**
  - Integration tests index 1,000 rows, update 10 and delete 5. The incremental sync touches only 15, and per-row access rules are enforced in retrieval (security tests).

### P1-5 JWKS / key sets / tenant–issuer binding · LB · M
- **Current:** one static key, no JWKS, and RS/ES untested (S4).
- **Scope:**
  - A `KeyProvider` with static keys, a `kid` key set, and a JWKS URL (cached, refresh on unknown `kid`, bounded refresh rate).
  - An optional `tenants.<id>.issuers/audiences` binding.
  - `audience` required when `environment: production`.
  - RS256 and ES256 tests.
- **Dependencies:** none.
- **Acceptance:**
  - Tests cover a JWKS mock with rotation (old and new `kid` both valid during overlap).
  - A token for tenant B signed by tenant A's issuer is rejected.
  - An RS256 token from a generated key pair is accepted, and a tampered one is rejected.
  - A docs example forwards Keycloak/Entra ID tokens directly.

### P1-6 Retention, erasure and data inventory · LB · S
- **Current:** `audit_days` is a no-op. Conversations and metrics are never pruned. There is no erasure (S3).
- **Scope:**
  - A maintenance task enforcing `audit_days`, plus new `conversation_days` and `metrics_days` settings.
  - `webmind maintenance`, and a scheduler hook.
  - `webmind users forget` and the matching admin endpoint (audited).
  - `docs/privacy.md` listing each stored field.
- **Dependencies:** P1-1.
- **Acceptance:**
  - Tests seed old rows and show that maintenance removes exactly those older than each window.
  - After `forget`, no table contains that `user_key` except the erasure audit event.

### P1-7 Rate limiting hardening · S
- **Current:** per-process and proxy-naive, invalid tokens are unthrottled, and costs are unweighted (S2).
- **Scope:**
  - Trusted-proxy client IP, documented together with `--proxy-headers`.
  - A failed-authentication bucket per IP.
  - Separate buckets for LLM-backed endpoints.
  - A `RateLimitStore` interface with in-memory and database implementations.
- **Acceptance:**
  - Tests: 1 anonymous abuser behind a proxy does not exhaust a second client's quota when `X-Forwarded-For` is trusted.
  - Tests: 20 bad tokens lead to 429.
  - Tests: two app instances sharing the DB store enforce one combined limit.

### P1-8 Provider resilience · S
- **Current:** no retries or fallback.
- **Scope:**
  - Bounded retries with jittered backoff on connect errors, 429 and 5xx for the LLM and embedding adapters. Streaming is never retried after the first token.
  - Optional `llm.fallback` provider.
  - The user-facing error says the assistant is temporarily unavailable, while search results still return.
- **Acceptance:** mock-transport tests for retry counts and backoff bounds, fallback activation, and an answer degrading to extractive mode when the LLM fails.

### P1-9 Release-quality gates · S
- **Scope:**
  - mypy (or pyright) on `src/webmind` public modules in CI.
  - Coverage measurement with a floor (start at the measured value, then ratchet).
  - A committed `openapi.json` snapshot test.
  - Dependabot for pip, npm and Actions.
  - A constraints file for CI.
- **Acceptance:** CI fails on public-signature type errors, unreviewed API schema changes, or a coverage drop.

### P1-10 Real-model quality baseline · S
- **Current:** evaluation exists only on the hashing embedder and 15 demo questions.
- **Scope:**
  - Expand the evaluation set to at least 60 questions, including paraphrases, negatives (out-of-scope questions that must not be answered), permission-sensitive questions, and adversarial injection pages (S7).
  - Report results for the hashing embedder and one local model (Ollama `nomic-embed-text`).
  - Document the recommended production embedder.
- **Acceptance:** `docs/evaluation.md` reports both configurations with commands to reproduce, and CI gates the hashing numbers.

## P2 — observability, scale, integrations, DX

| ID | Task | Current → Scope | Acceptance |
| --- | --- | --- | --- |
| P2-1 | Structured logs + request IDs | stdlib logs → JSON format option, `X-Request-ID` echoed and stored on audit events | A log line and audit row share the ID in an integration test |
| P2-2 | `/metrics` | `QueryMetric` written but unused → Prometheus counters/histograms (requests, latency, retrieval hits, denials, sync outcomes), protected | Scrape test parses the exposition format |
| P2-3 | OpenTelemetry (`[otel]`) | no-op config → spans for plan/retrieve/tool/LLM | In-memory exporter test sees the span tree for one chat |
| P2-4 | SQL-pushed ACL pre-filter | O(resources) Python + unbounded `IN` → SQL predicates for simple rules, join on `resource_acl` | 50k-resource benchmark: pre-filter < 50 ms p95; no bound-parameter failure at 100k |
| P2-5 | Token-aware chunking + context budget | character chunks → token approximation, per-model budget | Unit tests: chunk sizes within ±10% of target tokens; prompt never exceeds the configured window |
| P2-6 | `webmind worker` + DB job table | in-process tasks → optional separate worker | Sync continues while the API restarts; job states are correct |
| P2-7 | S3-compatible object store (`[s3]`) | local only → `ObjectStore` S3 impl | MinIO-compatible test (CI service) for CAS + exports |
| P2-8 | Policy explain/simulate (*`webmind policy explain` on the current model done 2026-12-03 as product G0; the API endpoint and simulate/who/diff remain*) | none → `POST /v1/admin/policy/explain`, `webmind policy explain` | Returns the matching rule/capability for allow and deny on fixtures |
| P2-9 | Error contract | `{detail}` → `{code,message,request_id}` with stable codes; SDKs expose typed errors | SDK tests branch on codes |
| P2-10 | React SDK browser tests | SSR only → Playwright/CDP hydration + interaction tests in CI (headless Chrome) | Send, stream, export menu and theme verified in CI |
| P2-11 | Accessibility check | manual → axe-core run in the browser test job | Zero serious/critical violations |
| P2-12 | Anonymous session keys | shared `anonymous` key → per-session `anon:<id>` (S6) | Two anonymous clients cannot resume each other's conversations |
| P2-13 | Tenant-scoped admin + multiple admin keys | global key (S11) | Tenant admin cannot read another tenant's audit |
| P2-14 | Demo-secret guard | (S9) → refuse non-loopback bind with demo secrets; `doctor` warning | Test asserts refusal |
| P2-15 | Crawl etiquette | → `Crawl-delay`, 429/`Retry-After`, per-host concurrency | Mock site returning 429 sees backoff |
| P2-16 | Backup/restore CLI | none → `webmind backup` / `restore` (DB + CAS + config hash) | Round-trip test restores an index that answers identically |
| P2-17 | Additional parsers | → CSV/XLSX/PPTX/JSON ingestion as extras | Fixtures parse to sections; untested DOCX gets a test |

## P3 — post-launch

| ID | Task | Note |
| --- | --- | --- |
| P3-1 | SaaS connectors (SharePoint, Confluence, Google Drive, Notion) as separate plugin packages | Depends on P1-3; community-friendly |
| P3-2 | Admin web console (sources, sync, audit, policy explain) | Only after P2-8 proves the APIs |
| P3-3 | Answer caching keyed by (tenant, ACL signature, normalized question, index generation) | Must include the ACL signature to stay permission-safe |
| P3-4 | Groundedness/faithfulness evaluation (LLM-as-judge optional, rule-based default) | Extends P1-10 |
| P3-5 | Per-tenant runtime config (sources/datasets via API, no restart) | Large; design with P1-3 |
| P3-6 | Cost controls: per-tenant/user token budgets for paid LLMs | Uses P2-2 metrics |
| P3-7 | i18n: UI string catalog; non-English rule planner patterns | |
| P3-8 | Redis rate-limit store (`[redis]`) | Only if the DB store proves insufficient |
| P3-9 | Egress policy for operator-configured URLs (S8) | Matters once sources can be added via API |
| P3-10 | Reduce LangGraph engine to a documented example if unused | Maintenance cost reduction |

## Dependency graph (launch path)

```
P0-1 SSRF ───────────────┐
P1-1 migrations ─► P0-2 sync lease ─► P1-6 retention/erasure
P1-3 plugin registry ─► P1-4 database / http_json sources
P1-5 JWKS                │
P1-7, P1-8, P1-9, P1-10  │
            all LB items ─┴─► P1-2 publish 0.2.0
```

Critical path ≈ P1-1 (M) → P0-2 (M) → P1-3 (L) → P1-4 (M) → P1-2 (M): about **8–10 engineer-weeks**, with P0-1,
P1-5 to P1-10 in parallel.

A smaller launch, a **"0.2 core" without P1-3/P1-4**, is possible in about 4–5 weeks. It would ship a well-secured
website/files assistant, but the config schema would then have to open up after users depend on it. This audit
recommends including P1-3 in the first public release.

**File repository connector (V2.3, 2026-12-06).** The `filesystem` source indexes PDF, DOCX, XLSX, PPTX, Markdown, TXT and HTML trees with path identity, change/rename/deletion handling and filesystem boundaries; see `docs/connectors/files.md`. **V2.5** closes the check-then-open race (race-free open per platform), adds cross-platform handling of special files, Windows names and cloud placeholders, and Linux/Windows CI with a platform-coverage gate (`.github/scripts/check_platform_coverage.py`). Remaining: remote repositories behind the `FileStore` boundary (S3-compatible storage, SharePoint/Drive shares), OCR, a filesystem watcher.

**Connector Developer SDK (V2.2, 2026-12-06).** Third parties build, test, package and install connectors against `webmind.connector_sdk` without touching core; see `docs/connectors/sdk.md`. Remaining: out-of-process (isolated) connectors, a connector registry/index, per-source capability declarations.
