# WebMind: Current State (audit baseline)

Audit date: 2026-12-02 · Commit audited: `ec1e3f3` (`main`, identical to `origin/main`, clean working tree) · Version `0.1.0`

This document records what exists and what was *observed to work*. Documentation and README claims were not
accepted as evidence; each status below is backed by a code path, a test, or a command executed during this audit.

## Classification key

| Status | Meaning |
| --- | --- |
| **Verified** | Code path traced and exercised by a passing automated test or a command run during this audit (or in CI on this commit) |
| **Implemented-unverified** | Code exists and is reachable, but nothing exercises it against a real dependency (mock-only or no test) |
| **Partial** | Works, but with a material limitation that matters for the stated product goal |
| **Planned** | Referenced in config/docs, no functioning implementation |
| **Missing** | Not present |
| **Unclear** | Evidence insufficient either way |

## 1. Repository facts

| Item | Evidence |
| --- | --- |
| History | 12 commits (`0ec5492` … `ec1e3f3`), milestone-structured (M0–M7, then security, frontend, demo, docs). Single author. |
| Remote | Public GitHub repository; `main` in sync with `origin/main` |
| CI | GitHub Actions: 2 runs ever, both **success**. Run on `ec1e3f3`: 10/10 jobs green: lint, test (Ubuntu 3.10/3.11/3.12/3.13, Windows 3.12), postgres (pgvector service), react-sdk (build + bundle-freshness + tests), docker (build + smoke), dependency-audit (pip-audit) |
| Python source | ≈7,040 non-blank lines in `src/webmind` (largest: `intelligence/` 2,485; `ingestion/` 1,180) |
| Tests | ≈1,740 non-blank lines, 157 collected Python tests; 35 JS tests |
| Frontend | ≈2,190 lines TS/TSX/CSS in `sdk/react/src`; generated widget bundle `src/webmind/api/static/webmind-widget.js` (~78 KB, committed, CI-checked for staleness) |
| Python client | `sdk/python` (`webmind-client`), ≈150 lines |
| TODO/FIXME markers | None in `src`, `sdk/react/src`, `sdk/python` |
| Stray file | `hello.md` at repo root ("Hello, this is an open-source project."), a leftover from the initial commit |

## 2. Quality gate results (executed 2026-12-02, local, Windows, Python 3.12)

| Check | Result |
| --- | --- |
| `pytest -q` | **156 passed, 1 skipped** (skip: `tests/integration/test_postgres.py`, `WEBMIND_TEST_POSTGRES_URL` unset; that test passes in CI) |
| `pytest -m security` | **51 passed** |
| `ruff check` / `ruff format --check` | Clean (74 files) |
| `npm test` (sdk/react) | **35/35 pass** |
| `tsc --noEmit` | Clean |
| `npm audit --omit=dev` | 0 vulnerabilities (React SDK has zero runtime dependencies; `react` is a peer) |
| Type checking (mypy/pyright) | **Not configured**; 7 `type: ignore` in `src` |
| Coverage measurement | **Not configured** (`coverage`/`pytest-cov` absent); no coverage figure exists |
| `uv build` (both Python packages) | Succeeds: `webmind-0.1.0-py3-none-any.whl` (142.9 KB, 50 files, widget included), sdist 130 KB; `webmind_client-0.1.0` wheel 4.2 KB |
| `npm pack --dry-run` | `@webmind/react@0.1.0`, 27 files, 33.4 kB |

Test distribution: security 45 (3 files) · unit 74 · integration 38 · retrieval 2. Provider tests use
`httpx.MockTransport` or a fake SDK client; **no test calls a real LLM or embedding service**.

## 3. Capability inventory

### 3.1 Core and configuration

| Capability | Status | Evidence |
| --- | --- | --- |
| Typed YAML config, `extra=forbid`, `${ENV:-default}` substitution, secrets as `SecretStr` | Verified | `core/config.py`; `tests/unit/test_config.py` (11), `test_shipped_configs.py` (5), README YAML validated by `test_readme.py` |
| `telemetry` config section | **Planned** (no-op) | `TelemetryConfig` is read only by `doctor` (`cli/main.py:318`) |
| `retention.audit_days` | **Planned** (no-op) | Declared in `RetentionConfig`; `AuditLog.purge()` (`security/audit.py:61`) has **no caller** |
| `retention.keep_versions`, `export_ttl_minutes` | Verified | `ingestion/sync.py:_apply_retention`, `exports.purge_expired` (runs on each export create) |
| Schema migrations | **Missing** at audit time; *implemented 2026-12-03 (P1-1, uncommitted)* | `storage/database.py:75` uses `Base.metadata.create_all`; no Alembic, no schema version |

### 3.2 Providers

