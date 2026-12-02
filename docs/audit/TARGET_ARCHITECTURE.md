# WebMind: Target Architecture

Audit date: 2026-12-02 · Commit `ec1e3f3`

Principle: **keep the current trust core, open the edges.** The identity → policy → tool-registry → read-only
semantic-SQL path is the product's most valuable asset and is already sound. The target architecture changes what
surrounds it:
- **Extension points**, so integrations live outside core.
- **State that survives multiple processes**, behind interfaces whose defaults stay local.
- **Lifecycle machinery:** migrations, retention and jobs.

Nothing here makes Docker, Redis or a cloud service mandatory.

## 1. Component boundaries

```
                         ┌──────────────────────── Host application ───────────────────────┐
                         │  session → token (own JWT, or forwarded OIDC token)             │
                         │  <script widget.js> | @webmind/react | webmind-client | REST    │
                         └───────────────────────────────┬─────────────────────────────────┘
                                                         │ Bearer token
┌──────────────────────────────────────── webmind (core package) ─────────────────────────────────────────┐
│ API layer (FastAPI)        /v1 chat·stream·search·analytics·exports·me·health   admin   webhooks          │
│   ├─ RateLimitStore  ◄── interface: memory (default) | database | redis (extra)                           │
│   └─ error contract: {code, message, request_id}                                                          │
│                                                                                                            │
│ Identity  ── KeyProvider: static HS/RS/ES | JWKS URL (cached, kid rotation) | per-tenant issuer binding    │
│ Policy engine (RBAC + ABAC + path rules + row/column/date policies)   + explain/simulate API               │
│ Orchestrator ── planner (rules | LLM) ── ToolRegistry  ◄── the only door to data (unchanged)              │
│     tools: retrieve · navigate · records · aggregate · compare · export                                    │
│                                                                                                            │
│ Retrieval   permission pre-filter (SQL-pushed for simple ACLs) → VectorStore + KeywordIndex → RRF → rerank │
│ Analytics   semantic layer compiler → read-only engines (sqlite | postgres | mysql)                       │
│ Ingestion   SourceConnector registry → parsers registry → chunker (token-aware) → embed cache → upsert     │
│ Jobs        JobRunner interface: in-process (default) | external worker process; DB-backed leases          │
│ Lifecycle   Alembic migrations · retention/erasure task · backup/restore CLI                               │
│ Telemetry   structured logs (JSON opt-in) · /metrics (Prometheus text, opt-in) · OTel traces (extra)        │
│                                                                                                            │
│ Storage interfaces: MetadataDB (SQLAlchemy: sqlite | postgres) · VectorStore (database | pgvector |        │
│                     plugin) · KeywordIndex (FTS5 | PG FTS) · ObjectStore (local | s3 extra)                │
└────────────────────────────────────────────────────────────────────────────────────────────────────────┘
        ▲ entry points: webmind.connectors · webmind.llm · webmind.embeddings · webmind.vectorstores ·
        │               webmind.rerankers · webmind.parsers
┌───────┴───────── optional packages (separate distributions or extras) ──────────────────────────────────┐
│ webmind-connector-s3 · -sharepoint · -confluence · -gdrive · webmind[otel] · webmind[redis] · webmind[st]│
└─────────────────────────────────────────────────────────────────────────────────────────────────────────┘
```

## 2. Key design decisions

### D1. Plugin registry via Python entry points
- Each extension kind gets an ABC: `SourceConnector`, `LLMProvider`, `EmbeddingProvider` and `Reranker` already exist; `VectorStore` and `Parser` need to be formalized.
- Each kind also gets an entry-point group. Built-ins register through the same mechanism.
- The source config becomes an **open union**:
  - Known built-in types keep strict schemas.
  - Unknown `type:` values resolve through the registry, and the plugin supplies its own Pydantic config model, so validation stays strict.
- **Why:** this turns integration requests into separate packages. Core stays small, and third parties can ship connectors without forking. It is the direct answer to "without modifying WebMind's source".

### D2. Database-rows and HTTP-JSON sources in core
- These two generic sources cover most "dynamic data platform" cases (catalogs, course listings, directories, knowledge tables).
- Each has a declarative mapping: query or endpoint → `title`, `body`, `url`, `updated_at`, and an `access` expression from columns.
- They reuse the incremental sync machinery (content hash + `updated_at` watermark).
- SaaS connectors (SharePoint, Confluence, Drive, Notion) stay **out of core**.

### D3. Identity through `KeyProvider`
- Static keys (today), a key set with `kid`, and a JWKS URL with TTL caching and forced refresh on unknown `kid`.
- An optional `tenants: {id: {issuers: [...], audiences: [...]}}` binding, so a tenant claim must agree with the key or issuer that signed it.
- Claim mapping (`roles_claim`, `attributes_claim`, `tenant_claim`) already exists and carries over unchanged.
- **Why:** this lets university and enterprise deployments forward existing OIDC tokens. The host app no longer needs a token-minting endpoint when its IdP tokens already carry roles.

### D4. Shared-state interfaces with local defaults

