# Configuration reference

WebMind reads one YAML file (`webmind.yaml`, or `--config`, or `$WEBMIND_CONFIG`). It is
validated with typed Pydantic models: unknown keys are rejected and insecure settings fail
at startup. `${VAR}` and `${VAR:-default}` are replaced from the environment (and from a
`.env` next to the config file); an unset variable with no default is reported by name, and
an empty value counts as "not configured". Relative paths resolve against the config file's
directory.

## Configuration contract: `version` and `policy_model`

```yaml
version: 1          # configuration schema version
policy_model: 1     # access-policy semantics
```

| Key | Absent | Supported | Anything else |
| --- | --- | --- | --- |
| `version` | `1` | `1` (the current schema, unchanged since 0.1) | Rejected at load: the error names the value and the supported versions. A higher number means the file was written for a newer WebMind |
| `policy_model` | `1` | `1` (the 0.1 access-rule semantics) | Rejected: **policy model 2 is planned but not implemented**, and setting `policy_model: 2` is an error rather than an opt-in |

**Behaviour:**
- **Existing files load unchanged.** A file without the keys behaves exactly like one with `version: 1` and `policy_model: 1`. `webmind init` writes both explicitly.
- **Whole numbers only.** `1` and digit strings such as `"1"` are accepted, because `${VAR}` substitution produces text. `true`, `1.0`, `"v1"`, `null`, an explicit empty string `""`, lists and mappings are rejected; they are never coerced or silently replaced by the default.
- **Unset environment variables.** `version: ${VAR:-}` with `VAR` unset counts as "not configured", like every other key, so the default `1` applies.
- **Same rules everywhere.** The rules are part of the configuration model, so they apply identically to YAML files, `$WEBMIND_CONFIG`, environment substitution, the CLI, the Python SDK and `WebMindConfig(...)` in code.
- **Visible in `doctor`.** It reports the contract and whether each value was explicit or defaulted, for example `configuration contract: version 1 (explicit), policy model 1 (default)`.

