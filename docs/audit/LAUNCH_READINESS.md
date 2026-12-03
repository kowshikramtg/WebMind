# WebMind: Launch Readiness

Audit date: 2026-12-02 · Commit `ec1e3f3` · Target: first public release `0.2.0` on PyPI (`webmind`, `webmind-client`) and npm (React SDK)

**Verdict: not ready to publish.** The packages *build* and *work from a clean environment*, which is better than
most pre-launch projects. Publishing now would, however:
- Ship a reproduced SSRF/credential-leak defect (S1).
- Freeze a schema with no upgrade path (no migrations).
- Freeze a closed config format that blocks third-party integrations.
- Hit a probable npm naming conflict.

## 1. Evidence of what already works

| Check | Result |
| --- | --- |
| `uv build` of `webmind` | wheel 142.9 KB (50 files, includes `api/static/webmind-widget.js`), sdist 130 KB |
| `uv build` of `webmind-client` | wheel 4.2 KB |
| Clean-venv install from the built wheels (earlier session, same code) | `init → doctor → index → ask → serve → client round trip → /v1/widget.js → /v1/me`, all succeeded |
| Wheel metadata | `License-Expression: Apache-2.0`, `Requires-Python >=3.10`, 14 extras, console script `webmind` |
| Python support in CI | 3.10, 3.11, 3.12, 3.13 (Ubuntu) + 3.12 Windows: green on `ec1e3f3` |
| `npm pack --dry-run` | `@webmind/react@0.1.0`, 27 files, 33.4 kB, zero runtime dependencies |
| Licensing | `LICENSE` (Apache-2.0) + `NOTICE` in the wheel; `CODE_OF_CONDUCT.md`, `CONTRIBUTING.md`, `SECURITY.md` present |
| Security gate | 51 security tests, release-blocking marker, green in CI |
| Dependency audit | `pip-audit` in CI (green); npm prod audit 0 vulnerabilities |

## 2. Registry name status (checked 2026-12-02)

| Name | Registry | Result | Action |
| --- | --- | --- | --- |
| `webmind` | PyPI | 404, no project | Register early (publish 0.2.0 or a placeholder via the release workflow); the name is not reserved until then |
| `webmind-client` | PyPI | 404 | Same |
| `@webmind/react` | npm | package 404, **but `registry.npmjs.org/-/org/webmind/package` → 200** (a control name → 404): an npm org or user named `webmind` exists | **Blocker.** Confirm ownership. If it isn't yours, choose an unscoped name (e.g. `webmind-react`) or a scope you own, then update `package.json`, README, `docs/frontend.md`, `tests/unit/test_readme.py` |

A 404 does not guarantee availability: PyPI can block names that are too similar to existing projects. Run
`twine upload` to TestPyPI first to confirm.

## 3. Launch blockers (must be closed)

| # | Blocker | Why it blocks | Roadmap |
| --- | --- | --- | --- |
| B1 | Crawler redirect SSRF + header leak | Shipping a known High finding in the default connector | P0-1 · **resolved 2026-12-03** (uncommitted) |
| B2 | No schema migrations | The first upgrade after launch breaks or forces re-indexing for every user | P1-1 · **resolved 2026-12-03** (uncommitted; PostgreSQL path CI-only) |
| B3 | Unguarded concurrent syncs | Index corruption risk under webhook + scheduler + admin, certain with replicas | P0-2 · **resolved 2026-12-03** (PostgreSQL concurrency verified in CI only) |
| B4 | npm name/scope unresolved | Cannot publish the React SDK under the documented name | P1-2 |
| B5 | No release workflow / provenance | Manual uploads from a laptop are unreproducible and unauditable | P1-2 |
| B6 | Closed config/extension model | After launch, opening the schema is a breaking change; the north-star promise ("without modifying source") fails | P1-3 |
| B7 | No JWKS / key rotation; RS/ES untested | Enterprise/university SSO integration (core audience) is impractical; key rotation requires downtime | P1-5 |
| B8 | Retention config that does nothing; no erasure | A documented protection that is not enforced; privacy obligations for adopters | P1-6 |
| B9 | Generic database-rows / HTTP sources | "Dynamic data platforms" is a headline use case with no ingestion path | P1-4 |
| B10 | Policy tightening ignored for unchanged indexed content *(added 2026-12-03)* | Access revocation silently fails (SECURITY S12) | P0-3 · **resolved 2026-12-03** (uncommitted) |
| B12 | Source removal did not revoke indexed content *(added 2026-12-03)* | Removing a source silently left it searchable (SECURITY S13) | P0-4 · **resolved 2026-12-03** (uncommitted) |
| B11 | Stable error contract + config `version` key *(added 2026-12-03; version keys done 2026-12-03 as C0, error contract X1 still open)* | Must exist before the public API and schema are frozen by a release | product roadmap X1, C0 |

