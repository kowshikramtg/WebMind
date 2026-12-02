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

- **Backups:** back up the metadata database (`pg_dump` / the SQLite file via `sqlite3 .backup`)
  and the object store directory. The index can always be rebuilt from sources with
  `webmind index --rebuild`, but conversation history, audit events and retained
  historical versions cannot.
- **Upgrades:** pin versions, read the changelog, then use the procedure below.
- **Single process:** rate limiting and the sync scheduler are in-process. With several
  replicas, enable `scheduler` on only one, and apply rate limits at your proxy.
- **Observability:** logs go to stdout (`webmind.audit` records security decisions); query
  latency is stored in `query_metrics`. No telemetry leaves your infrastructure.
- **Reverse proxy:** `webmind serve --proxy-headers` with `FORWARDED_ALLOW_IPS` set to the
  proxy address; disable response buffering for `/v1/chat/stream`.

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
4. Back up, then run `webmind migrate`.
5. Start WebMind and run `webmind doctor`.

**Safety properties:**
- **Backups:** for a file-based SQLite database with pending migrations, `webmind migrate` first writes a copy next to it (`webmind.db.<revision>.<UTC time>.bak`, via the SQLite backup API). `--no-backup` skips it. On PostgreSQL, take a `pg_dump` yourself.
- **Atomic:** migrations run in one transaction holding a lock (SQLite `BEGIN IMMEDIATE`, PostgreSQL advisory lock). A failure or a killed process leaves the database exactly as it was, and concurrent `migrate` runs wait for each other.
- **Keyword index check:** after migrating, WebMind verifies the keyword-index objects still exist (the SQLite FTS table and triggers, or the PostgreSQL `tsv` column). Otherwise it rolls the migration back.
- **No downgrades:** downgrading below the baseline is refused, because it would drop all data. To go back, restore a backup.
- **pgvector table:** `webmind_vectors` is sized from the configured embedding model and created by the vector store at start-up. It is a rebuildable index outside the migration history.
