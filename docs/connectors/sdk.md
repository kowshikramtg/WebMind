# Connector SDK

Build, test, package and distribute your own WebMind connector as a **separate Python package**, without changing
WebMind. You write the part that is specific to your data source (listing and reading it); WebMind keeps everything
that must not vary: tenants, source boundaries, identity and authorization, synchronization (leases, jobs, recovery,
deletion handling, checkpoints) and ingestion (parsing, chunking, embeddings, versions).

- Public API: `webmind.connector_sdk` (SDK API version **1.0**). Depend on nothing else of WebMind.
- Concepts (type, source, sync job) and the built-in connectors: [README](README.md).
- A complete external connector: [`examples/connector-sdk/helpdesk`](../../examples/connector-sdk/helpdesk/README.md).

> **Trust boundary, in one sentence.** A connector is Python code that runs **inside the WebMind process with its
> full privileges and is not sandboxed**; installing one is a decision to trust its author. WebMind checks what it can
> (compatibility, metadata, everything a connector returns), not what the code *does*. See
> [Security and trust](#security-and-trust).

## Quick start

```bash
pip install webmind
webmind connector new acme --description "Acme docs"      # a runnable project in ./webmind-connector-acme
cd webmind-connector-acme
pip install -e ".[test]"                                  # installs it through the entry point
pytest                                                    # contract tests against a local test provider
webmind connector check .                                 # metadata, configuration model, compatibility
webmind connector info                                    # `acme` is listed with its version and SDK API
webmind connector package .                               # a wheel in ./dist (pip install it anywhere)
```

Use it like any built-in type:

```yaml
sources:
  - id: docs
    type: acme                      # your connector type
    base_url: https://api.acme.example/v1
    token: ${ACME_TOKEN}
    access: {visibility: restricted, roles: [employee]}
```

```bash
webmind connectors add --from-file source.yaml && webmind connectors test --id docs && webmind sync --source docs
```

## Developer commands

| Command | Purpose |
| --- | --- |
| `webmind connector new NAME [--dir D] [--description T]` | Generate a runnable project (refuses to overwrite) |
| `webmind connector check TARGET` | Validate metadata, configuration model and compatibility. `TARGET`: a project directory, `module:callable`, or an installed type |
| `webmind connector test TARGET --source FILE` | Run the contract tests against a live or test provider described by a source file (`${ENV}` references allowed) |
| `webmind connector package DIR [--out D] [--no-isolation]` | Check, then build a wheel (`pip wheel`; refuses an incompatible or unversioned connector) |
| `webmind connector info [--json]` | SDK API and WebMind versions, every connector type with version, `sdk_api`, compatibility and origin, plugins that failed to load or were skipped; exit 1 if a plugin failed |
| `webmind connectors types` | Operators' view of the same registry |

Building a wheel uses pip's build isolation, which downloads the build backend (`hatchling`) unless it is installed
(`--no-isolation`). The rest of the tooling works offline.

## Project structure

```text
webmind-connector-acme/
  pyproject.toml                  # name, version, dependency on webmind, the entry point
  src/webmind_acme/
    __init__.py                   # exports connector_types
    connector.py                  # configuration model, connector class, connector_types()
  tests/
    provider.py                   # a stdlib test provider (the API your connector talks to) with failure injection
    test_contract.py              # the SDK contract suite + your own tests
```

The only link to WebMind is the entry point (the group `webmind.connectors`) and the import of `webmind.connector_sdk`:

```toml
[project.entry-points."webmind.connectors"]
acme = "webmind_acme:connector_types"
```

## Writing the connector

```python
from typing import Literal
from webmind.connector_sdk import (
    Connector,
    ConnectorCapabilities,
    ConnectorConfig,
    JsonApi,
    ResourceRef,
    SecretStr,
    connector_type,
    fetched,
    missing,
    render_document,
)


class AcmeConfig(ConnectorConfig):  # adds: id, tenant, access, path_rules, sync, webhook_secret
    type: Literal["acme"]
    base_url: str
    token: SecretStr  # masked in every output, redacted from errors


class AcmeConnector(Connector):
    def __init__(self, config, context):
        super().__init__(config, context)
        self.api = JsonApi(config.base_url, headers={"Authorization": f"Bearer {config.token.get_secret_value()}"})

    async def discover(self):
        self.discovery_complete = False
        async for page in pages(self.api):
            for doc in page:
                yield ResourceRef(uri=doc["id"], title=doc["title"], change_hint=doc["rev"])
        self.discovery_complete = True  # only after a COMPLETE listing

    async def fetch(self, ref, previous=None):
        doc = await self.api.get(f"/docs/{ref.uri}")
        return fetched(ref, render_document(doc["title"], content=[doc["text"]]))

    async def aclose(self):
        await self.api.aclose()


def connector_types():
    return [
        connector_type(
            "acme",
            description="Acme docs",
            config=AcmeConfig,
            connector=AcmeConnector,
            sdk_api="1.0",
            version="0.1.0",
            capabilities=ConnectorCapabilities(deletions="full_listing", network=True),
        )
    ]
```

### The lifecycle

One connector instance serves one sync (or one health check). The engine calls, in order:
`prepare(previous)` → `resume(checkpoint)` → `discover()` (or, for a targeted/webhook sync, only `fetch()` per URI)
→ `fetch(ref, previous)` per resource → `checkpoint()` → `diagnostics()` → `aclose()`.

| Method | You implement | Contract |
| --- | --- | --- |
| `discover()` | required | Async generator of `ResourceRef(uri, title, change_hint, etag, last_modified)`. URI: unique within the source, 1–2048 characters, no control characters, stable across syncs (it is the resource's identity). Set `discovery_complete = True` **only after a complete listing**; `changes_only = True` for an incremental listing |
| `fetch(ref, previous)` | required | Return `fetched(...)`, `unchanged(ref)` (nothing changed since `previous`), `missing(ref)` (**definitively** gone) or `failed(ref, message)` (could not read now: the index keeps its version). Never return `missing` for a timeout, an auth error or any failure |
| `confirm_missing(uri)` | optional | Default: `fetch` says gone. Used for unseen resources when the listing is not complete. Must be `False` for a resource that exists |
| `resume(checkpoint)` / `checkpoint()` | for incremental | See [Checkpoints](#full-and-incremental-synchronization-and-checkpoints) |
| `check()` | recommended | Read-only health check returning `HealthCheck(name, ok, detail)` items; must report, not raise. Used by `connectors test`, `doctor` and the status API |
| `diagnostics()` | recommended | A small JSON-serializable dict (requests, pages, retries, counts, failure details) stored with the job and shown by `connectors status`. No credentials |
| `aclose()` | if you hold resources | Release connections. Safe to call twice |

`Connector` gives you `self.config` (your validated source), `self.context` (`max_document_bytes`, `policy_model`)
and `self.redact(text)`.

### Configuration

Your model extends `ConnectorConfig`. Rules the platform relies on:

- `type: Literal["name"]` identifies the type. Unknown fields are rejected (inherited); misspelled settings fail loudly.
- **Credentials are `SecretStr`.** They are masked in `config show`, `connectors inspect`, errors, status and logs. The contract suite fails a connector whose credential would appear in the model's output.
- `id`, `tenant`, `access`, `path_rules` and `sync` are **inherited and owned by the operator**. A provider can never set them.
- Validate everything cross-field in `check_config(source, context)` (for example, "`acl: true` needs `context.policy_model >= 2`"); raise `ValueError`.
- Make risky or broad behaviour opt-in with a safe default (private networks off, scope explicit, incremental off).

### Resources and documents

A resource is identified by `(tenant, source id, uri)`; WebMind assigns the tenant and the source, never the connector.
Produce documents the parsers understand (HTML, Markdown, plain text, PDF, DOCX). For structured records use
`render_document(title, fields=..., content=..., labels=..., acl_users=..., acl_groups=...)`: every value is
HTML-escaped, so provider data cannot inject markup or access metadata.

- **Access metadata** (`acl_users`, `acl_groups`, policy model 2) can only **narrow** who may read the resource, on top of the source's `access` and `path_rules`. `labels` feed G2 conditions. Emit them only from fields **the operator mapped**, never from arbitrary provider data.
- `public_url` (http/https only) becomes the citation link.
- Treat every provider value as untrusted: validate ids before putting them in paths (`^[A-Za-z0-9._-]+$`), cap sizes, skip what you cannot address safely.

### Capabilities (optional features are explicit)

`ConnectorCapabilities` declares what the engine may rely on. Everything defaults to off.

| Field | Default | Promise (checked by the contract suite) |
| --- | --- | --- |
| `deletions` | `"confirm"` | `"full_listing"`: a complete `discover()` sets `discovery_complete`, so unlisted resources are deleted. `"confirm"`: each unlisted resource is confirmed missing individually. `"none"`: the source cannot tell; nothing is deleted |
| `conditional_fetch` | `False` | `fetch(ref, previous)` returns `unchanged` when `previous` matches the current state |
| `incremental` | `False` | The connector can list "changed since" reliably and keeps checkpoints |
| `webhooks` | `False` | `fetch()` works for a bare `ResourceRef(uri=...)` without `discover()` (targeted syncs, `POST /v1/webhooks/{source_id}`) |
| `network` | `False` | Talks to remote systems (health checks may be slow) |

### Full and incremental synchronization, and checkpoints

- A **full** listing sets `discovery_complete = True` at the end; unlisted resources are then deleted. Never set it after a failure, a truncated listing or an empty answer you cannot trust: raise instead.
- An **incremental** listing sets `changes_only = True` and never deletes. Offer it only if the provider's change filter is reliable; make every N-th sync a full one to reconcile deletions.
- `checkpoint()` returns a small JSON object (at most 64 KB). The engine stores it **only when the whole sync succeeded under its lease**, so a failed, partial or interrupted run repeats from the previous checkpoint. `resume(cp)` must tolerate `None`, an old format or garbage by falling back to a full listing. A configuration change discards the checkpoint.
- `Watermark` implements all of this for timestamp-based change tracking (`plan()`, `since()`, `observe()`, `checkpoint()`, `full_every`, lookback).

### Errors and retries

Raise classified errors so failures are reported, counted and retried correctly. Messages must never contain
credentials: build them from a category, a status code and `host/path`.

| Class / category | Retried by `retry_async` / `JsonApi`? |
| --- | --- |
| `RateLimited` (`rate_limited`, `retry_after=`) | Yes; honours `Retry-After`, fails instead of sleeping beyond `max_retry_after_seconds`; safe for any operation |
| `TransientError` (`server_error`; or `timeout`, `connection`) | Yes, for idempotent (read) operations |
| `AuthError` (`auth`), `PermanentError` (`client_error`), `InvalidResponse`, `not_found`, `blocked`, `limit_exceeded` | No |
| anything else (`unexpected`) | No |

`classify(exc)` returns `ErrorInfo(category, retryable, retry_after)` for any exception. `JsonApi` is a safe read-only
JSON-over-HTTP client that does all of this: requests only to the base URL's origin (`get(path)` takes a path, never a
URL), the crawler's address guard (no private/loopback/link-local addresses unless the operator allows them; DNS
pinned), no proxies, **no redirects**, size and request limits, status → category mapping, credential-free messages and
log query-string stripping. Use it instead of hand-written `httpx` code.

A sync's failure is shown by `connectors status` with its category (`[server_error] HTTP 503 from https://host/path`)
and your `diagnostics()`.

## Testing

`webmind.connector_sdk.testing` runs the engine's contract against your connector and a controlled test provider:

```python
from webmind.connector_sdk.testing import assert_contract, check_connector


def test_contract(provider):
    assert_contract(check_connector(connector_types()[0], source_dict, failure=provider.down))
```

About 40 checks, each an **error** (the connector would misbehave under the engine) or a **warning**:

- **Metadata and configuration:** valid name, description and versions; `sdk_api` declared and compatible; model extends `ConnectorConfig`; `type` literal; unknown fields rejected; secrets masked in all model output; `check_config` accepts the example.
- **Discovery and fetch:** valid, unique URIs; complete-listing flag consistent with declared `deletions`; every fetch returns a vettable result for the requested URI that the parsers can ingest; `conditional_fetch`, `webhooks` and `confirm_missing` behave as declared; a missing resource is `gone`/`error`, never `ok`.
- **Checkpoints:** valid bounded JSON; `resume(None)`, garbage and `{}` fall back safely; incremental round trip.
- **Failure behaviour** (give `failure=` a context manager that breaks the provider): the listing raises and **never ends as complete**; fetch returns `error`, never `gone`; `check()` reports unhealthy instead of raising; no credential in any error, diagnostic or health detail.
- **Hygiene:** `diagnostics()` serializable; `aclose()` twice.

Passing is necessary, not sufficient: test your own mapping logic too (the helpdesk example shows scope, ACL mapping
and forged-data tests). `webmind connector test` runs the suite from the command line against any reachable provider.

## Packaging and installation

- Package as an ordinary wheel/sdist (`webmind connector package .`). Name it `webmind-connector-<name>`, set `version`, depend on `webmind>=...` and expose the entry point.
- `pip install webmind-connector-acme` is the whole installation: WebMind scans the entry points the first time it needs the type registry. No registration, no core change. `pip uninstall` removes it; sources of that type then fail validation with "unknown source type".
- A plugin cannot replace a built-in type; the first of two plugins with the same type name wins and the other is reported.
- `WEBMIND_CONNECTOR_PLUGINS` limits which installed plugins load: unset (all), `none`, or a comma-separated list of entry-point names. Use it on hosts where other packages share the environment.

## Versions and compatibility

There are three independent versions:

| Version | Where | Meaning |
| --- | --- | --- |
| **SDK API** (`webmind.connector_sdk.SDK_API_VERSION`, now `1.0`) | the contract | `MAJOR.MINOR`. **Minor**: only additions (new optional method with a safe default, helper, optional capability). **Major**: anything that can break a connector |
| Connector `version` | your package | Yours; shown by `connectors types` |
| WebMind release | the platform | Optional `min_platform` in `connector_type(...)` |

Rules, applied when WebMind loads a plugin:

1. A connector declares the SDK API it was **built and tested against** as `sdk_api="1.0"` (write a literal; do not import the constant).
2. Loaded if the major is one WebMind supports (`SUPPORTED_MAJORS`) and the minor is not newer than WebMind's. A connector built for `1.0` runs on SDK `1.7`; a connector needing `1.7` is refused on `1.3` with "upgrade WebMind".
3. A connector for a major WebMind no longer supports is refused with the supported majors. A removed or changed behaviour is announced one major in advance (documented as deprecated, still working).
4. Invalid metadata (type name, description, version fields) is refused. `min_platform` newer than the running WebMind is refused.
5. A connector that declares no `sdk_api` (written against V1 before the SDK existed) still loads, marked `unversioned`, with a warning. Set `sdk_api` after running `webmind connector check`.

A refused plugin is **never silent**: it is logged, listed under "NOT LOADED" by `webmind connector info` (exit code 1), shown
by `connectors types`, and named in the "unknown source type" error of a configuration that uses it. The other types keep
working. The stable names are exactly `webmind.connector_sdk.__all__`; the test suite pins them.

## Security and trust

**Not a sandbox.** A connector package is imported into the WebMind process. It can read environment variables and files,
open network connections, import any module (including WebMind internals and the database layer) and run threads. No
mechanism here prevents a malicious connector from doing so, and nothing in this document should be read as saying that
it does.

Consequences for installing connectors:

- Install connectors only from authors and registries you trust, as you would any dependency that runs with your application's privileges. Review them, pin versions and hashes, and keep them in a dedicated virtual environment.
- Run WebMind with least privilege: a read-only database role where possible, no ambient cloud credentials, a network policy at the host or container level (the `JsonApi` guard only protects connectors that use it).
- Use `WEBMIND_CONNECTOR_PLUGINS` to load only what you expect; use `webmind connector info` in CI and at deploy time to see what is loaded and what was refused.
- Keep secrets in `${ENV}` references. A connector receives only its own source's configuration, but nothing stops code in the process from reading the environment.

What WebMind **does** enforce, for a connector that is honest or merely buggy (and as defence in depth otherwise):

| Boundary | Enforcement |
| --- | --- |
| Tenant and source | Fixed by configuration and the engine. A connector returns resources of its own source; the engine writes them under the configured tenant and source id |
| Resource identity | A fetch result must be for the requested URI; otherwise it is an error and nothing is stored. URIs: non-empty, at most 2048 characters, no control characters |
| Access | The source's `access`, `path_rules`, G1 identity and G2/G3 policies are applied by the engine after ingestion. Connector-supplied ACL metadata can only narrow; labels can only feed conditions the operator wrote. A document cannot grant itself access |
| Content | At most `ingestion.max_document_bytes`; content type and metadata fields bounded; `public_url` limited to http(s) |
| Synchronization ownership | Leases, job records, deletion decisions and checkpoint storage belong to the engine; a lost lease stops the sync. Checkpoints must be bounded JSON (an invalid one is dropped: the next sync is full) |
| Failures | A hanging `fetch` is cut off after 300 s; an exception fails or marks the resource, never deletes anything; errors, diagnostics and tracebacks in logs are redacted of the source's credentials (SecretStr fields and header values) |
| Credentials | `SecretStr` masking in all configuration output; `redact()` applied to every error, diagnostic and log line the engine writes |

What it does not do: bound CPU or memory, stop a connector that never finishes listing (use `max` limits in your own
code), or detect malicious intent. A connector that reaches around the SDK is outside these guarantees.

Connector-supplied access metadata deserves care: it is *data from a source the operator chose to connect*. It cannot
reach beyond that source's tenant, or widen the source's rule, but a connector that lets arbitrary provider fields become
`acl_*`/`labels` hands the provider influence over narrowing and over G2 conditions. Map only fields the operator named.

## A complete working example

[`examples/connector-sdk/helpdesk`](../../examples/connector-sdk/helpdesk/README.md) is a separate package that
indexes tickets from a helpdesk API using only `webmind.connector_sdk`. It exercises the SDK end to end:

- configuration with a secret, an explicit scope (`queues`), `check_config` across settings (`acl` needs policy model 2);
- cursor pagination with loop guards, ticket ids validated as untrusted data;
- incremental sync with `Watermark` (inclusive boundary, lookback, a full listing every N syncs);
- ticket watchers as narrowing ACL, the queue as a label for G2 conditions;
- scope enforced on targeted (webhook) fetches; failures that never delete and never advance the checkpoint.

`tests/integration/test_sdk_helpdesk_example.py` builds its wheel, installs it into an isolated directory with pip, and
drives it through the CLI against a controlled local provider: add, validate, test, sync (full, then incremental),
status with diagnostics, failure, `ask`, remove. An incompatible build (SDK API 2.0) is shown to be refused.

## Limitations of SDK API 1.0

- Connectors are read-only by construction (no write methods). Query-style POST APIs need your own transport; `JsonApi` is GET-only.
- One instance per sync: there is no connection sharing across syncs, and no engine-level rate limiting beyond what your connector does.
- Python entry points only; no out-of-process connectors.
- Capabilities are fixed per type, not per source configuration (the contract suite warns when incremental is declared but your example source keeps it off).
