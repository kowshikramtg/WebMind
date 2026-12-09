# Release readiness: 0.2.0

An honest assessment of what is ready, what was verified and how, and what is not. "Verified" means a command was run
and its result observed; the commands are listed so you can repeat them.

## Verdict

**Ready for evaluation, pilots and internal use behind your own login and proxy.** Not yet recommended for
unattended, high-scale or public-internet production without the steps under "Before production".

## Capability classification

| Area | State | Evidence |
| --- | --- | --- |
| Onboarding (`init`, `doctor`, secure defaults) | Complete | Clean-environment runs; `tests/unit/test_onboarding.py` |
| Connection Hub, connectors, sync, leases | Complete | SQLite and PostgreSQL suites |
| Identity federation, tenant governance, policy engine | Complete | `tests/security`, SQLite and PostgreSQL |
| Assistant: streaming, Stop, citations, search, history | Complete | Backend tests, JS tests, real-browser journey (30 checks) |
| Access experience (roles, providers, what each role reads, explain) | Complete for viewing and explaining; policy edits remain in configuration files | `tests/integration/test_access_overview.py` |
| Operations (status, metrics, audit) | Complete for a single deployment; no tracing or built-in alerting | `tests/integration/test_operations.py` |
| Backup and restore | Complete for SQLite; PostgreSQL backup automated, restore is a printed `pg_restore` command | `tests/integration/test_backup.py`; `pg_dump` path run against PostgreSQL 16 |
| Packaging and versioning | Partial: version 0.2.0, changelog, upgrade notes; not published to PyPI/npm | |
| Docker image | Missing evidence: written, built only by CI | Not run by the maintainer |
| Linux | Missing evidence locally: CI only | |
| Live LLM streaming | Partial: scripted slow model only | |
| Scale beyond ~1 000 documents per tenant | Unmeasured; cost model documented | `docs/performance.md` |

## What was verified, and how

| Check | Result |
| --- | --- |
| Python suite on SQLite | see "Final results" below |
| Python suite on PostgreSQL 16 (local) | see "Final results" below |
| JavaScript tests (`cd sdk/react && npm run build && npm test`) | 60 of 60 |
| Lint (`ruff check` and `ruff format --check`, as CI runs them) | clean |
| Real browser (`pytest tests/browser -s`) | 30 of 30 checks in headless Chrome: streaming growth, Stop and Esc, citations, search, history list, interrupted and completed restore, delete, withheld answer after losing access, another user, an anonymous visitor, no page errors |
| Concurrent isolation (`python -m tests.load.workload`) | 0 leaks in 790 (SQLite) and 552 (PostgreSQL) concurrent responses, 900 documents, 3 tenants, 32 users; the check is proven able to fail (`--selftest`) |
| Backup | Round trip, corruption detection, no-overwrite, backup during writes (SQLite); `pg_dump` and verify (PostgreSQL) |

### Defects found by this validation and fixed

1. **History authorization gap (security).** The real-browser run showed that an *interrupted* answer, or an answer
   whose cited sources did not include every passage the model was given, was still shown after the reader lost access
   to a source. History now records every source an answer used and re-checks all of them on read, and withholds
   dataset-derived answers when the reader's roles or attributes changed. Tests were added for each case.
2. `webmind ask --user x` without a role crashed with a traceback; it now explains the fix.
3. Harness-only: the first browser and load runs failed because of test-tool details (Enter without a character event,
   per-client TLS context cost), not product defects; they are described here so the numbers are not misread.

### Findings that are not fixed (decisions for the owner)

- **Role inheritance does not widen document access rules (documented, mitigated in `init`).** A source rule
  `roles: [member]` admits only principals who hold `member` themselves; `admin` inherits `member` for *capabilities*
  only. This is existing, tested behavior and was not changed (changing it would widen access). The rule that
  `webmind init` generates now lists `[member, admin]`, so the generated admin role reads what members read; a
  `public` user still reads nothing (tested). Existing configurations are untouched; `webmind access` shows what each
  role can read.
- **Per-request authorization is linear in tenant size** and deliberately uncached; see `docs/performance.md`.

## Before production

1. Run `docker compose up` (or your own packaging) once and `webmind doctor`; the image was never run by the
   maintainer.
2. Run the CI matrix on Linux and read its result; everything here was run by hand on Windows only.
3. Put WebMind behind a TLS proxy (see `docs/deployment.md`), set an admin key, and scrape `/v1/admin/metrics`.
4. Rehearse `webmind backup` and `webmind restore --verify-only` on your data; schedule backups.
5. Size with `tests/load/workload.py` on your hardware and corpus size.
6. Test with your real LLM, including streaming.

## Final results

Run on Windows 11, Python 3.12, local PostgreSQL 16, Node 22, headless Chrome, on the final working tree.

| Run | Result |
| --- | --- |
| Full suite, SQLite (`pytest -q -rs`) | **851 passed, 43 skipped, 0 failed** |
| Full suite, PostgreSQL 16 (`WEBMIND_TEST_POSTGRES_URL=... pytest -q -rs`) | **882 passed, 12 skipped, 0 failed** (second run). The first run on the same tree had 1 failure, `test_heartbeat_keeps_a_long_job_alive_and_recovery_leaves_it_alone[sqlite]`, a timing test (0.15 s heartbeat against a 0.6 s lease). It passed 6 of 6 isolated reruns and both SQLite and PostgreSQL full runs otherwise; this is the second sighting of an intermittent lease-timing flake under load, **cause not confirmed and the test was not loosened or skipped** |
| Skips | 43 on SQLite = the 12 below plus PostgreSQL-only tests; 12 on PostgreSQL, all POSIX-only filesystem tests (directory descriptors, named pipes, non-root permissions, symlinks) plus an 8.3 short-name test. CI enforces them on Linux (`WEBMIND_REQUIRE_PLATFORM_TESTS=1`) |
| JavaScript (`cd sdk/react && npm run build && npm test`) | 60 of 60; bundle rebuilt |
| Lint (`ruff check` / `ruff format --check` on `src tests sdk/python examples`) | clean / 152 files formatted |
| Browser journey (`pytest tests/browser -s`) | passed (30 of 30 checks) |

Not run: Linux, Docker, and the GitHub Actions workflows themselves (their YAML parses; their results are unknown).