| Capability | Status | Evidence |
| --- | --- | --- |
| `llm.provider: none` (extractive answers) | Verified | `test_providers.py::test_none_provider_means_extractive`, demo scenarios |
| Ollama LLM | Verified (live, earlier session, `llama3.2`); mock-tested in suite | `providers/llm.py:OllamaProvider` |
| OpenAI-compatible LLM | Implemented-unverified (mock only) | `test_openai_compatible_generate_stream_and_errors` |
| Anthropic LLM | Implemented-unverified (fake SDK client, request shape only) | `test_anthropic_request_shape` |
| Provider retries/backoff | **Missing** | No retry logic in `providers/` (grep: no `retry`/`backoff`) |
| Hashing embeddings (512-d lexical) | Verified | default; retrieval eval passes on it |
| Ollama / OpenAI embeddings | Implemented-unverified (mock) | `test_remote_embedders` |
| sentence-transformers embeddings, cross-encoder reranker | Implemented-unverified (no test) | `providers/embeddings.py:192` `CrossEncoderReranker` |
| Injecting custom provider instances | Partial | `WebMindRuntime(cfg, llm=…, embedder=…, reranker=…)` works in-process only; config `provider:` values are a closed `if/elif` set (`llm.py:311+`, `embeddings.py:209+`); no plugin entry points |

### 3.3 Ingestion and data lifecycle

| Capability | Status | Evidence |
| --- | --- | --- |
| Website crawler (sitemaps, robots.txt, noindex, include/exclude, max pages/bytes, ETag/Last-Modified) | Verified | `connectors/website.py`; `test_website_connector.py` (in-memory site); live demo |
| Website redirect handling | **Partial: defective** | Off-site redirects are followed before rejection; see SECURITY_REVIEW S1 (reproduced) |
| Filesystem connector with root-escape protection | Verified | `connectors/filesystem.py:26-55` |
| Other connectors (DB rows for RAG, S3, SharePoint, Confluence, Google Drive, Notion, Git) | **Missing** | `build_connector` (`sync.py:68`) supports exactly two types; source config is a closed union |
| Third-party connector extension | **Missing** | No registry/entry-point; adding one requires editing WebMind |
| Parsers: HTML, Markdown, text, PDF | Verified | `ingestion/parsers.py`; `test_ingestion.py` |
| DOCX parser | Implemented-unverified | `parse_docx`, no test |
| CSV/XLSX/PPTX/JSON document ingestion | Missing | `SUPPORTED_EXTENSIONS` (`parsers.py:65`) |
| Chunking | Verified, Partial | Character-based with overlap, section/heading-aware (`chunking.py`); not token-aware |
| Incremental sync (new/changed/unchanged/deleted), versioning, CAS (zstd), embedding cache | Verified (SQLite) | `ingestion/sync.py`; `test_object_store.py`, demo scenarios |
| Deletion propagation | Verified | `_mark_deleted` removes chunks + vectors (`sync.py:284-294`); errors never delete content (`sync.py:274`) |
| Webhook-triggered targeted sync (HMAC-signed) | Verified | `api/app.py:378`; host-scope check in `WebsiteConnector.fetch` |
| In-process periodic scheduler | Partial | `api/app.py:_scheduler`; runs in every API process; **no lock** prevents concurrent syncs of one source (`runtime.sync`, `SyncEngine.sync_source`). *Fixed 2026-12-03 (P0-2): database leases and leader election* |
| Object storage | Partial | `LocalObjectStore` only (`storage/object_store.py:42`); S3-compatible: Missing |

### 3.4 Retrieval and generation

| Capability | Status | Evidence |
| --- | --- | --- |
| Permission pre-filter before retrieval | Verified | `retrieval.py:accessible_resource_ids`; `tests/security/test_data_boundaries.py` |
| Hybrid retrieval (vector + FTS5/BM25 or Postgres FTS, RRF fusion, heading boost) | Verified (SQLite local, PostgreSQL in CI) | `retrieval.py:62-150`; `test_postgres.py::test_pgvector_runtime_end_to_end` |
| Database vector store | Partial | Brute-force cosine over a per-tenant in-memory matrix (`storage/search.py:173-215`) |
| pgvector with HNSW index | Verified (CI) | `storage/search.py:267` |
| Reranking | Implemented-unverified | Optional cross-encoder; never exercised |
| Grounded generation, citation enforcement/renumbering, uncited flagging | Verified | `rag.py:89-135`; unit + demo tests |
| Prompt-injection posture | Partial | System prompt marks sources as untrusted (`rag.py:24`); real protection is architectural: tools enforce permissions regardless of model output |
| Context budget | Partial | `top_k` chunks of bounded size; no token counting per provider |
| Conversation memory (questions only + last structured query; owner-scoped) | Verified | `orchestrator.py:7-120` |
| Retrieval evaluation harness (Recall/Precision/MRR/nDCG/latency) | Verified | `evaluation.py`, `webmind eval`; `test_retrieval_quality.py` asserts Recall@5 ≥ 0.9, MRR ≥ 0.75 on **15 author-written cases** |
| Answer groundedness/faithfulness evaluation | Missing | |

### 3.5 Structured analytics

