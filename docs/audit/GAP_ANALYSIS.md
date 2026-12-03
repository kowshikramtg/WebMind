# WebMind: Gap Analysis

Audit date: 2026-12-02 · Commit `ec1e3f3` · Baseline: [CURRENT_STATE.md](CURRENT_STATE.md)

The product north star is integration-first, self-hostable assistant infrastructure. Developers should be able to
install SDKs, bring their own LLMs, data sources, databases, storage, identity and policies, and embed an assistant
**without cloning or modifying WebMind**. The north star covers public sites, dynamic data platforms, enterprise
and university systems, and multi-tenant environments, all usable local-first.

Each gap is measured against that statement. "Fact" lines are verified; "Assessment" lines are judgement.

## 1. Summary matrix

| Area | Vision requirement | Today | Gap size |
| --- | --- | --- | --- |
| Distribution | `pip install webmind`, `npm install @webmind/react` | Git checkout only; npm scope likely owned by someone else | **Blocking** |
| Extensibility | Bring your own connector/provider without forking | Closed `if/elif` sets; in-process injection of LLM/embedder only | **Large** |
| Data sources | Websites, files, databases, enterprise systems | Website + filesystem (RAG); SQL datasets (analytics only) | **Large** |
| Identity | Plug into enterprise/university SSO, multi-tenant | One HS256 secret, host-app JWT | Medium |
| Schema evolution | Upgrade without data loss | `create_all`, no migrations | **Blocking for 0.2+** |
| Multi-process operation | Run >1 replica safely | Per-process limiter, cache and scheduler; no sync lease | Medium–Large |
| Observability | Operate it in production | Health checks + plain logs | Medium |
| Retrieval quality | Useful answers on real content | Lexical hashing default; tiny eval; no token-aware chunking | Medium |
| Privacy/compliance | Data minimization, retention, erasure | Partially; audit retention no-op; no erasure | Medium |
| Frontend | Drop-in widget + React | Solid widget; React not browser-tested; no other frameworks needed (widget covers them) | Small |
| Local-first | Run on a laptop with no services | **Met**: SQLite + hashing + no-LLM mode works offline | None |

## 2. Functional gaps

### F1. Not installable from package registries (blocking)
- **Fact:** wheels build and pass a clean-venv run, but nothing is published.
- **Fact:** `@webmind/react` cannot be published unless the maintainer controls the npm `webmind` org/user, which already exists.
- **Fact:** the PyPI names `webmind` and `webmind-client` currently return 404.
- **Assessment:** the README's install path ("from a checkout") contradicts the north star. Every other gap matters less until this one is closed.

### F2. Connector breadth and connector SDK (large)
- **Fact:** RAG ingestion supports `website` and `filesystem` only (`ingestion/sync.py:68`). Source config is a closed Pydantic union with `extra=forbid`, so a third-party type is rejected at config load.
- **Fact:** SQL datasets exist, but only for analytics. Database rows (product catalog, course listings, knowledge-base tables) cannot be indexed for semantic Q&A.
- **Missing** connectors that the target audiences actually need:
  - A **database-rows source** (SQL query → documents, incremental by `updated_at`).
  - **S3/compatible object storage**.
  - A **generic HTTP/JSON API source** (dynamic data platforms).
  - **Git repositories** (docs sites).
  - Enterprise systems (SharePoint, Confluence, Google Drive, Notion) — these are best left to plugins.
- **Fact:** CSV, XLSX, PPTX and JSON documents are not parsed for retrieval.

### F3. Provider extensibility (large)
- **Fact:** LLM providers `none|ollama|openai|anthropic` and embedding providers `hashing|ollama|openai|sentence_transformers` are hard-coded (`providers/llm.py:311+`, `providers/embeddings.py:209+`).
- **Fact:** `WebMindRuntime(..., llm=..., embedder=..., reranker=...)` accepts instances, but only for in-process Python embedding. The server (`webmind serve`) has no way to load a custom provider.
- **Assessment:** "OpenAI-compatible" already covers vLLM, LM Studio, llama.cpp server, Together, Groq and Azure-style gateways. So the practical gap is a registry (entry points) rather than more built-in providers.

### F4. Multi-tenancy is policy-complete but operationally incomplete (medium)
- **Fact:** tenant isolation is enforced on every query path and tested, including on PostgreSQL.
- **Gaps:**
  - Per-tenant signing keys and issuer binding (SECURITY S4).
  - Per-tenant admin (S11).
  - Per-tenant quotas and rate limits.
  - Per-tenant configuration: sources and datasets are global YAML, assigned to a tenant per source, so onboarding a tenant means editing config and restarting.
- **Assessment:** this is adequate for "one organization, several departments", but not for SaaS-style multi-tenancy.

### F5. Identity integration (medium)
- **Fact:** host-application JWT with HS* is verified; RS*/ES* is untested; there is no JWKS/OIDC support.
- **Assessment:** universities and enterprises already run OIDC (Entra ID, Okta, Keycloak, Shibboleth via OIDC bridges). JWKS support would let the host app forward the user's existing ID/access token, which removes the need for a token-minting endpoint and is the single largest integration-friction reducer for authenticated deployments.

### F6. Administration surface (medium)

> *2026-12-03:* `webmind policy explain` now exists, for the CLI and the current policy model (product roadmap G0). The admin API endpoint, simulate, who-can-access and diff are still open (product G4).
- **Fact:** there is no admin UI. Policies, datasets and sources are YAML; the admin API covers sync, re-embed, audit and sync status.
- **Missing:**
  - Config reload without restart.
  - A "what can user X see?" explain endpoint, important for operators debugging denials.
  - Audit search by user, time range or action.