| Section | Key options |
| --- | --- |
| `app` | `name`, `environment` (`development`/`staging`/`production`/`test`), `default_tenant` |
| `server` | `host`, `port`, `cors_origins`, `admin_api_key`, `rate_limit_per_minute` (0 = off), `max_query_chars`, `serve_widget` |
| `database` | `url` — `sqlite:///...` or `postgresql+psycopg://...` (metadata, keyword index, default vectors); `auto_migrate` (default `false`): apply pending schema migrations at start-up instead of refusing to start (see [deployment](deployment.md#database-schema-and-upgrades)) |
| `vector_store` | `provider`: `database` (exact search, small/medium sites) or `pgvector` (needs PostgreSQL) |
| `object_store` | `provider: local`, `path` (originals, normalized text, exports) |
| `llm` | `provider`: `none` / `ollama` / `openai` (any OpenAI-compatible endpoint) / `anthropic`; `model`, `base_url`, `api_key`, `max_tokens`, `timeout_seconds`, `use_for_planning`; Anthropic only: `effort`, `refusal_fallback` |
| `embeddings` | `provider`: `hashing` (built-in lexical baseline) / `ollama` / `openai` / `sentence_transformers`; `model`, `dimensions`, `batch_size` |
| `retrieval` | `hybrid_search`, `top_k`, `candidate_k`, `rrf_k`, `min_semantic_score`, `reranking.provider` (`none`/`cross_encoder`) |
| `ingestion` | `chunk_size`, `chunk_overlap`, `store_originals`, `max_document_bytes` |
| `retention` | `keep_versions`, `export_ttl_minutes`, `audit_days` |
| `synchronization` | `enabled`; `scheduler` (run periodic syncs inside the API process; safe on several replicas, one leader is elected); `lease_ttl_seconds` (default 120: a crashed sync frees its source after at most this long); `lease_wait_seconds` (default 600: how long webhook/admin/CLI syncs wait for a running sync of the same source); `max_runtime_seconds` (default 86400: the longest one source sync may run before it is stopped and recorded as failed). See [sync coordination](deployment.md#sync-coordination) |
| `security` | `authentication`, `roles`, `read_only_default` (must be `true`) |
| `orchestration` | `engine`: `native` or `langgraph`; `max_tool_calls`, `history_turns` |
| `telemetry` | off by default; nothing is ever sent to a WebMind-operated service |
| `sources` | list of `website` / `filesystem` sources (below) |
| `datasets` | list of structured datasets (below) |

## Configuration files, fragments and overrides (ConfigService)

`ConfigService` (`webmind.core.config_service`) is the single authority for configuration. It is used by:
- the CLI (including `serve` and `doctor`);
- the admin API;
- the Python SDK;
- the compatibility helpers `load_config` and `config_from_dict`.

`WebMindConfig(...)` in code applies the same model rules. A configuration is assembled in this order:

1. **Main file:** `--config`, else `$WEBMIND_CONFIG`, else `./webmind.yaml`. A `.env` next to it is loaded, and variables already set win.
2. **Fragments:** `webmind.d/*.yaml` next to the main file, merged in filename order. Fragments add keys, and nested sections merge. **A key defined in two files is an error that names both files**: one file owns each setting, so nothing is silently overridden.
3. **`!include <relative path or glob>`:** reads other `.yaml` files inside the configuration directory, for example `datasets: !include datasets/*.yaml`. A glob concatenates lists. Absolute paths, paths leaving the directory, non-YAML files and cycles are rejected.
4. **`${VAR}` / `${VAR:-default}` substitution.** As before, an empty result counts as "not configured".
5. **`WEBMIND__SECTION__KEY` environment overrides** (configuration files only). These are for container deployments and win over files. Only these scalar settings can be overridden; any other `WEBMIND__…` variable is an error, so a typo never passes silently:
   - `app.environment`, `app.default_tenant`;
   - `server.host`, `server.port`, `server.rate_limit_per_minute`;
   - `database.url`, `database.auto_migrate`, `vector_store.provider`;
   - `llm.provider`, `llm.model`, `llm.base_url`;
   - `embeddings.provider`, `embeddings.model`, `embeddings.base_url`;
   - `synchronization.scheduler`, `synchronization.lease_ttl_seconds`, `synchronization.lease_wait_seconds`.

   For example, `WEBMIND__SERVER__PORT=9090` overrides `server.port`.
6. **Schema validation and the `version`/`policy_model` contract,** then **semantic checks.** These warn about role names used in access rules or exemptions that no role defines; such a rule can never match.

A project without `webmind.d/`, `!include` or `WEBMIND__` variables loads exactly as in 0.1.

### Inspecting and changing configuration

```bash
webmind config show --origins            # effective configuration, sensitive values masked, and where each key came from
webmind config validate                  # schema + semantic checks of the whole file set
webmind config plan --with candidate.yaml                                  # what replacing webmind.yaml would change
webmind config plan --with server.yaml --target webmind.d/20-server.yaml   # ... or one fragment (new or existing)
webmind config apply --with candidate.yaml --yes                           # write it
```

**`plan`:**
- Validates the whole candidate set and lists every changed setting with what it needs: `restart` always; `reindex` for embedding and chunking changes (then run `webmind index --rebuild`); `sync` for source changes.
- Masks secrets, credential-like keys, source header values and passwords in URLs.

**`apply`:**
- Writes only with `--yes`.
- Validates first and refuses on errors or on conflicts between files.
- Writes atomically (temporary file, fsync, rename) and keeps the previous version under `.webmind/history/`.
- Only targets the main file or a `webmind.d/*.yaml` fragment.

`webmind connectors add` and `webmind connectors remove` use the same path ([connector lifecycle](connectors/README.md#lifecycle-cli)).

**Applied changes take effect when WebMind restarts. There is no hot reload in this version.**

## Providers

- **No LLM** (`provider: none`): answers are deterministic extracts of the retrieved passages,
  with citations. Everything else (navigation, analytics, charts, exports) works.
- **Ollama / OpenAI-compatible**: plain HTTP. The OpenAI adapter works with any server that
  implements `/chat/completions` (vLLM, LM Studio, llama.cpp, hosted providers) via `base_url`.
- **Anthropic**: `pip install "webmind[anthropic]"`, `model: claude-opus-5-5` (or any current
  Claude model id). Sampling parameters are not sent. Server-side refusal fallback is on by
  default (`refusal_fallback: none` to disable); `effort` sets `output_config.effort`.
- Embedding model identity is stored in the index. If you change it, WebMind warns and
  `webmind index --reembed` rebuilds vectors without re-fetching sources.
- The built-in `hashing` embedder is lexical. It matches word forms and phrases, not
  paraphrases. Configure a neural embedder for semantic search.

## Sources

```yaml
sources:
  - id: website              # unique; becomes the connector id
    type: website            # or: filesystem, database, or a plugin type (`webmind connectors types`)
    url: https://example.org
    tenant: default          # optional; defaults to app.default_tenant
    use_sitemap: true
    crawl: true
    max_pages: 500
    max_depth: 5
    include: []              # regexes; if set, a URL must match one
    exclude: []              # regexes
    respect_robots_txt: true
    request_delay_seconds: 0.2
    headers: {}              # sent only to this host, never to redirect targets elsewhere
    allow_private_network:   # unset: allowed only if `url` is localhost or a private IP; true for intranet hostnames
    access: { visibility: public }
    path_rules: []           # first match wins: { pattern: <regex>, access: {...} }
    sync: { interval_minutes: 60 }
    webhook_secret: ${HOOK_SECRET}
```

**Crawler network safety.**
- **Scope:** the crawler only ever requests the configured host. Redirects are validated hop by hop (same host, no https-to-http downgrade, at most 5).
- **Address policy:** every connection must go to a public IP address, unless `url` itself is `localhost` or a private IP literal, or `allow_private_network: true` is set. Set the flag for intranet hostnames such as `wiki.corp`.
- **Proxies:** HTTP(S) proxy environment variables are ignored by the crawler.

Removing a source from `sources:` hides its already-indexed content from every retrieval path immediately (after restart).
The data stays on disk, so re-adding the source restores it without a re-sync.

`filesystem` sources take `path`, `patterns` (globs; default html, md, txt, pdf; also docx, xlsx, pptx), `exclude`,
`base_url` (public URL for citation links), `follow_symlinks`, `allow_mass_deletion` and `document_metadata`
(`trust`, `narrow` or `ignore`: what an HTML file may declare about its own access). Hidden files and anything resolving
outside `path` are skipped. `ingestion.file_roots` (default empty: unrestricted) confines every filesystem source to
approved directories. Details, safety model and limits: [connectors/files.md](connectors/files.md).

### Database sources

These index table rows as documents. Architecture, safety and checkpoint semantics:
[connectors/README.md § The database connector](connectors/README.md#the-database-connector).

```yaml
sources:
  - id: kb
    type: database
    tenant: default
    connection: postgresql+psycopg://webmind_reader@db.internal:5432/support   # sqlite, postgresql, mysql
    password: ${KB_DB_PASSWORD}     # optional; injected only when connecting, masked everywhere
    connect_timeout_seconds: 10
    page_size: 500                  # rows per keyset page
    access: { visibility: restricted, roles: [employee] }
    path_rules:                     # matched against "<table id>/<key>"
      - { pattern: "^articles/", access: { visibility: public } }
    tables:
      - name: public.articles       # [schema.]table
        id: articles                # URI prefix (default: the table name)
        key: id                     # unique, non-null; one document per key
        title: title
        content: [summary, body]    # text columns forming the body
        fields: [team, status]      # shown as "name: value" lines
        url: https://support.example.com/articles/{id}   # citation link; {column} placeholders
        updated: updated_at         # timestamp or monotonic number column (needed for incremental)
        labels: { team: team }      # webmind:label:team (G2 conditions)
        acl_users: readers          # comma-separated or array column; narrows access (policy model 2 only)
        acl_groups: groups
        where: { status: published }  # equality / IN filters (bound values), e.g. {region: [eu, us]}
        max_rows: 50000
    incremental:
      enabled: false                # true only if `updated` is set on every insert and update
      lookback_seconds: 300
      full_every: 24                # every Nth sync is a full one (reconciles deleted rows)
    sync: { interval_minutes: 30 }
```

- Identifiers are validated, and the tables and columns must exist (checked by `webmind connectors test`).
- Rows outside `where` are not indexed: a row that leaves the filter is deleted at the next full sync.
- A change of the source's configuration discards its checkpoint, so the next sync is a full one.

### REST API sources

These index the records of JSON endpoints. Architecture, security model, failure categories and sync semantics:
[connectors/README.md § REST API connector](connectors/README.md#rest-api-connector); runnable example:
[`examples/rest-api/`](../examples/rest-api/README.md).

```yaml
sources:
  - id: kb-api
    type: rest
    tenant: default
    base_url: https://api.example.com/v2          # no credentials, no query; plain http only for local/private APIs
    allow_private_network:                        # unset: allowed only if base_url is localhost or a private IP
    auth:                                         # none (default) | api_key | bearer | basic | oauth2_client_credentials
      type: oauth2_client_credentials
      token_url: https://api.example.com/oauth/token    # the API's own origin, or a host listed in auth_hosts
      client_id: ${KB_CLIENT_ID}
      client_secret: ${KB_CLIENT_SECRET}
      scope: read
      client_auth: body                           # or: basic
    # bearer:   { type: bearer, token: ${KB_TOKEN} }
    # api_key:  { type: api_key, name: X-Api-Key, value: ${KB_KEY}, location: header }   # or location: query
    # basic:    { type: basic, username: svc, password: ${KB_PASSWORD} }
    auth_hosts: []                                # extra hosts allowed for the OAuth token endpoint only
    headers: { X-Client: webmind }                # static headers; treated as secret in output; no Authorization/Cookie/Host
    timeout_seconds: 30                           # deadline of one request attempt
    max_response_bytes: 5000000
    max_requests: 2000                            # per sync, retries included
    max_redirects: 3                              # same host only
    request_delay_seconds: 0                      # minimum spacing between requests
    retry: { max_retries: 3, backoff_seconds: 0.5, max_backoff_seconds: 30, max_retry_after_seconds: 60 }
    access: { visibility: restricted, roles: [employee] }
    endpoints:
      - id: articles                              # URI prefix: articles/<key>
        path: /articles                           # below base_url; plain path only
        method: GET                               # POST needs read_only_post: true (a read-only query)
        params: { status: published }             # fixed query parameters (no credentials)
        records: /data                            # JSON pointer to the list ('' = the response is the list)
        key: /id                                  # unique id of a record (string or integer)
        title: /title
        content: [/body, /summary]                # values forming the document text
        fields: { team: /team, status: /status }  # shown as "label: value"
        url: https://app.example.com/articles/{key}   # citations; {key} and {field label} placeholders
        updated: /updated_at                      # last-modified value (ISO 8601 or epoch)
        labels: { team: /team }                   # webmind:label:* for G2 conditions
        acl_users: /readers                       # optional: narrows access (policy model 2 only)
        acl_groups: /groups
        pagination:                               # none | page | offset | cursor | link
          type: cursor
          cursor_param: cursor
          next_cursor: /meta/next                 # pointer to the next cursor; null/absent ends the listing
          size_param: limit
          size: 100
          # has_more: /meta/has_more              # optional explicit end conditions (never guessed):
          # total: /meta/total
          # stop_on_short_page: false             # page/offset only, if the API pages exactly
        # page:   { type: page, page_param: page, size_param: per_page, size: 100, start: 1 }
        # offset: { type: offset, offset_param: offset, limit_param: limit, size: 100 }
        # link:   { type: link }                  # RFC 8288 Link header; or { type: link, source: body, next_url: /links/next }
        max_pages: 100
        max_records: 100000
        on_limit: fail                            # fail | truncate (index what was read; never deletes)
        allow_empty: false                        # true: an empty full listing may delete everything indexed
        since_param: updated_since                # the API's updated-since filter (incremental sync)
        since_format: iso                         # iso | epoch | epoch_ms | date
        item_path: /articles/{key}                # one record (targeted syncs and webhooks)
        item_records: ''                          # pointer to the record in an item response
    incremental:
      enabled: true                               # only if `since_param` + `updated` are reliable for this API
      lookback_seconds: 300
      full_every: 24
    sync: { interval_minutes: 30 }
```

- `${ENV}` references keep secrets out of the file: `webmind connectors add` warns about literal credentials, and
  `connectors inspect`, `config show`, errors, status and logs never show them.
- Pointers are JSON pointers relative to a record (`/author/name`, `/tags/0`); a missing value is empty text.
- `limit_exceeded`, `pagination_loop` and the other failure categories are described in the connector guide.

An **access rule** is `{visibility: public}` or `{visibility: restricted, roles: [...],
attributes: {key: value|[values]}}`. Restricted with no roles/attributes means "any signed-in
user of the tenant". A user needs one listed role and every listed attribute.

### Custom (plugin) source types

Source types beyond the built-ins come from installed connector packages
([Connector SDK](connectors/sdk.md)); their `sources[]` entries are validated by the package's own model. Plugins are
Python code running inside WebMind with its privileges (not sandboxed). The environment variable
`WEBMIND_CONNECTOR_PLUGINS` limits which installed plugins load: unset loads all, `none` loads none, and a
comma-separated list (`acme,helpdesk`) loads only the plugins with those entry-point names. Built-in types are never
affected. `webmind connector info` shows what is loaded, what was refused as incompatible and what the policy skipped.

## Datasets

See [INTEGRATION.md §3.2](../INTEGRATION.md#32-structured-data-datasets). Column flags:
`filterable` (default true), `groupable`, `aggregatable`; `values` lists known categories.
`row_filters` force `column == principal attribute` (missing attribute = no rows);
`date_window` clamps queries to dates held in principal attributes; `unless_roles` exempts roles.

**Publishing aggregates without a login.** Authorization has four independent layers; a request must
pass all of them:

1. *Capability* (`security.roles`): `analytics` allows aggregates and charts, `records:read` allows raw
   rows, `export` allows downloads. Give `public` only `analytics` to allow anonymous statistics.
2. *Dataset* (`datasets[].access`): `visibility: public` lets anyone with the capability use the dataset.
3. *Field* (`columns[].access`): a column with its own access rule can only be referenced (selected,
   filtered, grouped, aggregated, ordered, or used for a date range) by principals that rule admits.
   Naming a hidden field is denied and audited; hidden fields are silently left out of default
   projections and default chart metrics. Filtering on a hidden field is denied too, so it cannot be
   used to probe values.
4. *Row/date policy* (`row_filters`, `date_window`): `applies_to: all_queries` (default) always applies.
   `applies_to: protected_fields` applies only to raw-row queries and to queries that read a protected
   column, so aggregates over unprotected fields stay dataset-wide for everyone (staff never see less
   than the public view).

```yaml
security:
  roles:
    public: { capabilities: [chat, search, navigate, "documents:read", analytics] }   # no records:read, no export
datasets:
  - id: projects
    access: { visibility: public }
    columns:
      - { name: department, type: string, groupable: true }                           # public
      - { name: budget, type: number, aggregatable: true,
          access: { visibility: restricted, roles: [employee, admin] } }              # staff only
    row_filters:
      - { column: department, equals_attribute: department, unless_roles: [admin], applies_to: protected_fields }
```

The SQL that ran for each tool call (with literal values) is stored in the audit event's `details.sql`;
it is never returned to API clients.

## Security keys

```yaml
security:
  authentication:
    mode: host_application      # or public
    allow_anonymous: true
    anonymous_roles: [public]
    jwt: { algorithms: [HS256], secret: ..., issuer: ..., audience: ...,
           max_token_lifetime_seconds: 3600, leeway_seconds: 30,
           user_id_claim: sub, roles_claim: roles, tenant_claim: tenant, attributes_claim: attributes }
      # jwt.enabled: false switches the shared-key path off (tenant identity providers only, see below)
  roles:
    <name>: { capabilities: [...], inherits: [...] }
```

Capabilities: `chat`, `search`, `navigate`, `documents:read`, `records:read`, `analytics`,
`export`, `reports`, `sync:status`. HS* secrets must be ≥ 32 characters; mixing HS* and
RS*/ES* algorithms is rejected; RS*/ES* need `public_key` (PEM or file path, requires the
`rsa` extra).

### Policy model 2 (governance engine v2)

Enabled only with a top-level `policy_model: 2`. Under model 1 (the default) the keys below are a
**validation error**, never silently ignored. Ignoring a `deny` would widen access. See
[the governance model](product/GOVERNANCE_MODEL.md) for full semantics.

```yaml
policy_model: 2
security:
  roles:                         # as before; circular inheritance is rejected in model 2
    intern: { inherits: [employee] }
  policies:
    - id: no-handbook-for-interns          # unique; shown in explanations and the audit trail
      effect: deny                         # allow | deny (deny always wins; order is irrelevant)
      description: Interns do not read the staff handbook
      subjects: { roles: [intern], exact: true }   # roles include inheritors unless exact
                                           # also: users: [...], attributes: {department: [..]}, anonymous: true
      resources: { sources: [website], paths: ["^internal/"] }  # documents: sources/paths/labels
      except: { users: [ivy] }             # deny only; except.roles match assigned roles only (no inheritance)
    - id: own-department-projects
      effect: allow
      subjects: { roles: [employee] }
      conditions:                          # all must hold; a missing attribute never matches
        - { attribute: clearance, op: eq, value: high }       # ops: eq, in, prefix, exists; or label: <key>
      resources: { datasets: [projects] }  # datasets: datasets/columns
      rows:                                # optional row scope (datasets): all of `all`, one of `any`
        all: [ { column: department, op: eq, principal: department } ]
      expires: 2027-03-31                  # optional; users/expires require a reason
      reason: Temporary access for the Q1 audit
  host_authorization:                      # optional; can only narrow; every failure denies
    url: https://app.example.org/internal/webmind/authorize
    secret: ${HOST_AUTHZ_SECRET}           # >= 32 characters; signs every request (HMAC-SHA256)
    timeout_ms: 500
    batch_size: 100
    sources: [website]                     # documents of these sources need the host's agreement
    datasets: [projects]                   # and these datasets
```

**Model 2 versus model 1:**
- **Rules are read at request time.** Source, path-rule, dataset and field `access` rules are read from the *current* configuration on every request, not from the snapshot stored at indexing.
- **Inherited roles count in rules.** A role inheriting `employee` satisfies `roles: [employee]`.
- **Exemptions stay exact.** `unless_roles` exemptions from row filters and date windows still match assigned roles only, so inheriting an exempt role never lifts a restriction.
- **Statements add to the rules.**
  - A `deny` that applies denies.
  - Otherwise access needs a rule or an `allow`.
  - A field named by an `allow` statement becomes protected.
  - Row scopes form a union of allows (an allow without `rows` admits every row) minus every deny's rows. Existing `row_filters` and `date_window` still apply on top.
- **Native host ACLs.** Documents may declare `<meta name="webmind:acl:users|groups">`. The principal must then be listed (by user id, or by its `groups` attribute). `<meta name="webmind:label:KEY">` labels feed `resources.labels` and `label` conditions. Labels are as trustworthy as whoever can publish to the source; `webmind policy validate` warns about `allow` statements that depend on them.
- **`actions`** limit document and dataset-level statements to those capabilities. Field and row scopes apply to every action.

### Tenant-scoped governance (G3)

Adding `security.tenants` (policy model 2 only) turns on **tenant mode**: each tenant gets its own governance, and
no tenant ever uses another tenant's roles or statements.

```yaml
policy_model: 2
security:
  roles: { ... }                 # the shared namespace: used by every tenant that does not define its own roles
  policies:                      # in tenant mode: only explicit cross-tenant baselines, which may only deny
    - id: suspended-accounts-read-nothing
      effect: deny
      scope: all_tenants
      subjects: { attributes: { account: [suspended] } }
      resources: { sources: [website, partner_docs] }
  tenants:
    default:                     # no `roles`: this tenant uses security.roles
      policies: [ ... ]          # statements that apply only to this tenant's principals and resources
    partner:
      roles:                     # replaces (never merges with) security.roles for this tenant
        employee: { capabilities: [search, documents:read] }   # independent of default's `employee`
        editor:   { inherits: [employee], capabilities: [records:read, analytics] }
      policies: [ ... ]
sources:
  - { id: partner_docs, tenant: partner, ... }   # resources still belong to a tenant through `tenant:`
```

**Semantics:**
- **Roles:**
  - A token's roles resolve only in its own tenant's namespace: that tenant's `roles` if it defines them, else `security.roles`.
  - The same role name in two tenants means two independent roles. `policy validate` reports names defined with different capabilities.
  - Inheritance never crosses namespaces; an `inherits` naming another tenant's role is rejected, and cycles are rejected per namespace.
- **Statements:**
  - A tenant's `policies` apply only to its own principals and resources; they may name only its own sources, datasets and roles.
  - **Global statements are never implicit.** In tenant mode, a statement in `security.policies` without `scope: all_tenants` is a validation error. `scope: all_tenants` statements apply in every tenant and **may only deny**; a cross-tenant allow is rejected.
- **Rules:** source, path-rule, dataset, field, `row_filters` and `date_window` rules on a tenant's resources may name only roles of that tenant's namespace.
- **Tenant context (fail closed):**
  - Every token must carry the tenant claim (`jwt.tenant_claim`, default `tenant`), naming a tenant the configuration knows: `app.default_tenant`, a tenant of a source or dataset, or a key of `security.tenants`.
  - A missing, malformed or unknown tenant is rejected with 401; it never falls back to the default tenant.
  - Anonymous visitors belong to `app.default_tenant`, and `anonymous_roles` must exist in its namespace.
  - Request parameters and document metadata never select a tenant.
- **Datasets:** another tenant's dataset answers "unknown dataset", exactly like one that does not exist.
- **Not in tenant mode:** without `security.tenants`, policy model 2 behaves exactly as in G2, and nothing changes for policy model 1.

**Adopting tenant scopes from a G2 configuration:**
1. Move each statement from `security.policies` to `security.tenants.<tenant>.policies`, keeping its id. Keep cross-tenant denies in `security.policies` with `scope: all_tenants`.
2. Optionally, give tenants their own `roles`.
3. Make sure every token carries the tenant claim.
4. Preview the change with `webmind policy diff --against new.yaml --personas personas.yaml`; adopting without other changes reports no decision changes.
5. Restart.

No migration and no re-index are needed; the schema is unchanged.

**Rolling back:** restore the previous `security.policies` and remove `security.tenants`, then restart. Rolling back to policy model 1 also needs `policy_model: 1`.

`examples/basic-website/governance-tenants.yaml` is a complete fragment.

### Tenant identity providers (G1)

Each tenant can trust its own identity providers. WebMind verifies their tokens with the provider's JWKS keys and
maps only the claims you list into the canonical principal. It stays the authorization authority: a provider supplies
roles and attributes, and the tenant's rules and statements decide. This needs policy model 2 with tenant governance
(`security.tenants`), `authentication.mode: host_application`, and the `rsa` extra (`pip install 'webmind[rsa]'`).
Architecture, claim rules, rotation and migration are in [the identity guide](security/IDENTITY.md).

```yaml
security:
  authentication:
    mode: host_application
    jwt: { enabled: true, algorithms: [HS256], secret: ${WEBMIND_JWT_SECRET} }  # shared key; enabled: false removes it
  tenants:
    lumen:
      identity:
        allow_shared_secret: true            # migration window: also accept shared-key tokens for this tenant
        providers:
          - id: lumen-entra                  # unique across all tenants
            issuer: https://login.microsoftonline.com/00000000-0000-0000-0000-000000000000/v2.0   # exact `iss`
            audiences: [api://webmind-lumen] # accepted `aud`; (issuer, audience) pairs are unique across providers
            algorithms: [RS256]              # explicit allowlist: RS256/384/512, PS256/384/512, ES256/384/512
            jwks_url: https://login.microsoftonline.com/00000000-0000-0000-0000-000000000000/discovery/v2.0/keys
            # jwks_file: keys/lumen.json     # or pinned keys from a file (exactly one of the two)
            # jwks_hosts: [keys.example.org] # extra hosts jwks_url may use besides the issuer's host
            jwks_cache_seconds: 900          # 60..86400; expired keys are refetched before use, never reused
            jwks_refresh_min_seconds: 60     # unknown `kid` refetches at most this often
            jwks_timeout_ms: 2000
            require_kid: true
            leeway_seconds: 30               # clock skew for exp/nbf/iat
            max_token_lifetime_seconds: 3600
            claims:
              subject: oid                   # claim name, or a JSON pointer such as /realm_access/roles
              roles: roles
              role_map: { Lumen.Staff: employee, Lumen.Manager: manager }   # only these become roles
              email: preferred_username      # informational
              name: name                     # informational
              attributes: { department: extension_department }            # the only trusted ABAC attributes
    partner:
      roles: { employee: { capabilities: [search, documents:read] } }
      identity:
        providers:
          - id: partner-keycloak
            issuer: https://sso.partner.example/realms/partner
            audiences: [webmind]
            algorithms: [RS256, ES256]
            jwks_url: https://sso.partner.example/realms/partner/protocol/openid-connect/certs
            claims:
              subject: sub
              tenant: org                    # optional cross-check: must equal "partner"
              roles: /realm_access/roles
              role_map: { partner-staff: employee }
              groups: groups                 # becomes the `groups` attribute (conditions, native ACL)
              attributes: { department: /attributes/department }
              required: [tenant, roles]      # mapped claims that must be present
```

**Rules:**
- **Tenant binding:** a token's tenant is the tenant that declares the provider matched by its issuer and audience. A mapped tenant claim can only confirm it.
- **No fallback:** tokens of a provider's issuer are never checked with another provider's keys or the shared key.
- **Unmapped claims are ignored.** Malformed mapped claims, duplicate claim names and nested attribute values reject the token.
- **Shared-key tokens:** tenants with providers accept them only with `allow_shared_secret: true`. Tenants without providers keep the 0.1 shared-key behaviour.
- **Rejected at load:**
  - http JWKS outside loopback, and any http JWKS in production;
  - private, link-local or reserved JWKS addresses, and JWKS hosts other than the issuer's (unless listed);
  - HS*/`none` algorithms;
  - an `(issuer, audience)` pair used by two providers;
  - a shared-key issuer equal to a provider issuer;
  - `role_map` targets outside the tenant's roles, and providers when `mode` is not `host_application`.
- **Commands:** `webmind auth validate [--tenant] [--fetch]`, `webmind auth verify --token-file FILE|-`, `webmind doctor`.