| Concern | Interface | Default (no new services) | Scale-out option |
| --- | --- | --- | --- |
| Rate limiting | `RateLimitStore` | in-memory | database table, or Redis (`webmind[redis]`) |
| Sync exclusivity | `LeaseStore` | database row with expiry | same (PostgreSQL `SKIP LOCKED`) |
| Scheduler | leader via `LeaseStore` | single process | any replica can lead |
| Vector cache | generation-checked in-memory (today) | unchanged | pgvector removes the need |
| Jobs | `JobRunner` | in-process asyncio | `webmind worker` process consuming a DB-backed job table |

No Redis or Celery is required at any tier. A DB-backed job table plus `webmind worker` is enough for the expected scale.

### D5. Migrations and lifecycle
- **Migrations:** Alembic migrations ship in the wheel, and `webmind migrate` runs them. `serve` refuses to start on an out-of-date schema unless `--auto-migrate` is given.
- **The 0.1 schema is the baseline revision.** Existing users keep their databases, and the baseline stamp is detected on first run.
- **Retention:** one `maintenance` task applies retention (audit, conversations, metrics, exports, versions), reaps stuck `running` jobs, and runs from the scheduler or `webmind maintenance`.
- **Erasure:** `webmind users forget` (and an admin endpoint) deletes per-user data.

### D6. Retrieval scaling path
- **Permission pre-filter:** compile common access rules (`public`, `roles any-of`, tenant) into SQL predicates. Evaluate complex ABAC in Python only on the reduced candidate set. Never bind an unbounded `IN` list. Use a temporary table or a join on a materialized `resource_acl` table.
- **Vector backends:**
  - The database brute-force store stays the zero-dependency default, documented for corpora up to roughly 50k chunks.
  - pgvector is the documented scale path.
  - Third-party vector stores (Qdrant, OpenSearch, etc.) come through the plugin registry, not core.
- **Chunking:** token-aware, using a tokenizer-free approximation by default and the provider tokenizer when available.

### D7. Observability
- **Logs:** opt-in JSON log format, with request IDs propagated to the audit log and returned in the `X-Request-ID` header.
- **Metrics:** `/metrics` in Prometheus text format, admin-key protected or on a separate port, built from counters and histograms that already exist conceptually (the `QueryMetric` fields).
- **Traces:** OpenTelemetry spans for retrieve, plan, tool and LLM calls under a `webmind[otel]` extra. The existing no-op `telemetry` section becomes real. It stays off by default, and nothing is ever sent to a WebMind-operated service.

### D8. Public contract and versioning
- The `/v1` REST contract has a committed `openapi.json` snapshot, and CI fails on unreviewed changes.
- Errors use the shape `{code, message, request_id}`, with stable `code` values.
- Versioning is SemVer. Pre-1.0 minors may break with a CHANGELOG entry and a migration.
- The Python public API is declared in `__all__`, with `py.typed` shipped.

## 3. Core versus optional

| Belongs in core (`webmind`) | Optional extra / separate package |
| --- | --- |
| Config schema, identity (HS/RS/ES + JWKS), policy engine, audit, tool registry, orchestrator, rule planner | LangGraph engine (`[langgraph]`) |
| SQLite + PostgreSQL metadata, FTS5 + PG FTS, database vector store | pgvector driver (`[postgres]`), third-party vector stores (plugins) |
| Website, filesystem, database-rows, HTTP-JSON connectors | S3 (`[s3]`), SharePoint/Confluence/Drive/Notion/Slack (separate `webmind-connector-*` packages) |
| HTML, Markdown, text parsers | PDF (`[pdf]`), DOCX (`[docx]`), XLSX/CSV/PPTX ingestion |
| `none`, Ollama and OpenAI-compatible LLM adapters (pure httpx) | Anthropic SDK (`[anthropic]`), other vendor SDKs as plugins |
| Hashing + Ollama/OpenAI-compatible embeddings (pure httpx) | sentence-transformers / cross-encoder (`[local-embeddings]`, `[rerank]`) |
| In-memory/DB rate limiting, DB leases, in-process jobs + `webmind worker` | Redis rate-limit store (`[redis]`) |
| JSON logs, `/metrics`, health/ready | OpenTelemetry exporter (`[otel]`) |
| CSV/JSON exports | XLSX (`[xlsx]`), PDF reports (`[reports]`) |
| Script widget (served by the API) | `@webmind/react` (npm), `webmind-client` (PyPI) |

The rule: core may depend only on pure-Python packages with wheels for all platforms (today's dependency list
already meets this). Anything that pulls native ML stacks, vendor SDKs or network services is an extra or a plugin.

## 4. What stays the same

- The tool registry as the only data access path.
- The permission pre-filter before ranking.
- Read-only semantic-layer analytics with no model-written SQL.
- Questions-only conversation memory.
- The 401 on invalid tokens.
- The client-export policy.
- The widget's no-`innerHTML` rendering.

These are the product's security guarantees. The release-blocking `security` test marker should keep growing with every extension point (for example, a plugin connector must not be able to bypass `access_for`).