- **Assessment:** a full UI is optional, but a policy **explain/simulate** endpoint and CLI (`webmind policy explain --user …`) is high value and low cost.

### F7. Retrieval and answer quality (medium)
- **Fact:** the default embedder is a lexical hashing embedder. The 15-case evaluation set is author-written for a 6-page demo site.
- **Fact:** chunking is character-based, and no token budget is computed per model context window.
- **Fact:** the cross-encoder reranker and sentence-transformers paths are untested.
- **Missing:**
  - Groundedness/faithfulness evaluation.
  - An evaluation set that reflects realistic sites.
  - Query rewriting for follow-ups in the RAG path (the analytics path has follow-up handling).
  - Answer caching.
- **Assessment:** this is fine for a demo. For adoption, the docs must steer users to a real embedding model (Ollama `nomic-embed-text` or similar) and publish measured numbers for it.

### F8. Data lifecycle and privacy (medium)
- Covered in SECURITY S3:
  - Audit retention is a no-op.
  - Conversations and query metrics grow forever.
  - There is no per-user erasure.
  - There is no documented data inventory.

## 3. Architectural gaps

| ID | Gap | Fact | Consequence |
| --- | --- | --- | --- |
| A1 | No schema migrations | `Base.metadata.create_all` only | Any model change after 0.1 strands existing databases or requires re-indexing; users cannot upgrade safely |
| A2 | Vector search scales linearly | Database store loads all tenant vectors into memory and brute-forces cosine (`storage/search.py:173-215`) | ~100k chunks × 512-d float32 ≈ 200 MB per tenant per process; latency grows linearly. pgvector exists as the scaling path but is optional |
| A3 | Permission pre-filter is O(resources) per query | `accessible_resource_ids` loads every active resource row and evaluates policy in Python, then binds the list into `IN (…)` | Latency grows with corpus; SQLite's bound-parameter limit (32,766 on modern builds) is a hard ceiling, after which queries fail. Fix: push simple ACL forms (public / role list / tenant) into SQL; keep Python evaluation for complex ABAC |
| A4 | Process-local state | Rate limiter, vector matrix cache, scheduler, background task set | Multi-replica deployments get N× limits, duplicate syncs (S5), cache incoherence (generation counter mitigates staleness) |
| A5 | No job abstraction | Syncs run as `asyncio` tasks inside the API process | Long crawls compete with request serving; a restart loses in-flight jobs (the job row stays `running` forever: no reaper) |
| A6 | No provider resilience | No retries, backoff, circuit breaking or fallback provider in `providers/` | Transient LLM/embedding errors become user-visible failures; Ollama stalls (observed earlier) surface as timeouts |
| A7 | Closed extension points | See F2/F3 | Every integration request becomes a core change; the maintenance burden lands on the core team |
| A8 | Generated widget committed in-tree | `webmind-widget.js` regenerated by `npm run build`, freshness enforced in CI | Works, but every UI change produces a 78 KB diff. Acceptable; revisit when release automation exists |

## 4. Developer-experience gaps

| Gap | Evidence | Impact |
| --- | --- | --- |
| No `py.typed` | Not in either wheel | SDK users get no type checking of `webmind`/`webmind_client` APIs |
| No mypy/pyright in CI; no coverage | `pyproject.toml`, CI | Contract regressions in public APIs are caught only by behavior tests |
| No API stability or versioning policy | No CHANGELOG, no deprecation policy, `/v1` prefix exists | Integrators cannot judge upgrade risk |
| No OpenAPI-generated clients or published schema file | FastAPI serves `/openapi.json` at runtime only | Non-Python/JS integrators hand-write clients |
| Error contract is ad hoc | `{"detail": …}` with mixed specificity | Clients cannot branch on machine-readable error codes |
| React SDK never exercised in a browser | SSR tests only | Hydration/interaction regressions would ship unnoticed |
| Stray `hello.md`; sdist includes unrelated READMEs | repo root; hatch `include` | Polish |

## 5. Overlooked areas

1. **Upgrades:** nothing describes how a 0.1 database becomes a 0.2 database (A1).
2. **Backups and restore:** SQLite file + CAS directory + export store are not documented as a unit. There is no `webmind backup` command.
3. **Crawl etiquette at scale:** `robots.txt` is honored and there is a request delay. But there is no crawl-delay parsing, no 429/`Retry-After` handling, and no per-host concurrency budget. The redirect defect (S1) sits in this same code.
4. **Accessibility:** the widget has keyboard and ARIA work, but no automated accessibility check (axe) runs.
5. **Internationalization:** the rule-based planner is English-only (documented). UI strings are hard-coded English with no locale hook.
6. **Cost controls:** there are no per-tenant or per-user token budgets for paid LLM providers.
7. **Operator explainability:** denials are audited, but there is no endpoint that answers "why was this denied?" (F6).

## 6. Unnecessary complexity and lock-in check

- **Vendor lock-in:** low. Every external dependency (LLM, embeddings, Postgres, LangGraph, Anthropic SDK) is optional. The no-LLM, SQLite, hashing path runs fully offline. This is a genuine strength and should be protected.
- **LangGraph engine:** duplicates the native engine's behavior, and its tests are parametrized on both. It adds maintenance cost for limited user value today.
  - Recommendation: keep it as an optional extra, but don't expand it until a user need appears.
- **Hand-written XLSX/ZIP writer** (frontend): it avoids a dependency, is tested, and is cross-checked with openpyxl. Acceptable.
- **Three surfaces over one UI core** (widget, React, generated bundle): this is the right trade-off. One core and one stylesheet prevent drift.
- **Not over-built:** Redis, Celery, Kafka, OpenSearch and Kubernetes are correctly absent. Docker is optional. Keep it that way: add shared-state backends only behind interfaces whose default stays in-process/database.
