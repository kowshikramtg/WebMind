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
| `filesystem` | Glob patterns under `path` | mtime/size | Full listing | No symlink escapes, hidden files skipped |
| `database` | Rows of configured tables (keyset pagination) | Row hash; optional `updated` watermark | Full listing (incremental syncs defer them) | Read-only connection, no SQL text from configuration |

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

Not yet built-in: REST/HTTP-JSON, SaaS and object-store (S3) types. They are meant to be written against this contract, as built-ins or plugins.