The governance-v2, configuration-engine and onboarding blockers added by the product definition are listed in
[docs/product/IMPLEMENTATION_ROADMAP.md](../product/IMPLEMENTATION_ROADMAP.md) §1.

B6 and B9 are product blockers rather than safety blockers. A deliberately narrower **0.2 "websites and files"**
release can drop them if the README states that scope plainly and commits to the plugin API in 0.3. B1–B5, B7, B8, B10 and B11 are not negotiable.

## 4. Release requirements checklist

### Packaging
- [ ] Ship `py.typed` in `webmind` and `webmind_client`; declare `__all__` for the public API
- [ ] Tighten the sdist `include` (it currently ships every `README.md` in the tree, e.g. `deployments/docker/content/README.md`)
- [ ] Remove `hello.md` from the repository root
- [ ] `twine check dist/*` passes (long description renders on PyPI; relative image links in README become absolute or are removed for the PyPI description)
- [ ] `webmind-client`: a README with a usage example, and project URLs added to its `pyproject.toml` (currently no `[project.urls]`)
- [ ] npm: `prepublishOnly` runs `build` + `test`; `publishConfig.access: public` if scoped; `engines` field; README install line updated
- [ ] Version single-sourced; CHANGELOG with an "Unreleased" section; tags `vX.Y.Z`
- [ ] Extras sanity: `pip install "webmind[all]"` and each extra installs on 3.10–3.13 in CI

### Release automation
- [ ] Tag-triggered workflow: full CI → build → `twine check` → **PyPI Trusted Publishing (OIDC)** → npm publish with `--provenance`
- [ ] TestPyPI + npm `next` dry run, then a fresh-runner smoke job installing from the registries
- [ ] GitHub Release notes generated from the CHANGELOG; attach wheels and sdist
- [ ] Dependabot (pip, npm, github-actions); CI constraints file for reproducible resolution

### Quality gates
- [ ] Security marker green (release-blocking), including new tests for B1, B3, B7, B8
- [ ] Type checking (mypy/pyright) on the public API modules
- [ ] Coverage measured and floored
- [ ] `openapi.json` snapshot test (API contract change review)
- [x] Migration upgrade test from a 0.1 database: SQLite done with a real 0.1 database. The PostgreSQL test exists but runs in CI only
- [ ] React SDK browser interaction test (currently SSR-only)

### Documentation
- [ ] README install section switched to registry installs only *after* publication (`tests/unit/test_readme.py` currently asserts the opposite and must be updated in the same change)
- [ ] `docs/privacy.md`: what is stored (questions, audit, metrics, exports), where, for how long, and how to erase it
- [x] Upgrade guide (`webmind migrate`): `docs/deployment.md#database-schema-and-upgrades`. A full backup/restore CLI is still open (P2-16)
- [ ] Production deployment guide: reverse proxy + `--proxy-headers`, `audience` set, admin key handling, PostgreSQL + pgvector recommendation above ~50k chunks, one scheduler leader
- [ ] Supported-versions and security-support policy in `SECURITY.md`
- [ ] `docs/status.md` refreshed (add S1, retention no-op, metrics growth)

### Operational readiness (recommended, not blocking)
- [ ] JSON logs + request IDs (P2-1), `/metrics` (P2-2)
- [ ] Provider retries/fallback (P1-8)
- [ ] Rate limiter proxy-awareness (P1-7)

## 5. Can an independent developer install and integrate WebMind today?

**Partially, and only from source.** A developer who clones the repository can:
- Install it with `pip install -e .` and `pip install ./sdk/python`.
- Build the React SDK (`npm ci && npm run build`).
- Follow the README to index a website or folder.
- Mint tokens from their own backend and embed the widget.

This path is tested: README commands, config blocks and imports are validated by `tests/unit/test_readme.py`, and a clean-venv run succeeded.

They **cannot**:
- `pip install webmind` or `npm install` the React SDK.
- Add a data source or provider type without editing WebMind.
- Index database rows or an API for Q&A.
- Point WebMind at their identity provider's JWKS.
- Upgrade safely to a future version.

For a public website or document folder on a single server, it is usable today. For the enterprise, university,
dynamic-data and multi-tenant scenarios in the product vision, it is not yet.