| Capability | Status | Evidence |
| --- | --- | --- |
| Semantic-layer compiler (no model-written SQL), read-only connections, timeouts, row caps | Verified | `analytics.py`; `PRAGMA query_only`, `statement_timeout`, `MAX_EXECUTION_TIME` |
| Row filters, date windows, column-level access, `applies_to` scoping | Verified | `tests/security/test_public_analytics.py` (14); live 32-case HTTP matrix (earlier session) |
| Charts, comparisons, correlation, histograms, time buckets | Verified (SQLite; quarter bucketing on PostgreSQL in CI) | |
| MySQL datasets | Implemented-unverified | |
| Rule-based NL planner (no LLM) + LLM planner | Verified (rules); LLM planner with scripted stand-in | `test_planner.py` (22) |
| Native + LangGraph engines | Verified | `test_orchestration_engines.py` parametrized on both |

### 3.6 Security and governance

| Capability | Status | Evidence |
| --- | --- | --- |
| Host-application JWT (HS*), required `exp`/`iat`/subject, max lifetime, future-`iat` rejection, invalid → 401 (never anonymous) | Verified | `security/identity.py`; `test_identity_policy.py` |
| RS*/ES* JWT via PEM | Implemented-unverified | Code path exists; **no test uses an asymmetric key** |
| JWKS / OIDC discovery / key rotation (`kid`) | Missing | |
| RBAC capabilities, ABAC attributes, path-rule ACLs, tenant isolation | Verified | `security/policy.py`; 51 security tests |
| Audit log (allow/deny, admin, webhook) | Verified | `security/audit.py` |
| Audit retention | Planned (no-op), see 3.1 | |
| Rate limiting | Partial | In-process sliding window keyed by user or client IP (`api/app.py:83`) |
| CORS allow-list, security headers, constant-time admin key, webhook HMAC | Verified | `api/app.py:140-200, 378-405` |

### 3.7 Interfaces and SDKs

| Capability | Status | Evidence |
| --- | --- | --- |
| REST API (chat, SSE stream, search, analytics, exports, resources, sync status, admin, webhooks, `/v1/me`, health/ready) | Verified | `api/app.py`; integration tests |
| Script widget (Shadow DOM, no `innerHTML`/`eval`, SSE + fallback, exports) | Verified | `widget.test.mjs`; headless Chrome checks (earlier session) |
| `@webmind/react` | Partial | Built, typechecked, server-rendered in tests; **never hydrated or interacted with in a browser** |
| `webmind-client` (sync + async, token helper) | Verified | `test_python_client.py` |
| In-process Python SDK (`webmind.WebMind`) | Verified | README test + demo |
| CLI: `init serve doctor index sync connectors token ask eval` | Verified | `test_readme.py` parses all README commands; clean-venv run (earlier session) |
| Typed Python package (`py.typed`) | Missing | not in either wheel |

### 3.8 Operations

| Capability | Status | Evidence |
| --- | --- | --- |
| `/v1/health`, `/v1/health/ready` (DB, FTS, reindex flag, LLM) | Verified | `api/app.py:208-226` |
| Structured/JSON logs, request IDs | Missing | stdlib `logging.getLogger` only |
| Metrics endpoint | Missing | `QueryMetric` rows are written (`orchestrator.py:335`) but never read or exposed; they grow without bound |
| OpenTelemetry tracing | Planned (no-op) | |
| Docker image (non-root, HEALTHCHECK), Compose, systemd unit | Verified (CI build + smoke) | `Dockerfile`, `docker-compose.yml`, `deployments/native/webmind.service`; not built locally (no Docker, by constraint) |
| Horizontal scaling | Partial | Limiter, vector cache and scheduler are per-process; correctness under N replicas not designed or tested |
| Backup/restore guidance | Missing | |

## 4. Packaging and distribution state

| Item | State |
| --- | --- |
| `webmind` on PyPI | Name returns 404 (no project registered); appears available, not reserved |
| `webmind-client` on PyPI | 404, appears available |
| `@webmind/react` on npm | Package 404, **but an npm account/org named `webmind` exists** (`/-/org/webmind/package` → 200; a control name → 404). Publishing under `@webmind` requires owning that scope. |
| Version source | `src/webmind/version.py` (static `0.1.0`); no CHANGELOG, no tags, no release workflow, no trusted-publishing config |
| sdist hygiene | `include = ["README.md", …]` matches every README in the tree: the sdist ships `deployments/docker/content/README.md`, `docs/*/README.md`, `examples/local-llm/README.md`, etc. Harmless but untidy |
| Python lockfile | None (only `sdk/react/package-lock.json`) |
| Install path today | From a git checkout (`pip install -e .`, `pip install ./sdk/python`, `npm install ./sdk/react` after build). README states packages are not yet published. |

## 5. Overall maturity

WebMind 0.1.0 is a **well-tested single-node alpha**. Its security boundary (identity → policy → tool registry →
read-only semantic SQL) is the most mature part and is enforced in code, not prompts. Its weakest parts are the
ones that matter for adoption at scale: data-source breadth, extensibility without forking, schema evolution,
multi-process operation, observability, and distribution. `docs/status.md` already describes most of this honestly;
this audit found three items it does not mention (redirect SSRF/header leak, no-op audit retention, unbounded
`QueryMetric`/conversation growth) and one distribution blocker (`@webmind` npm scope).
