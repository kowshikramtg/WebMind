# Performance, isolation and sizing

These numbers come from `tests/load/workload.py` and describe **one development machine** (Windows 11, a single
WebMind process, hashing embeddings, no LLM, SQLite and a local PostgreSQL on the same host). They are a regression
check and a sizing hint, not a guarantee. Re-run the script on your hardware before sizing a deployment.

```bash
python -m tests.load.workload --tenants 3 --docs 100 --users 32 --seconds 30 --json
python -m tests.load.workload ... --postgres postgresql+psycopg://user@host:5432/emptydb
python -m tests.load.workload --selftest      # proves the leak check can fail (judges everyone as the lowest role)
```

## What the workload does

It builds three tenants, each with a public, a staff and an HR tier of documents (900 documents in the runs below),
every document carrying a unique marker (`MARK-<tenant>-<tier>-<n>`). It starts a real HTTP server and runs
many simulated signed-in users, each in one tenant with one role, asking and searching concurrently. A quarter of
the requests deliberately name another tenant's or a higher tier's marker to provoke a leak. **For every response it
checks that no marker the caller may not read appears anywhere in the body** (answer, citations, sources, search
results; the caller's own question, which the server echoes in its tool trace, is excluded). Any leak or unexpected
error fails the run.

## Results (900 documents, 3 tenants, 32 concurrent users, 30 s, rate limit off)

| | SQLite | PostgreSQL 16 (local) |
| --- | --- | --- |
| Cross-tenant / unauthorized leaks | **0** of 790 responses | **0** of 552 responses |
| Errors | 0 | 0 |
| Throughput | 26 requests/s | 17 requests/s |
| Latency p50 / p95 / p99 | 1.2 s / 1.9 s / 2.8 s | 1.7 s / 3.6 s / 3.8 s |
| Indexing 900 documents | 44 s | 30 s |
| Process memory (server and load generator together) | 150 MB | 142 MB |

The users run in a closed loop (each asks again as soon as it is answered), so with 32 users the latency is
mostly queueing behind a single process: at 12 users on a 90-document corpus the same machine answers in a median of
about 150 ms (p95 270 ms, 70 requests/s). A single request on an idle server takes 20 to 70 ms.

The leak check itself was validated: with `--selftest` (everyone judged as the lowest role) the same run reports
hundreds of "leaks", so a zero is a real result and not a check that cannot fail.

## What dominates, and what it means for sizing

- **Authorization is evaluated per request against every active document of the caller's tenant.** That is
  deliberate (the engine is the final authority and nothing is cached across requests, so a rule or role change
  takes effect on the next request), and it costs roughly 0.04 ms per document of the tenant (about 11 ms for 300
  documents). Expect it to grow linearly: at 10 000 documents per tenant plan on the order of 0.4 s of CPU per
  request, and use several processes (see below). This was *measured at 300 documents per tenant and extrapolated*;
  it was not measured at 10 000.
- **One process uses one core for this work.** Run several workers or replicas behind a load balancer: syncs are
  coordinated through the database, so any number of replicas is safe; rate limiting is per process.
- **Indexing speed** is about 20 to 30 documents per second for short Markdown files with the zero-dependency
  hashing embedder. A neural embedding model, large PDFs or a slow source will dominate instead.
- **LLM latency is not included** (these runs use extractive answers). With a model, answer time is the model's time
  plus the figures above.
- **Rate limiting** (`server.rate_limit_per_minute`, default 60 per caller) was disabled for these runs; with the
  default, the same workload gets HTTP 429 for most requests, which is the intended behavior and is not an error.

## Not measured

- More than 900 documents or 32 users; several processes; a remote PostgreSQL; a live LLM or a neural embedder
  under load; memory over hours (a 30 s run cannot show leaks of memory).
- Linux. The numbers above are from Windows only.
