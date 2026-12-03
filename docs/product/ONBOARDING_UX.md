# WebMind: Onboarding UX

Status: design · 2026-12-02 · Related: [INTEGRATION_CONTRACT](INTEGRATION_CONTRACT.md), [GOVERNANCE_MODEL](GOVERNANCE_MODEL.md)

## 1. Principle: one configuration engine, many front doors

```
 webmind init (TTY wizard) ─┐
 setup UI (localhost)  ─────┤        ┌──────────────── ConfigService ────────────────┐
 Admin API  ────────────────┼──────► │ load → validate → resolve refs → check → plan │ ─► apply ─► reload
 hand-edited YAML + env  ───┘        │  (schema)  (semantic) (secrets) (connect) (diff) │   (atomic)  (hot / restart)
                                     └──────────────────────────────────────────────────┘
```

- Every front door produces **the same artifact**: `webmind.yaml` (plus optional `webmind.d/*.yaml` fragments and `policies/*.yaml`) and a `.env` / secret references.
- Every front door calls the same `ConfigService` stages:
  - Schema validation: today's Pydantic models.
  - Semantic validation:
    - references resolve (roles, sources, columns, issuers);
    - policy lint;
    - embedding dimension matches the existing index;
    - row-filter columns exist.
  - Secret resolution, without ever echoing values.
  - Optional live checks.
  - A **plan**: a human-readable diff, including the policy diff and "requires re-index" flags.
  - An atomic **apply**: write a temp file, fsync, rename, and keep the previous revision in `.webmind/history/`.
- **The UI never holds state that YAML cannot express.** A GitOps user and a UI user can work on the same deployment. The UI writes only managed fragments (`webmind.d/10-connections.yaml`, `webmind.d/20-assistant.yaml`) and never rewrites the hand-written `webmind.yaml`. Fragments merge deterministically by filename. Conflicting keys are a validation error that names both files.

> **Implementation status (C1, 2026-12-03):** the `ConfigService` stages load, fragments, `!include`, `WEBMIND__` overrides, schema and semantic validation, plan and atomic apply with history are implemented (`webmind config …`, read-only `/v1/admin/config*`). Policy lint, secret providers and live connection checks belong to G4, C2 and C3. **Hot reload is not implemented yet (C1b):** every applied change currently needs a restart, and `plan` reports that.

**Reload semantics:**

| Change | Applied by |
| --- | --- |
| Policies, roles, claim mapping, assistant branding/behavior | Hot reload (bundle swap) |
| New source, dataset or connection | Hot reload + sync scheduled |
| LLM provider/model | Hot reload (new provider instance; in-flight requests finish on the old one) |
| Embedding model/dimension, chunking | Plan shows **re-index required**; apply marks `needs_reindex` (already exists) and `webmind sync --rebuild` runs explicitly |
| Database URL, vector backend, server host/port | Plan says **restart required** |

## 2. Setup flows

### 2.1 Configuration-as-code (always available)
```
pip install webmind
webmind init                 # interactive in a TTY; --non-interactive with flags/env for CI
webmind doctor               # schema + semantic + connectivity checks
webmind plan                 # what would change vs. the running/last-applied config
webmind index && webmind serve
```

### 2.2 Guided TTY wizard (`webmind init`)
- The wizard is a plain prompt sequence, needing no extra dependency.
- Every answer has a flag equivalent, and the wizard prints the non-interactive command at the end (`webmind init --llm ollama --model llama3.2 --source website=https://… --auth oidc --issuer …`). This lets a guided first run be reproduced in CI.

### 2.3 Setup UI (later phase; optional)
- **Start:** `webmind serve --setup` binds **127.0.0.1 only**. It prints a one-time setup URL with a random token (like Jupyter). The token expires after first use plus 30 minutes, or when setup completes.
- **Remote servers:** the documented path is an SSH tunnel. There is no remote setup mode without an admin identity (an OIDC admin role or the admin key).
- **Scope:** it covers the same steps as the wizard. It calls the Admin API only, and it is bundled as static assets in the wheel.

## 3. Steps, fields and validation

Each step lists its fields (**R** = required), validation, and the failure states the user must see. Messages are
actionable: what failed, why, and what to do next.

