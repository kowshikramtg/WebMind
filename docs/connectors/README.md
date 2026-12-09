# Integration platform: connectors

Status: Integration Platform v1, implemented 2026-12-05. Configuration reference:
[configuration.md § Sources](../configuration.md#sources).

## Concepts and ownership

| Concept | What it is | Where it lives |
| --- | --- | --- |
| **Connector type** | Code: a configuration model, a factory, declared capabilities, an optional whole-configuration check | `core/connector_registry.py` (built-ins) or a plugin's `webmind.connectors` entry point |
| **Source** (a configured connection) | One entry of `sources:`: an instance of a type with its own `id`, `tenant`, access rules, path rules and schedule | Configuration, owned by ConfigService |
| **Tenant** | The isolation boundary. Every source belongs to exactly one tenant (`tenant`, default `app.default_tenant`) | Configuration (G3) |
| **Resource** | One indexed item of a source, keyed by `(tenant, source id, uri)` | WebMind's index |
| **Sync job** | One run of one source, under the source's database lease (`sync:<tenant>:<source>`) | `sync_jobs` table |

**A connector retrieves and translates data. WebMind owns everything else:**

- Synchronization coordination: leases, heartbeats, fencing, job records, abandoned-job recovery, scheduling and webhooks.
- Deletion handling, ingestion (parsing, chunking, embedding, versions) and access metadata (`access_for`, path rules).
- Identity (G1) and authorization (G2/G3).

A connector never sees a principal, never writes to the index and has no write methods towards its source.

## The contract (`ingestion/connectors/base.py`)

```python
class SourceConnector(ABC):
    type: str
    async def discover(self) -> AsyncIterator[ResourceRef]        # list resources (uri, title, change_hint, ...)
    async def fetch(self, ref, previous) -> FetchResult            # ok | not_modified | gone | error
    async def confirm_missing(self, uri) -> bool                   # default False: never delete on doubt
    def resume(self, checkpoint: dict | None) -> None              # optional: incremental connectors
    def checkpoint(self) -> dict | None                            # optional: incremental connectors
    def diagnostics(self) -> dict | None                           # optional: credential-free progress, stored in the job's stats
    async def check(self) -> list[HealthCheck]                     # read-only health check
    async def aclose(self) -> None
```

### Engine semantics (identical for every type)

- **Deletion.** After a complete listing (`discovery_complete = True`), unseen resources are deleted. Otherwise each unseen resource is deleted only if `confirm_missing` says it is definitely gone. A failed or interrupted sync deletes nothing.
- **Change-tracked listings.** A connector that lists only changes sets `changes_only = True`. Unseen resources are then left alone; deletions wait for the connector's next full listing.
- **Errors.**
  - `fetch` returning `error`, or raising, keeps the resource's existing indexed content and records the error on the resource. The job ends `partial`, and the source's health becomes `degraded`.
  - `gone` is for definitive absence only.
- **Checkpoints.**
  - `resume()` receives the checkpoint of the **last fully successful** sync, or `None` to request a full run. `None` is passed on the first sync, after a configuration change of the source, for `index --rebuild` and for targeted syncs.
  - `checkpoint()` is stored with the job's fenced completion (`LeaseStore.finish_job`). It is stored only if the sync **succeeded** completely and still held its lease.
  - So a failed, partial, interrupted or superseded sync never advances the checkpoint. The next sync repeats from the previous one, and unchanged items are recognized cheaply through `change_hint`.
- **Retries.** There is no hidden retry loop. The next scheduled, webhook or manual sync is the retry, running from the last good checkpoint. A sync whose process died leaves an `abandoned` job, which is recovered before the next sync of any source.
- **Interruption.** Lease checks run between resources. A sync that loses its lease stops, records nothing and leaves the checkpoint unchanged.
- **Credentials.** Configuration models hold secrets as `SecretStr`. The engine passes every error through `redact(source, text)`, which removes secret fields, header values and URL passwords, before it reaches job records, resources, logs, the CLI or the API. Connectors should not put credentials in errors in the first place. Configuration errors never echo input values.

### Capabilities

Each type declares the following capabilities, shown by `webmind connectors types`:

- `deletions`: `full_listing`, `confirm` or `none`.
- `conditional_fetch`, `incremental`, `webhooks` and `network`.

Capabilities describe the type to operators. The engine's behaviour follows from what the connector does: `discovery_complete`, `changes_only` and `checkpoint()`.

## Built-in types

| Type | Lists | Change detection | Deletions | Notes |
| --- | --- | --- | --- | --- |
| `website` | Sitemap and links, same host, robots.txt | ETag / Last-Modified (HTTP 304) | Confirmed per URL (404/410) | SSRF-guarded client, validated redirects, no proxies; see configuration.md |
| `filesystem` | Glob patterns under `path`: PDF, DOCX, XLSX, PPTX, Markdown, TXT, HTML | mtime/size, then content hash | Full listing (never from an incomplete one); mass-deletion guard | No traversal or symlink/junction escapes (race-free open), pipes/devices never opened, hidden files skipped; see [File repository connector](files.md) |
| `database` | Rows of configured tables (keyset pagination) | Row hash; optional `updated` watermark | Full listing (incremental syncs defer them) | Read-only connection, no SQL text from configuration |
| `rest` | Records of configured JSON endpoints (page, offset, cursor or link pagination) | Record hash; optional `since_param` + `updated` watermark | Complete full listings only (incremental syncs defer them) | Guarded client, API-host-only requests, bounded retries; see [REST API connector](#rest-api-connector) |

### The database connector

- Each row of a configured table becomes one document `<table id>/<key>`, rendered as escaped HTML:
  - the `title` column, then `fields` as `name: value` lines, then the `content` columns as paragraphs;
  - optional `url` template for citations (`https://app/items/{id}`).
- **Governance per row:**
  - `labels` map a label to a column (`webmind:label:<key>`) for G2 conditions.
  - `acl_users` and `acl_groups` name columns holding a comma-separated list or an array. They become native ACLs that **narrow** access under policy model 2; under model 1 they are rejected.
  - An empty or NULL ACL value means no row-level restriction.
  - Row values are escaped, so a row cannot forge ACL or label metadata.
  - The source's `access`, `path_rules` (matched against `<table id>/<key>`), tenant and G2/G3 statements apply as for any source.
- **Safety:**
  - The connection is read-only: SQLite `mode=ro` plus `query_only`; PostgreSQL and MySQL `READ ONLY` sessions. Use a read-only role as well.
  - Tables and columns are reflected and checked, and queries are built from them. `where` filters are equality/IN with bound values only.
  - At most `max_rows` rows per table. A truncated listing confirms missing rows one by one instead of deleting.
  - `connect_timeout_seconds` bounds connection attempts.
- **Incremental sync** (`incremental.enabled`):
  - Every table needs an `updated` column holding a timestamp or a monotonic number.
  - A sync then reads rows with `updated >= checkpoint − lookback_seconds`; every `full_every`-th sync is a full one that reconciles deletions.
  - **Enable it only if `updated` is set on every insert and update.** `lookback_seconds` absorbs transactions that commit after rows with later timestamps.
  - If the column's values are not timestamps or numbers (e.g. SQLite `TEXT` columns), no checkpoint is recorded and every sync stays full. `connectors status` shows the mode of the last sync.
- **Database sources vs datasets.** A `database` *source* copies rows into the search index, for questions answered from text. A `dataset` is queried live through the analytics compiler, for numbers, charts and exports. The same table can be both.

## REST API connector

Connects an authenticated REST/JSON API through configuration only (no code, no provider-specific core logic).
Configuration reference: [configuration.md § REST API sources](../configuration.md#rest-api-sources). A runnable
example with a mock API: [`examples/rest-api/`](../../examples/rest-api/README.md).

### Layers and boundaries

| Layer | Module | Owns |
| --- | --- | --- |
| HTTP transport | `rest_transport.py` | The guarded client, authentication, retries and backoff, size/time limits, redirects, failure categories |
| Pagination | `rest_pagination.py` | Page/size, offset/limit, cursor and Link/URL strategies and their end conditions |
| Endpoint configuration and mapping | `rest.py` | Paths, parameters, JSON-pointer mapping of a record to a document, checkpoints |
| Synchronization | WebMind's engine (unchanged) | Leases, jobs, recovery, deletion, checkpoint storage, ingestion, identity and authorization |

An endpoint's `records` pointer selects the list in the response, `key` the unique id of a record, and `title`,
`content`, `fields`, `labels` and `updated` the values to use. **Only mapped values are indexed.** Everything else in a
response is ignored.

### Security model

- **One API host.**
  - Every request, redirect and pagination link must target the configured host and port; anything else is refused as `blocked` before any request is sent.
  - Redirects are followed manually (at most `max_redirects`, GET only), and https never downgrades to http.
  - **Credentials are attached per request, only after the URL is validated.** They can never be forwarded to another host.
- **Network policy.** Connections go through the crawler's address guard: they resolve, validate and pin the address, so DNS rebinding and mixed public/private answers are refused. Private, loopback and link-local targets need `allow_private_network` (or an `http(s)://localhost`/private-IP `base_url`). Proxy environment variables and unix sockets are ignored.
- **Not a proxy.**
  - URLs are built from configuration: `base_url` plus a validated plain `path`. Queries come only from declared `params` and the pagination strategy, never from a response (except a same-host pagination link).
  - Methods are `GET`, or `POST` only with `read_only_post: true` for query-style APIs.
  - Credential-like parameter names and `Authorization`/`Cookie`/`Host` headers are rejected: credentials belong in `auth`.
- **Authentication.**
  - Supported methods: `api_key` (header or query), `bearer`, `basic` and `oauth2_client_credentials`.
  - OAuth tokens live in memory only. The token endpoint must be the API's own origin or a host in `auth_hosts`, and the client secret goes only there.
  - A `401` on an OAuth token triggers one refresh, then fails as `auth`.
  - Secrets are `SecretStr`: masked in configuration output, redacted from errors, job records, status and logs. Request URLs are stripped of query strings before they reach logs (an API key in the query never appears there), and error messages contain only a category, status code and `host/path`.
- **Identity and governance.**
  - A response cannot select a tenant, source or URI prefix: resources are `<endpoint id>/<quoted key>` inside the source's tenant, and keys are quoted, so `../` stays inert.
  - Values are HTML-escaped, so a record cannot forge `webmind:*` metadata. `acl_users`/`acl_groups` pointers (policy model 2) can only **narrow** access.
  - Source `access`, `path_rules`, G1 identity and G2/G3 policy apply exactly as for any other source.

### Reliability and failure categories

Failures are bounded and categorized; the category prefixes every error (`[auth] ...`) and counts in the diagnostics.

| Category | Cause | Retried? |
| --- | --- | --- |
| `rate_limited` | HTTP 429 | Yes, honoring `Retry-After` (seconds or date) up to `retry.max_retry_after_seconds`; a longer value fails instead of sleeping. Safe for any method |
| `server_error` | 500, 502, 503, 504 (other 5xx: not retried) | GET only |
| `timeout`, `connection` | Deadline per attempt (`timeout_seconds`), DNS, refused, reset | GET only |
| `auth` | 401/403, or the token endpoint refused | No (OAuth: one token refresh) |
| `blocked` | Host, redirect, address or downgrade refused by policy | No |
| `invalid_response` | Not JSON, wrong content type, `records` is not a list | No |
| `limit_exceeded` | `max_response_bytes`, `max_requests`, `max_pages`/`max_records` (with `on_limit: fail`) | No |
| `pagination_loop` | Repeated cursor/link/page, or consecutive identical pages | No |
| `not_found`, `client_error` | 404, other 4xx | No |

Retries use exponential backoff with jitter (`retry.backoff_seconds`, capped by `retry.max_backoff_seconds`) and stop
after `retry.max_retries`. A sync also has a total `max_requests` budget, counting retries.

### Pagination

| `pagination.type` | Request parameters | The listing ends when |
| --- | --- | --- |
| `none` | none | the single response is read |
| `page` | `page_param` (from `start`), `size_param` | an empty page |
| `offset` | `offset_param`, `limit_param` | an empty page |
| `cursor` | `cursor_param`, taken from the `next_cursor` pointer of the previous response | the cursor is null, empty or absent |
| `link` | the next URL, from a `Link: <...>; rel="next"` header or a body pointer | there is no next link |

- **Extra end conditions** (explicit; never guessed): `has_more` (pointer to a boolean), `total` (pointer to a count) and, only if the API pages exactly, `stop_on_short_page`.
- **Loop guards:** a repeated cursor/link/page, or two identical consecutive pages (an API ignoring the page parameter), fails as `pagination_loop`. `max_pages` and `max_records` bound every listing.

### Synchronization semantics

- **Identity and duplicates.** URIs are `<endpoint id>/<key>` per source and tenant, so identical keys in two endpoints are two resources. If a listing returns a key twice, the first record wins and `duplicates` is counted in the diagnostics. Records without a usable key (missing, boolean, over 256 characters) are skipped and counted.
- **Updates.** Each record is hashed over its mapped content; unchanged records are not re-ingested, and changed ones create a new version.
- **Deletion.**
  - Only a **complete full listing**, where every endpoint ended on an explicit end condition, deletes unseen resources.
  - A failed, interrupted or truncated (`on_limit: truncate`) listing never deletes anything.
  - A full listing that returns **no records at all** for an endpoint that already has indexed resources is treated as incomplete (an outage or a revoked permission answering `200 []`) and deletes nothing, unless `allow_empty: true`.
- **Incremental sync** exists only where you declare reliable provider change tracking: `since_param` (the API's updated-since filter) plus an `updated` pointer, with `incremental.enabled`.
  - It reads records changed since `checkpoint − lookback_seconds`. The checkpoint is the highest `updated` value of the last fully successful sync.
  - Incremental syncs never delete. Every `full_every`-th sync is a full one that reconciles deletions.
  - Failed, partial and truncated syncs never advance the checkpoint, so the next sync repeats from the previous one. A configuration change discards it.
  - **If the API has no reliable change filter, leave `incremental` off.** Syncs are then full, which is always safe: unchanged records are recognized by hash.
- **Targeted syncs (webhooks).** `item_path` (for example `/articles/{key}`) enables `POST /v1/webhooks/{source_id}` with URIs: each record is re-read; a 404 deletes it. Without `item_path`, targeted syncs report an error and nothing is changed.

### Operations

```bash
webmind connectors add --from-file rest-source.yaml
webmind connectors test --id kb-api        # token fetch (OAuth), then page 1 of each endpoint: status, shape, auth
webmind sync --source kb-api
webmind connectors status --id kb-api      # health, mode, requests/retries, pages per endpoint, failures by category
```

`connectors status` and `GET /v1/sync/status` include the job's `diagnostics`: `requests`, `retries`, `rate_limit_waits`,
`waited_seconds`, `failures` (by category), `last_status`, per-endpoint `pages`, `records`, `duplicates`, `skipped`,
`stopped` (why paging ended) and, after a failure, `failed_at` (endpoint, page, category). They never contain
credentials, URLs with queries, or response bodies.

### Connecting a generic API (checklist)

1. Read the API's authentication, list endpoint(s), pagination style and change filter.
2. Write the source (see the example): `base_url`, `auth` with `${ENV}` references, and one `endpoints[]` entry per list endpoint with the JSON pointers for `key`, `title` and `content`.
3. `webmind connectors add --from-file ... --dry-run`, then add it. Run `connectors test` and read the per-endpoint result.
4. Run `webmind sync --source ...` and check `connectors status` (pages, duplicates, skipped records).
5. Decide the access model (`access`, `path_rules`, `labels`, optional `acl_*`) and verify it with `webmind policy explain`.
6. Enable `incremental` only if the API's updated-since filter is reliable; add `item_path` if you want webhooks.

## Lifecycle (CLI)

```bash
webmind connectors types                              # registered types and capabilities (plus plugins that failed to load)
webmind connectors add --from-file kb-source.yaml     # any type; validated with the whole configuration, then written atomically
webmind connectors add --id site --type website --url https://example.org     # shorthand for website/filesystem
webmind connectors validate [--id kb]                 # schema, type-specific and semantic checks
webmind connectors inspect --id kb [--json]           # type, tenant, capabilities, configuration with credentials masked
webmind connectors test [--id kb] [--json]            # read-only health check through the connector (also part of `doctor`)
webmind sync --source kb                              # or `index --source kb [--rebuild]`, the scheduler, or a webhook
webmind connectors status [--id kb] [--tenant T] [--json]   # health, last job and mode, last success, resources, errors
webmind connectors remove --id kb [--purge] [--dry-run]
```

- **`add` and `remove`** go through ConfigService: whole-set validation, atomic write and history under `.webmind/history/`.
  - They edit the file that defines `sources:`: the main file or a `webmind.d/` fragment.
  - A restart applies the change (there is no hot reload).
  - `add` warns when `password` or `webhook_secret` is a literal value instead of `${ENV}`.
- **`remove`** without `--purge` keeps the indexed content on disk, hidden from every retrieval path, so re-adding the source restores it.
  - `--purge` first deletes the source's indexed content (resources marked deleted, chunks and vectors removed) under the source's lease, so it cannot race a running sync. It then removes the configuration.
- **Health** (`connectors status`, `GET /v1/sync/status`, `GET /v1/admin/sync/status`):
  - `never_synced`, `ok`, `degraded` (a partial last sync, or resources whose last fetch failed: their previous content stays indexed) or `failing` (the last job failed or was abandoned).

## Writing a connector type

**Use the [Connector SDK](sdk.md)**: a versioned public API (`webmind.connector_sdk`), project scaffolding, contract tests,
packaging, compatibility checks and the trust boundary. This section shows the underlying mechanism that the SDK builds on
(the registry and the entry point); connectors written this way against internal modules keep working, load as
`unversioned`, and should move to the SDK.

A new type needs no change to WebMind's core: no union to extend and no dispatch to edit.

```python
# my_package/notion.py
from typing import Literal
from pydantic import SecretStr
from webmind.core.config import SourceBase, WebMindConfig
from webmind.core.connector_registry import ConnectorCapabilities, ConnectorType
from webmind.ingestion.connectors.base import FetchResult, HealthCheck, ResourceRef, SourceConnector


class NotionSourceConfig(SourceBase):  # id, tenant, access, path_rules, sync, webhook_secret come from SourceBase
    type: Literal["notion"]
    token: SecretStr  # secrets as SecretStr: masked everywhere, redacted from errors
    database_id: str


class NotionConnector(SourceConnector):
    type = "notion"

    @classmethod
    def from_config(cls, cfg: WebMindConfig, source: NotionSourceConfig) -> "NotionConnector":
        return cls(source, max_bytes=cfg.ingestion.max_document_bytes)

    async def discover(self):
        self.discovery_complete = False
        async for page in self.api.list_pages():
            yield ResourceRef(uri=page.id, title=page.title, change_hint=page.last_edited_time)
        self.discovery_complete = True  # only if the listing was complete

    async def fetch(self, ref, previous=None):
        if previous and previous.change_hint == ref.change_hint:
            return FetchResult(status="not_modified", uri=ref.uri)
        html = await self.api.render(ref.uri)  # read-only token!
        return FetchResult(
            status="ok",
            uri=ref.uri,
            content=html,
            content_type="text/html",
            change_hint=ref.change_hint,
            public_url=f"https://notion.so/{ref.uri}",
        )

    async def check(self):
        return [HealthCheck("api", await self.api.ping(), "token accepted")]


def connector_types():
    return [
        ConnectorType(
            "notion",
            "Notion pages",
            NotionSourceConfig,
            NotionConnector.from_config,
            ConnectorCapabilities(deletions="full_listing", conditional_fetch=True, network=True),
        )
    ]
```

```toml
# my_package/pyproject.toml
[project.entry-points."webmind.connectors"]
notion = "my_package.notion:connector_types"
```

Rules:

- **Deletion signals.**
  - Set `discovery_complete` only after a complete listing. If unsure, leave it `False`: the engine confirms each missing resource with `confirm_missing`.
  - Return `gone` only for definitive absence. Transient failures are `error`, which keeps the index.
- **Incremental listings.** Set `changes_only = True` only when your source's change tracking is reliable. Implement `resume`/`checkpoint`, and make periodic full listings so deletions are reconciled.
- **Scope and limits.** Enforce size limits and scope yourself. Never follow redirects off the configured host; a website-like connector should reuse `guarded_client`.
- **Access metadata.** To carry native access metadata, emit HTML with `<meta name="webmind:acl:users|groups">` and `<meta name="webmind:label:<key>">`, with escaped values. It can only narrow access.
- **Content types.** The parsers understand HTML, Markdown, text, PDF and DOCX.
- **Whole-configuration checks.** Use `check_config` on the `ConnectorType`, e.g. "this feature needs policy model 2".
- **Plugins.** A plugin cannot replace a built-in type. A plugin that fails to load is reported by `connectors types` and named in "unknown source type" errors; other types keep working.
- **Tests:** new, changed, deleted and unchanged resources; failures (`error`, exceptions mid-listing); truncated discovery; checkpoints (never advanced by failed syncs); credential masking; tenant isolation. `tests/integration/test_integration_platform.py` shows each against the built-ins and a test plugin.

Not built in (write them with the [SDK](sdk.md)): SaaS-specific and object-store (S3) types. Most REST-based SaaS integrations should need only a `rest` source configuration; anything else is written against this contract, as a built-in or a plugin.

## Connection lifecycle (CLI and admin API)

One source, start to finish. Every configuration change goes through ConfigService (whole-set validation, atomic
write, previous version kept under `.webmind/history`); credentials are never printed.

```bash
webmind connectors add --id wiki --type filesystem --path ./wiki --visibility restricted --roles member --sync
#   adds, runs the health check, and only if it passes synchronizes (use --check to stop after the check)
webmind connectors diagnose --id wiki     # health check + last sync + concrete fixes; exit 1 if unhealthy
webmind connectors sync --id wiki         # same engine as `webmind sync` (--full reprocesses everything)
webmind connectors status                 # health, last job, counts for every source
webmind connectors update --id wiki --interval 30 --pattern "**/*.docx"
webmind connectors remove --id wiki --purge
```

- `update` changes only the settings you name and refuses settings the connector type does not have. Making a source
  public needs `--confirm-public`. The tenant of an existing source cannot be changed (its index is stored under it):
  remove and re-add instead.
- Types with nested settings (REST, database) are added with `--from-file source.yaml`.
- `diagnose` explains failures: missing folder, permissions, rejected credentials, DNS/TLS/connection problems,
  robots.txt, missing parser (with the exact `pip install`), rate limits. Unrecognized failures are shown as-is, with
  no invented advice.

Admin API (header `X-WebMind-Admin-Key`): `GET /v1/admin/connectors` lists sources with health and counts;
`POST /v1/admin/connectors/{id}/diagnose` runs the health check; `POST /v1/admin/sync` and `GET /v1/admin/sync/status`
(existing) start and report synchronization.
