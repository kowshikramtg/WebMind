# Implementation status (0.1.0)

An honest map from the specification to what exists and what has been verified.
"Tested" means an automated test in this repository passes. "Untested here" means the
code exists but was not exercised in the author's environment.

| Area | Status |
| --- | --- |
| Config schema, validation, secrets via env | Done, tested |
| Provider interfaces; Ollama, OpenAI-compatible, Anthropic | Done. Ollama/OpenAI tested against mocked HTTP; Anthropic against a fake SDK client (request shape). **Not run against live services.** |
| Embeddings: hashing, Ollama, OpenAI-compatible | Done; hashing tested; remote ones mocked. sentence-transformers / cross-encoder: code only, **untested here**. |
| Website crawler, filesystem connector | Done, tested (crawler against an in-memory site) |
| Integration platform v1: connector type registry (built-ins + `webmind.connectors` entry points), `database` source (read-only, row ACLs/labels, checkpointed incremental sync), `connectors types/add/validate/inspect/test/status/remove`, source health in status and doctor | Done; tested on SQLite and PostgreSQL (`tests/integration/test_integration_platform.py`). REST/SaaS/S3 connector types not built in. MySQL database sources untested |
| REST API connector (`rest` source, V2.1): API key / bearer / basic / OAuth2 client credentials, page / offset / cursor / link pagination with loop guards, bounded retries with `Retry-After`, API-host-only requests through the crawler's address guard, categorized failures and per-job diagnostics, incremental sync only where `since_param` is declared, empty-listing deletion guard | Done; tested against a local HTTP server on SQLite and PostgreSQL (`tests/integration/test_rest_connector.py`). No live third-party API was used. Not supported: mutual TLS, request signing (e.g. AWS SigV4), non-JSON responses, sub-resource (parent/child) endpoints, GraphQL |
| File repository connector (`filesystem` source, V2.3): PDF, DOCX, XLSX, PPTX, Markdown, TXT and HTML, stable path identity, modification detection, rename and safe deletion handling, corrupt / partial / oversize / changing-file handling, traversal and symlink/junction boundaries (V2.5: race-free open by directory descriptor with `O_NOFOLLOW` on POSIX, handle validation on Windows; pipes, devices, device names and alternate streams never opened; scans disturbed mid-way are never authoritative), optional `ingestion.file_roots`, mass-deletion guard, `document_metadata` control, health diagnostics | Done; tested on SQLite and PostgreSQL (`tests/integration/test_file_repository.py`, `tests/integration/test_filesystem_safety.py`) with real office files built by `examples/file-repository/make_samples.py`. Not supported: OCR, password-protected PDFs, legacy `.doc/.xls/.ppt`, DOCX tables, remote repositories (the `FileStore` boundary exists; no remote store) |
| Connector Developer SDK (V2.2): public versioned API `webmind.connector_sdk` (SDK API 1.0), `webmind connector new/check/test/package/info`, contract-test harness (~40 checks), `JsonApi` safe HTTP client, `Watermark`, error classification and retries, SDK compatibility rules enforced at plugin load, plugin allowlist (`WEBMIND_CONNECTOR_PLUGINS`), engine-side vetting of connector output | Done; proven with a separate example package (`examples/connector-sdk/helpdesk`) built into a wheel, installed with pip and driven through the CLI. Plugins are **not sandboxed** (in-process Python). Not supported: out-of-process connectors, write connectors, per-source capabilities |
| HTML/Markdown/PDF/text parsing; DOCX | HTML/MD/PDF/text tested; **DOCX untested** |
| Sync: new/changed/deleted/unchanged, versioning, retention, CAS, embedding cache | Done, tested on SQLite |
| Hybrid retrieval (vector + FTS5/BM25, RRF), citations, navigation deep links | Done, tested (SQLite) |
| PostgreSQL FTS + pgvector | Done; test exists, runs in CI. **Not run locally**. |
| RBAC, ABAC, resource ACLs, tenant isolation, row filters, date windows | Done, tested |
| Public aggregate analytics; field-level (column) access; row/date policies scoped to protected fields | Done; 14 security tests plus a live 32-case HTTP matrix (`examples/basic-website/verify_access_matrix.py`) |
| Read-only enforcement, audit log | Done, tested |
| Planner (rules + LLM), tool registry, native and LangGraph engines | Done, tested (LLM planner with scripted stand-in) |
| Analytics, comparison, correlation, charts, histograms | Done, tested on SQLite; quarter bucketing on PostgreSQL in the CI test; **MySQL untested** |
| Exports CSV/JSON/XLSX/PDF, expiring owner-only downloads | Done, tested |
| REST API, SSE streaming, webhooks, admin API, rate limiting | Done, tested |
| Widget and `@webmind/react` interface (iOS-style redesign, streaming, citations with previews, interactive charts, tables, exports) | Done. Widget **verified in headless Chrome** (desktop, dark, mobile; real exports checked byte-for-byte: PNG, SVG, CSV, XLSX via openpyxl, Markdown, server Excel); React components server-rendered in tests and inspected in Chrome, **not hydrated/interacted with in a browser**. Firefox/Safari untested; PDF export opens the print dialog (not automated) |
| `webmind-client` (Python) | Done; tested |
| CLI (init/serve/doctor/index/sync/connectors/token/ask/eval) | Done, tested |
| Docker image / Compose | Written, **not built here** (no Docker available); CI builds the image |
| Sync coordination: database leases, heartbeat, stuck-job recovery, scheduler leader election | Done; tested on SQLite with threads and separate processes (`tests/integration/test_sync_leases.py`). PostgreSQL variants of the same tests run in CI only |
| Telemetry (OpenTelemetry), Celery/Redis jobs, S3 storage, OpenSearch, Debezium CDC | **Not implemented**: syncs run inside WebMind processes (scheduler, webhooks, CLI), coordinated by database leases. The config reserves the telemetry section but it does nothing. |
| Tenant identity providers (G1): per-tenant JWKS providers, issuer/audience → tenant binding, algorithm allowlists, bounded key cache with rotation, claim mapping, `webmind auth validate/verify`, doctor checks | Done; tested with real keys on SQLite and PostgreSQL (`tests/security/test_identity_federation.py`); shared-key path unchanged |
| Tenant-scoped governance (`security.tenants`): per-tenant roles and statements, deny-only cross-tenant baselines, mandatory tenant context, cross-tenant references rejected, `policy show/validate/simulate/diff/explain --tenant` | Done; tested on SQLite and PostgreSQL (`tests/security/test_tenant_governance.py`); G2 and model 1 unchanged without `security.tenants`. Tenant-scoped admin identity: not implemented |
| Governance engine v2 (`policy_model: 2`): statements, inherited roles, conditions, statement row/field scopes, query-time document rules, native ACL metadata, host authorization callback, `policy show/validate/simulate/diff` | Done; tested on SQLite and PostgreSQL (`tests/security/test_governance_v2.py`, `tests/integration/test_postgres.py`); model 1 decisions verified unchanged |
| ConfigService: one configuration authority; `webmind.d/` fragments, `!include`, `WEBMIND__` overrides, semantic checks, `webmind config show/validate/plan/apply`, read-only admin config API | Done; tested (`tests/unit/test_config_service.py`). **No hot reload:** applied changes need a restart |
| Configuration contract keys `version: 1` / `policy_model: 1` (absent = 1; unsupported or malformed values rejected; policy model 2 not implemented) | Done; tested on every loading path (`tests/unit/test_config_versioning.py`) |
| `webmind policy explain` (current policy model; documents and dataset fields) | Done; tested against the live API for every persona and target of the demo access matrix (`tests/security/test_policy_explain.py`) |
| Schema migrations (Alembic, `webmind migrate`, 0.1 adoption) | Done; tested on SQLite with a real 0.1 database (`tests/integration/test_migrations.py`); PostgreSQL migration tests run in CI only |
| PostgreSQL RLS, load testing, groundedness eval | **Not implemented** |
| Natural-language understanding without an LLM | Rule-based: covers common phrasing in English (dates, grouping, metrics, follow-ups); unusual phrasing needs an LLM planner |

Retrieval quality with the built-in hashing embedder is lexical; see
[evaluation.md](evaluation.md) for the measured baseline and its limits.