### Step 1: Project and environment
| Field | Notes | Validation |
| --- | --- | --- |
| Name **R** | Display name | 1–80 chars |
| Environment **R** | `development` / `production` | `production` turns several warnings into errors: no audience, demo secrets, `0.0.0.0` with no CORS list, SQLite with `scheduler` on multiple workers |
| Data directory | default `./data` | Writable; free space reported |

### Step 2: AI provider and models (Connection Hub)
| Field | Notes | Validation / live check |
| --- | --- | --- |
| LLM provider **R** | `none` (extractive), `ollama`, `openai` (any OpenAI-compatible endpoint), `anthropic`, plugin types | Known type or installed plugin |
| Endpoint URL | Prefilled: `http://localhost:11434` for Ollama | URL syntax; reachable; TLS valid (unless explicitly `insecure_tls` in development) |
| Credential | Secret reference (`${ENV}` / `secret://…`), never a literal in YAML | Exists and is non-empty; never echoed |
| Model **R** (unless `none`) | Pick-list from the provider's model listing when available (Ollama `/api/tags`, OpenAI `/models`) | Model exists; a 1-token test generation succeeds; reports latency |
| Use for planning | Default off for small local models | Warning when the model is under ~7B and planning is enabled |
| Embeddings provider + model **R** | `hashing` default (offline baseline), `ollama`, `openai`, plugin | Test embedding; dimension recorded; **mismatch with the existing index → plan says re-index required** |

**Failure states for this step:**

| Failure | Message and next step |
| --- | --- |
| Ollama not running | "Nothing is listening on localhost:11434. Start Ollama or choose `none` to continue without an LLM" |
| Model not pulled | "Model `llama3.2` is not available on this Ollama. Run `ollama pull llama3.2`." WebMind never downloads models itself |
| 401/403 from the provider | "The key was rejected by <host>". The key is never shown |
| Timeout | Shows the measured latency and the configured timeout, and offers to raise the timeout |
| Org/region policy blocks the model | Shows the provider's error code verbatim (sanitized) |

### Step 3: Data sources (Connection Hub)
| Source type | Fields | Live checks |
| --- | --- | --- |
| Website | URL **R**, include/exclude patterns, max pages, request delay, auth headers (secret refs), `allow_private_network` | robots.txt fetched; a sample of 5 URLs discovered; off-site redirect and private-address policy explained (audit S1) |
| Files | Path **R**, patterns, base URL for links | Path exists, readable; file count by type; unsupported types listed |
| Database | Connection (secret ref) **R**, mode: `index` and/or `analytics`, table/query, column mapping (title/body/url/updated_at), access mapping | Connects. **Read-only check without writing:** privilege catalog inspection (PostgreSQL `has_table_privilege`/`has_schema_privilege`, MySQL `SHOW GRANTS`, SQLite opened read-only). Write privileges → warning in development, error in production. WebMind never probes by attempting writes (DDL auto-commits on some engines). Columns discovered; row-count estimate; watermark column type valid |
| HTTP/JSON | Base URL **R**, auth (secret ref), pagination style, record path, field mapping, watermark | One page fetched; mapping preview of 3 records; address policy applied |
| Plugin | Plugin-declared fields (from its config model) | Plugin's own `test()` |

Every source step ends with **"Who may see this source?"** This is a required choice:
- **Public**: anyone, including anonymous visitors.
- **All signed-in users.**
- **Specific roles or attributes.**
- **Use the source's own permissions** (only for connectors that support native ACLs; see the governance model, §8).

There is no default that silently publishes. In development the wizard pre-selects "All signed-in users", never "Public".

### Step 4: Storage and vector backend
| Field | Options | Validation |
| --- | --- | --- |
| Metadata database | SQLite (default) / PostgreSQL URL | Connect; migration state (`up to date` / `N pending` / `newer than this WebMind`) |
| Vector store | `database` (default) / `pgvector` / plugin | pgvector extension present; index type; **sizing hint:** the database store is recommended under ~50k chunks |
| Object store | local path (default) / S3-compatible (extra) | Write–read–delete probe object |

