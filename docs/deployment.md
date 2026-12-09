# Deployment

Docker and native deployments run the same code and the same `webmind.yaml` schema.

## Native

```bash
python -m venv .venv && source .venv/bin/activate
pip install "webmind[postgres,pdf,xlsx,reports]"      # drop extras you don't need
webmind init . --source ./site && webmind doctor && webmind index && webmind serve
```

SQLite (default) is fine for small and medium sites. For larger corpora or several
replicas, use PostgreSQL + pgvector:

```yaml
database: { url: ${WEBMIND_DATABASE_URL} }     # postgresql+psycopg://user:pass@host/db
vector_store: { provider: pgvector }           # the `vector` extension must be installable
```

A systemd unit is in `deployments/native/webmind.service`.

## Docker Compose

```bash
cp .env.example .env     # set POSTGRES_PASSWORD, WEBMIND_JWT_SECRET, WEBMIND_ADMIN_API_KEY
docker compose up -d
docker compose run --rm webmind webmind index
```

The stack runs the API (non-root, read-only filesystem, all capabilities dropped) and
PostgreSQL with pgvector. The API is bound to `127.0.0.1:8080`; put a TLS reverse
proxy in front. `--profile local-llm` adds Ollama. Existing PostgreSQL/Redis/model
services work too: change `WEBMIND_DATABASE_URL` and the `llm`/`embeddings` sections.
Content is mounted read-only from `WEBMIND_CONTENT_DIR`.

Note: the Docker image and compose file are provided and exercised by CI, but were not
built or run on the author's development machine for 0.1.0, which had no Docker. Run
`docker compose up` once in your environment and `webmind doctor` to confirm.

## Operations

- **Backups:** `webmind backup <new-dir>` writes the metadata database and the stored content, then re-verifies it
  against a checksum manifest. SQLite uses the online backup API (safe while serving); PostgreSQL uses `pg_dump -Fc`
  (the client tools must be on `PATH`, same major version as the server). `webmind.yaml` and `.env` are **not**
  included: keep them in your configuration/secret management. A backup contains indexed content and conversation
  history, so protect it like the database. The index can always be rebuilt from sources with
  `webmind index --rebuild`; conversation history, audit events and retained historical versions cannot.
- **Restore, SQLite (automated):** stop WebMind, then `webmind restore <dir> --verify-only` (checks every file; needs
  no configuration) and `webmind restore <dir>`. It refuses to overwrite existing data unless `--force`, which keeps
  the old database as `webmind.db.before-restore`.
- **Restore, PostgreSQL (manual; WebMind does not do it for you):** `webmind restore <dir> --verify-only` works for
  any backup, but `webmind restore <dir>` on a PostgreSQL backup only verifies it and prints the command. You run
  `pg_restore --clean --if-exists -d <postgresql:// connection string> <dir>/database.dump` yourself (into an empty or
  disposable database first), then copy `<dir>/objects/` into the configured `object_store.path`. Replacing a
  production database is deliberately an operator action.
- After restoring (either way) run `webmind status`. Rehearse a restore on a scratch copy before you need it.
- **Health and monitoring:** `webmind status` (exit 0 ok, 1 degraded, 2 failing; `--json`) shows database and schema,
  index, every source's health and last sync, question latency (p50/p95) and access decisions, and a "needs
  attention" list with the command that fixes each item. `GET /v1/admin/status` returns the same data and
  `GET /v1/admin/metrics` exposes it in Prometheus text format. Both need the admin key
  (`X-WebMind-Admin-Key`, or `Authorization: Bearer <key>` for scrapers). `webmind audit --decision deny` lists
  recent access decisions. Example scrape config:

  ```yaml
  scrape_configs:
    - job_name: webmind
      metrics_path: /v1/admin/metrics
      authorization: {type: Bearer, credentials_file: /etc/prometheus/webmind-admin-key}
      static_configs: [{targets: ["webmind:8080"]}]
  ```

  Useful alerts: `webmind_status > 0` for 10 m, `webmind_source_health >= 2`, `time() -
  webmind_source_last_success_timestamp_seconds > 86400`, `webmind_question_latency_ms{quantile="0.95"} > 5000`.
- **Upgrades:** pin versions, read the changelog, then use the procedure below.
- **Several processes or servers:** syncs are coordinated through the database (see *Sync coordination*
  below), so `scheduler: true` is safe on every replica. Rate limiting is still in-process: apply rate
  limits at your proxy.
- **Observability:** logs go to stdout (`webmind.audit` records security decisions); query
  latency is stored in `query_metrics` and surfaced by `webmind status` and the metrics endpoint. No telemetry
  leaves your infrastructure.
- **Reverse proxy:** `webmind serve --proxy-headers` with `FORWARDED_ALLOW_IPS` set to the
  proxy address; disable response buffering for `/v1/chat/stream`.

## Sync coordination

Every source sync holds a **lease** in the metadata database (table `sync_leases`). This covers
manual/CLI, webhook, admin and scheduled syncs, from any process or server:

- **One sync per source at a time.** Lease acquisition is a single atomic, conditional database write.
  - A scheduled sync that finds the source busy is skipped; the next scheduler tick retries.
  - Webhook, admin and CLI syncs wait up to `synchronization.lease_wait_seconds` (default 600; `--wait N` on the CLI), then report `skipped`.
