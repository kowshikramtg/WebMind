# WebMind Engineering & Product Audit

> **Historical snapshot.** This audit describes the repository as of 2026-12-02 (version 0.1.0). Many of its
> findings have since been addressed; it is kept as a record, not as the current state. For what exists today see
> [../status.md](../status.md), [../performance.md](../performance.md) and the [changelog](../../CHANGELOG.md).

Audit date: 2026-12-02 · Commit `ec1e3f3` · Scope: whole repository, CI history, packaging, registries.
This was an audit only: no code, dependencies or Git history were changed by it.

| Document | Contents |
| --- | --- |
| [CURRENT_STATE.md](CURRENT_STATE.md) | Verified capability inventory, test/CI/package state, maturity |
| [GAP_ANALYSIS.md](GAP_ANALYSIS.md) | Functional, architectural, DX and overlooked gaps against the product vision |
| [SECURITY_REVIEW.md](SECURITY_REVIEW.md) | Threat model, sound controls, 12 findings with severity and remediation (S12 added 2026-12-03) |
| [TARGET_ARCHITECTURE.md](TARGET_ARCHITECTURE.md) | Component boundaries, extension points, core vs optional |
| [ROADMAP.md](ROADMAP.md) | P0–P3 tasks with scope, dependencies and acceptance criteria |
| [LAUNCH_READINESS.md](LAUNCH_READINESS.md) | PyPI/npm blockers, release checklist |

## Evidence collected

- `pytest`: 156 passed, 1 skipped (PostgreSQL, which passes in CI). `pytest -m security`: 51 passed.
- `ruff`, `tsc` and 35 JS tests: clean.
- CI on `ec1e3f3`: 10/10 jobs green (Linux 3.10–3.13, Windows, PostgreSQL + pgvector, Docker build + smoke, pip-audit, React SDK).
- `uv build` of both Python packages and `npm pack --dry-run`: succeed.
- Registry lookups: PyPI `webmind` / `webmind-client` unregistered; npm `webmind` org/user **exists**.
- Reproduced crawler redirect SSRF + header forwarding with an in-process mock transport (no network).
- Code tracing of identity, policy, retrieval, analytics compiler, sync, API and widget.

## Final verdict

### 1. What WebMind actually is today
A **single-node, well-tested alpha** of a permission-aware assistant server:
- **Ingestion:** crawls a website and/or reads a folder.
- **Retrieval:** hybrid search over SQLite or PostgreSQL.
- **Answers:** grounded, cited answers through Ollama, any OpenAI-compatible endpoint or Anthropic, or extractive answers with no LLM.
- **Analytics:** a declarative semantic layer over read-only SQL.
- **Front end:** a polished script widget and a React SDK.

Its security core is real and enforced in code:
- Signed host-app identity.
- RBAC/ABAC/path rules.
- Row, column and date policies.
- Tenant predicates on every path.
- No model-written SQL.

It runs fully offline on a laptop.

### 2. Vision alignment and maturity
- **Aligned:** local-first, vendor-neutral, security-first and embeddable.
- **Not yet aligned:** "install from a registry", "bring your own data sources without modifying the source", "enterprise SSO", "dynamic data platforms" and "multi-tenant operations".
- **Maturity:** strong alpha for websites and files on one server. It is not a production-grade platform for the broader vision. `docs/status.md` is broadly honest; this audit adds three omissions and one distribution blocker.

### 3. Top five deficiencies and overlooked areas
1. **Crawler redirect SSRF and credential-header leak** (High, reproduced): the only High security finding.
2. **Closed extension model.** Connectors and providers are hard-coded `if/elif` sets, and only website and filesystem sources exist. Nobody can integrate a new source without forking.
3. **No schema migrations.** The first post-launch upgrade has no safe path.
4. **Single-process assumptions.** Syncs have no lease, the scheduler runs in every replica, and the rate limiter is in-memory and proxy-naive.
5. **Privacy lifecycle gaps.** `retention.audit_days` does nothing; conversations and metrics grow forever; there is no per-user erasure. Related: no JWKS/OIDC support for identity.

### 4. Five highest-value next actions
1. Fix S1 (manual redirect validation, private-address policy, origin-bound headers). Effort: S.
2. Add Alembic migrations with the 0.1 schema as the baseline. Effort: M.
3. Add the entry-point plugin registry plus built-in database-rows and HTTP-JSON sources. Effort: L + M.
4. Add JWKS/key-set identity with tenant–issuer binding, plus RS/ES tests. Effort: M.
5. Add the sync lease and maintenance task (retention, erasure, stuck-job reaper). Then set up the release workflow with Trusted Publishing, after resolving the npm name. Effort: M + M.

### 5. Critical path to launch readiness
P1-1 migrations → P0-2 sync lease → P1-3 plugin registry → P1-4 generic sources → P1-2 publish.
P0-1, P1-5 and P1-6 to P1-10 run in parallel.

- **Full scope:** about 8–10 engineer-weeks to a 0.2.0 that matches the vision.
- **Narrower option:** about 4–5 weeks for a scoped "websites and files" 0.2. This audit recommends against it, because the config schema would have to break after launch.

### 6. Core versus optional

- **Core:**
  - Identity (including JWKS), the policy engine, audit and the tool registry.
  - The orchestrator and rule planner.
  - SQLite/PostgreSQL metadata and FTS, and the database vector store.
  - Website, filesystem, database-rows and HTTP-JSON connectors.
  - HTML, Markdown and text parsers.
  - Ollama and OpenAI-compatible adapters, plus hashing embeddings.
  - Database-backed leases and rate limiting.
  - JSON logs, `/metrics`, the health endpoints and the widget.
- **Optional (extras or separate packages):**
  - pgvector, S3, PDF/DOCX/XLSX parsing, report exports.
  - Anthropic, sentence-transformers/rerankers, LangGraph.
  - OpenTelemetry, Redis.
  - SaaS connectors and third-party vector stores.

Redis, Celery, Docker and cloud services must never become required.

### 7. Can independent developers install and integrate it today?
**From a source checkout, yes, for a public website or a document folder on a single server.** That path is
validated end to end, and the README's commands are tested.

**From registries, no.** For enterprise SSO, database or API-backed content, custom sources, safe upgrades or
multi-replica operation, also no.

## Follow-up (2026-12-03)

The product and governance design in [docs/product](../product/PRODUCT_VISION.md) reconciles with this audit.

**New finding:**
- **S12 (High, reproduced):** policy tightening does not reach unchanged, already-indexed content. It is added to SECURITY_REVIEW, ROADMAP (P0-3) and LAUNCH_READINESS (B10).

**Re-sequencing:** [IMPLEMENTATION_ROADMAP](../product/IMPLEMENTATION_ROADMAP.md) re-sequences the roadmap. No existing blocker was removed.