### Step 5: Authentication (existing app identity)
| Mode | Fields | Live checks |
| --- | --- | --- |
| Public only | Anonymous roles | — |
| App-signed JWT (HS*) | Secret ref **R** (≥ 32 chars), issuer, audience | Mint a sample token and verify a round trip |
| App-signed JWT (RS*/ES*) | Public key (PEM or path) **R**, issuer, audience | Key parses; algorithm matches the key type |
| OIDC / JWKS | Issuer URL **R**, audience **R** in production, JWKS URL (auto from discovery), allowed algorithms | Discovery document fetched; JWKS fetched; key ids listed; **paste a real token** (optional) to see the decoded claims (signature verified, claims displayed but never stored) |
| Claim mapping | Claim paths for user id, tenant, roles/groups, attributes; group → role map | Sample token mapped to a Principal: "this token becomes roles [sde_2], department engineering/payments" |
| Tenants (multi-tenant) | Tenant id, bound issuers/audiences | Issuer overlap across tenants is an error |

**Failure states for this step:**

| Failure | What the user sees |
| --- | --- |
| Clock skew | The token's `iat` is in the future; shows the skew |
| Wrong audience | Expected vs. received |
| Unknown `kid` | JWKS refreshed; the key is still missing |
| Groups claim absent | Common with Entra ID group overage. A hint links to the docs |
| Token lifetime above maximum | Shows the configured maximum |

### Step 6: Organization and access (Access Studio)
1. **Attribute schema.** Declare the attributes your tokens carry (department, team, projects, campus), and optionally their allowed values.
2. **Roles.** Create customer roles with inheritance; WebMind proposes none. Templates are available on request only (e.g. "public site + staff", "university", "engineering org"), are clearly labeled examples, and are fully editable.
3. **Policies.** Choose per source (from Step 3), per dataset (allow, rows by attribute, protected fields), and add grants or exceptions.
4. **Validate.** Lint runs, and the persona simulator shows a matrix of personas × sources/datasets/fields before apply.

**Failure states:** unknown role or column references (error), a deny that shadows every allow (warning), a public dataset with unprotected columns that look sensitive by name or type (warning, e.g. `salary`, `email`, `ssn`, `dob`), and grants without a reason (error).

### Step 7: Assistant behavior and branding
| Field | Notes |
| --- | --- |
| Title, subtitle, accent, theme, position, suggestions | Same names as widget attributes / React props (single source of truth) |
| Tools enabled | `search`, `navigate`, `records`, `analytics`, `export`, `reports` (still gated by capabilities) |
| Answer style | Citation requirement (always on), answer length, language |
| Client exports | `aggregates` (default) / `all` / `off` |
| Sign-in URL | For the anonymous "Sign in" link |

### Step 8: Integrate and deploy (Integration Hub)
- **`webmind integrate <target>`** prints a snippet generated from the live configuration. Targets: `widget`, `react`, `python`, `rest`, `token:fastapi`, `token:express`, `token:django`, `token:nextjs`, `oidc-passthrough`.
- **`webmind integrate --check <url>`** fetches the host page and verifies that the widget tag, viewport meta, CORS origin and token endpoint all line up. It reports each mismatch.
- **Deployment:** the step emits `deployments/` assets on request: systemd unit, Compose file, reverse-proxy snippet with trusted proxy headers. Docker is never required.

## 4. Doctor and status output (shared format)

```
webmind doctor
  ✓ config        schema valid · 3 sources · 2 datasets · policy v2 (hash 7c1e…)
  ✓ database      sqlite ./data/webmind.db · schema up to date
  ✓ llm           ollama llama3.2 · 1.8s test generation
  ! embeddings    hashing (lexical baseline) · consider nomic-embed-text for production
  ✓ identity      OIDC https://login.acme.example · 2 keys · audience set
  ✗ source docs   database: connection succeeded but the role can write (expected read-only)
  ! policy        2 warnings: 'projects' is public and exposes 'owner_email' without a field rule
exit code 1 (errors present)
```

Exit codes: `0` ok · `1` errors · `2` warnings only, with `--strict`. The JSON output (`--json`) is the same data the setup UI renders.

## 5. Secrets handling in onboarding

- **References only.** YAML holds `${ENV_VAR}` or `secret://<provider>/<name>`. The built-in providers are `env` and `file` (a mounted file); others (Vault, cloud KMS) come as plugins. A literal value that looks like a key (high entropy, a known prefix) is a **validation error** in production.
- **Write-only through the interfaces.** The wizard and UI write secrets to `.env` (mode 0600 where the OS supports it) or call the secret plugin. APIs accept secret values on write and return only `{set: true, fingerprint: "…last4"}`. Values never appear in plans, diffs, logs, audit details or `doctor --json`.
- **Connection tests run server-side.** The browser never sees a credential or calls a data source directly.