- **Heartbeat.** A running sync renews its lease every third of `lease_ttl_seconds` (default 120), so long syncs are never interrupted.
  - The heartbeat runs in its own thread, so a busy event loop cannot starve it.
  - If a sync loses its lease (for example the process stalled for longer than the TTL and another process took over), it stops and reports `failed` with a lease error. It never reports success.
- **Ownership and fencing.** Only the current lease holder can complete its job. A stale holder can never renew, release or complete under a newer holder: every acquisition increments a generation number that acts as a fencing token.
  - **Every write of a sync is fenced in the database**, not just checked in memory: indexing a resource, recording its error, marking it unchanged, deleting it, and purging a source each verify, inside the same transaction as the write, that the lease is still live and the holder's. A worker that stalled past its TTL can therefore not overwrite what the new holder indexed, delete what it restored, or record a result, even if its heartbeat has not noticed yet.
  - On PostgreSQL the lease row is share-locked until the write commits, so a takeover waits for an in-flight write instead of racing it. On SQLite the write already holds the database write lock.
- **Outcomes match the database.** If the database refuses a sync's completion (lease lost, job already recovered as `abandoned`), the report says `failed` ("the outcome was not recorded") and carries no checkpoint, whatever the run believed. A checkpoint is stored only by the fenced completion of a fully successful run.
- **Bounded execution.** Each step is bounded so a hung connector or parser cannot hold a source forever (the heartbeat would keep renewing its lease): one listing step 300 s, one fetch 300 s, one parse 300 s, and the whole run `synchronization.max_runtime_seconds` (default 86400). Hitting a limit fails the run (the resource, for a fetch or parse): no checkpoint, no deletions; what was already committed stays. A parse that is abandoned keeps its worker thread until it returns (threads cannot be killed) but can write nothing.
- **Interruption and shutdown.** A cancelled sync (Ctrl-C, application shutdown) is recorded as `cancelled`, releases its lease at once, stores no checkpoint and applies no deletions. Per-resource work committed before the interruption is kept; the next sync continues from it. Application shutdown waits up to 30 s for background syncs to record this before the database is closed. A cancelled attempt to *wait* for a lease never leaves one held.
- **No permanent locks.** A crashed, killed or hung sync frees its source when its lease expires, after at most `lease_ttl_seconds`. Its job is then marked `abandoned`: at start-up, before every sync, and whenever recovery runs. Jobs of live, heartbeating syncs are never touched. Jobs left `running` by WebMind 0.1 are cleaned up the same way.
- **One scheduler.** With `scheduler: true` on several replicas, a `scheduler:leader` lease elects one leader process; if it dies, another takes over after the lease expires. Each due source is re-checked under its own lease, so a source that another process has just synced is not run again.
- **Visibility.** `GET /v1/sync/status` shows `running` per source while a sync holds the lease. It reports the start time, last heartbeat and lease expiry; the holder's host and process ID are never exposed.

Lease timestamps come from each server's clock. Keep servers on NTP: clock skew must stay well below
`lease_ttl_seconds` minus the heartbeat interval.

## Database schema and upgrades

The metadata schema is versioned with Alembic migrations that ship inside the `webmind` package. Use
`webmind migrate`; there is no `alembic.ini`, and the `alembic` command is not needed.

```bash
webmind migrate --status    # report only; exit 0 up to date, 2 action needed, 1 error
webmind migrate --sql       # print the SQL pending migrations would run (review with your DBA); applies nothing
webmind migrate             # apply: one transaction, all pending revisions or none
```

**What start-up (`serve`, `index`, `ask`, ...) does on its own:**

| Database state | Start-up behavior |
| --- | --- |
| New / empty | Creates the schema (nothing to lose) |
| WebMind 0.1, no migration history | Verifies every 0.1 table, column and the keyword index, then records it at the baseline revision. Only the `alembic_version` bookkeeping row is written; no table or row changes |
| Up to date | Nothing |
| Outdated (newer WebMind installed) | **Refuses to start** with instructions, unless `database.auto_migrate: true` |
| Written by a newer WebMind | Refuses to start; upgrade WebMind or restore a backup |
| Tables that match no known WebMind schema | Refuses to start; changes nothing |

**Upgrade procedure:**
1. Stop WebMind.
2. Install the new version.
3. Run `webmind migrate --status` and `webmind migrate --sql`.
4. Run `webmind backup <dir>`, then `webmind migrate`.
5. Start WebMind and run `webmind status` (and `webmind doctor`).

**Rolling back:** there are no downgrades. Stop WebMind, install the previous version and restore the backup from step 4: `webmind restore <dir> --force` on SQLite, the manual `pg_restore` workflow above on PostgreSQL.

**Safety properties:**
- **Backups:** for a file-based SQLite database with pending migrations, `webmind migrate` first writes a copy next to it (`webmind.db.<revision>.<UTC time>.bak`, via the SQLite backup API). `--no-backup` skips it. On PostgreSQL, take a `pg_dump` yourself.
- **Atomic:** migrations run in one transaction holding a lock (SQLite `BEGIN IMMEDIATE`, PostgreSQL advisory lock). A failure or a killed process leaves the database exactly as it was, and concurrent `migrate` runs wait for each other.
- **Keyword index check:** after migrating, WebMind verifies the keyword-index objects still exist (the SQLite FTS table and triggers, or the PostgreSQL `tsv` column). Otherwise it rolls the migration back.
- **No downgrades:** downgrading below the baseline is refused, because it would drop all data. To go back, restore a backup.
- **pgvector table:** `webmind_vectors` is sized from the configured embedding model and created by the vector store at start-up. It is a rebuildable index outside the migration history.
