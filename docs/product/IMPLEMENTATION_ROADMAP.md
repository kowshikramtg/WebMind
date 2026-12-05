# WebMind: Implementation Roadmap (product + governance)

Status: design · 2026-12-03 · Supersedes the sequencing (not the content) of [audit ROADMAP](../audit/ROADMAP.md).
Every audit task keeps its ID, scope and acceptance criteria. This document adds new tasks (IDs prefixed `G`, `C`,
`X`, `U`, `H`), one new P0, and a phase plan.

Effort sizes: S ≤ 2 days · M ≤ 1 week · L ≤ 3 weeks (one engineer). **LB** = launch blocker for the first registry release (0.2.0).

## 1. Reconciliation with the audit

### 1.1 Newly discovered gaps (this design pass)

| ID | Gap | Evidence | Severity | Task |
| --- | --- | --- | --- | --- |
| N1 | **Policy tightening does not reach unchanged indexed content** | Reproduced: public file indexed → `path_rule` restricts it → re-sync → still returned to anonymous users until the file content changes (`sync.py:_touch` never refreshes `access`) | **High, P0** | P0-3 |
| N2 | Role inheritance not applied to access rules | `policy.py:can_access` uses raw token roles; demo config lists every role by hand | Medium (fails closed) | G2 |
| N3 | Roles are global, not per tenant (**resolved by G3**: `security.tenants.<id>.roles`) | `SecurityConfig.roles` | Medium (blocks multi-tenant customer roles) | G3 |
| N4 | No deny, exceptions, user grants or expiry; equality-only row rules | `AccessRule`, `RowFilterConfig` | Medium (product) | G2 |
| N5 | No claim mapping (IdP groups → roles) (**resolved by G1**: `claims` and `role_map` per provider) | fixed `roles_claim` / `attributes_claim` | Medium (integration friction) | G1 |
| N6 | Audit lacks the deciding policy version/statement | `security/audit.py` | Medium (governance) | G2 |
| N7 | No shared validate/plan/apply engine for UI and API; secrets as plain env only (*engine done in C1; secrets remain C2*) | `cli/main.py` doctor is CLI-only | Medium (product) | C1, C2 |
| N9 | **Removing a source from configuration left its content retrievable** (found while verifying P0-3) | Reproduced: source deleted from `sources:`, restart, then anonymous search/chat/listing still returned it | **High, P0** | P0-4 (done) |
| N8 | No config `version:` key | `WebMindConfig` | Low, but must exist **before** the schema is frozen by a release | C0 (done) |

### 1.2 Disposition of every audit task

| Audit task | Disposition |
| --- | --- |
| P0-1 Crawler SSRF | **Kept, LB.** Milestone 1 |
| P0-2 Sync lease | **Kept, LB.** Milestone 1 |
| P1-1 Migrations | **Kept, LB.** Milestone 1 (all later schema changes depend on it) |
| P1-2 Publication | **Kept, LB.** Phase 4 |
| P1-3 Plugin registry | **Kept, LB.** Phase 3; scope extended with `webmind.secrets`, `webmind.authz`, `webmind.parsers` groups and the contract test kit |
| P1-4 Database / HTTP-JSON sources | **Kept, LB.** Phase 3; adds `native_acl` and the read-only privilege check |
| P1-5 JWKS / key sets / tenant–issuer binding | **Kept, LB; extended** into G1 (claim mapping, OIDC discovery) |
| P1-6 Retention / erasure | **Kept, LB.** Phase 4 |
| P1-7 Rate limiting | Kept (not LB). Phase 4 |
| P1-8 Provider resilience | Kept (not LB). Phase 4 |
| P1-9 Release gates | Kept (not LB). Phase 4; adds governance fixtures to CI |
| P1-10 Quality baseline | Kept (not LB). Phase 4 |
| P2-4 SQL-pushed ACL pre-filter | **Promoted** into G2 (query-time policy compilation), now LB, since it is the structural fix for N1 |
| P2-8 Policy explain/simulate | **Promoted:** `explain` in Milestone 1, the rest LB in Phase 2 |
| P2-9 Error contract | **Promoted to LB** (X1): stable API shape must exist before the first registry release |
| P2-13 Tenant-scoped admin | Promoted into Phase 2 (G3) as part of per-tenant governance |
| P3-2 Admin web console | **Reshaped** into four surfaces with API/CLI first (Phase 5) |
| P3-5 Per-tenant runtime config | Partially promoted: per-tenant roles/policies (G3) in Phase 2; runtime per-tenant sources stay P3 |
| All other P2/P3 items | Unchanged |

**Security blockers S1–S11** from the audit [SECURITY_REVIEW](../audit/SECURITY_REVIEW.md) keep their roadmap assignments. N1 is added there as S12.

## 2. Phases

```
Milestone 1  Trustworthy core ──► Phase 2  Identity & governance v2 ──┐
   (P0-1, P0-3, P0-2, P1-1, G0)          (G1, G2, G3)                 ├─► Phase 4  Release 0.2.0 ──► Phase 5  Product surfaces ──► Phase 6
                                  Phase 3  Connections & config ──────┘     (P1-2, P1-6..10, X1)        (UI, metrics, OTel)          (host authz, native-ACL
                                         (C1, C2, P1-3, P1-4, C3)                                                                      connectors, discovery)
```

Phases 2 and 3 can run in parallel with two engineers; they share only the config loader (C1 first).

### Milestone 1: Trustworthy core (first implementation milestone) · ~3–4 engineer-weeks

**Goal:** every existing promise is actually true and safely upgradable, before anything new is built on it.

**Progress (2026-12-03, uncommitted working tree):**
- **Done:** P0-3, P0-4 (new: source removal), P0-1, P1-1, P0-2, G0 and C0. **Milestone 1 is complete.**
- **Still pending:** PostgreSQL concurrency and migration tests, which run in CI only (not yet executed).

| ID | Task | Size | Acceptance criteria |
| --- | --- | --- | --- |
| **P0-3** (new, LB) | **Policy revocation for unchanged content.** Short-term fix ahead of G2: (a) the `not_modified` path recomputes `access` from current config; (b) on startup and config reload, compute a policy hash over sources/path rules; if it differs from the stored hash, recompute `access` for every resource of the affected sources **without fetching content**; (c) correct the misleading comment at `sync.py:329` | S | The reproduction (index public → restrict → re-sync without content change) returns no hits for anonymous users. The same applies after a restart with no sync at all. Covered by a new `security` test. Recompute of 10k resources completes in under 5 s on SQLite |
| P0-1 | Crawler redirect SSRF + header leak · **done** | S | Audit acceptance criteria (met: `test_crawler_ssrf.py`) |
| **P0-4** (new, LB) · **done** | Source removed from configuration: its indexed content is hidden from every retrieval path (kept on disk, restored by re-adding) | S | `test_source_removal.py` |
| P1-1 · **done** | Alembic migrations, 0.1 baseline, `webmind migrate` | M | Audit acceptance criteria; also stores the policy hash table used by P0-3 |
| P0-2 · **done** | Sync lease + stuck-job reaper | M | Audit acceptance criteria (met on SQLite; PostgreSQL in CI) |
| **G0** (new) · **done** | `webmind policy explain` on the **current** model: given roles/attributes/user and a resource URI or dataset/column, print the decision and the rule that decided it | S | Explains each persona/resource cell of the demo access matrix (`verify_access_matrix.py`) identically to the live API |
| C0 (new) · **done** | Reserve top-level `version: 1` and `policy_model: 1` config keys (accepted, defaulted, documented) | S | Old configs load unchanged; new keys validated |

**Exit criteria:**
- All 0.1 tests and the new security tests pass on SQLite and PostgreSQL.
- An existing 0.1 data directory upgrades with `webmind migrate` and answers identically.
- `docs/status.md` and the audit documents record the fixes.

### Phase 2: Identity and governance v2 · ~4–5 engineer-weeks · LB

| ID | Task | Size | Acceptance criteria |
| --- | --- | --- | --- |
| G1 · **done 2026-12-05** | **Identity:** per-tenant identity providers (`security.tenants.<id>.identity.providers`): JWKS from URL or file with bounded cache, `kid` refresh with a rate limit, explicit asymmetric algorithm allowlists, issuer/audience binding to one tenant, claim mapping (claim names or JSON pointers, `role_map`, groups, email/name, trusted attributes, required claims), shared-key migration per tenant, `webmind auth validate/verify`, doctor checks. **Deviations:** no OIDC discovery (explicit `jwks_url`, by design); no hierarchical attribute normalisation; one provider binds to one tenant | M | Tested with real RSA/EC keys and JWKS (SQLite and PostgreSQL): replay, wrong iss/aud/alg/signature/kid, expiry, rotation, outages, claim edge cases; G2/G3 decisions equal for equivalent principals |
| G2 · **done 2026-12-04** | **Policy model 2 + compiler:** statements (allow/deny, subjects incl. users, `exact`, resources incl. paths/labels/datasets/columns, actions, rows with `any/all`, `eq/in/prefix/between`, `when.date_window`, `except`, `expires`, `reason`); role closure; immutable compiled bundle with `policy_version`; **query-time evaluation over resource descriptors with SQL pushdown** (absorbs audit P2-4, structurally fixes N1); audit records `policy_version` + deciding statement; v1 → v2 compilation; `webmind config upgrade --policy-model 2` | L | Every cell of the GOVERNANCE_MODEL §5 table passes as a test; v1 configs produce identical decisions to 0.1 on the existing 51 security tests; precedence/expiry/except tests; 50k-resource pre-filter < 50 ms p95; no unbounded `IN` lists |
| G2 notes | Delivered:
- `policy_model: 2`, statements, inheritance with cycle rejection, structured conditions, statement row and field scopes.
- Query-time document rules, native ACL metadata (migration 0003), the host authorization callback.
- `policy explain|show|validate|simulate|diff`.

Deviations, documented in GOVERNANCE_MODEL §0:
- Exemptions stay exact-role.
- The host callback is configured per source/dataset.
- Statements were global in G2; G3 adds per-tenant blocks.

Remaining for G4: admin policy API, `who`. | | Tests: `tests/security/test_governance_v2.py` (48), PostgreSQL end-to-end, model 1 differential (145 live decisions identical) |
| G3 · **governance done 2026-12-04** | **Per-tenant governance:** `security.tenants.<id>.{roles, policies}` with the shared `security.roles` as the base for tenants without their own; deny-only `all_tenants` baselines; mandatory, configured tenant context; S14 fixed in tenant mode. **Not done:** per-tenant `issuers`/`attributes` (needs G1 claim mapping) and the tenant-scoped admin capability (audit P2-13) | M | Two tenants with conflicting role names resolve independently (tested, SQLite and PostgreSQL); cross-tenant references rejected; tenant admin isolation still open |
| G4 | **Access Studio CLI/API:** `policy lint/explain/simulate/who/diff`, `personas.yaml`, `/v1/admin/policy/*` | M | Simulator ≡ live path for all fixtures; `diff` lists gained/lost resources and fields per persona; lint catches unknown refs, shadowed allows, expired grants, missing reasons, sensitive public columns |

### Phase 3: Connections and configuration engine · ~5–6 engineer-weeks · LB

| ID | Task | Size | Acceptance criteria |
| --- | --- | --- | --- |
| C1 · **done (core) 2026-12-03** | **ConfigService:** load (file + `webmind.d/` fragments + `!include` policies + env overrides) → validate → semantic checks → plan (diff, re-index/restart flags) → atomic apply with history → hot reload; `webmind plan/apply`, `/v1/admin/config/*` | M | One code path used by CLI, API and `serve` (asserted by test); fragment conflicts name both files; apply is atomic under a simulated crash; hot reload of policies/assistant without dropped requests |
| C1b (new) | **Deferred from C1:** hot reload (atomic swap of policies/roles/assistant settings in a running server without dropped requests) and HTTP `POST /v1/admin/config/apply`. C1 delivered load/fragments/`!include`/env overrides/validate/semantic checks/plan/atomic apply with history, `webmind config`, and read-only admin endpoints. Hot reload changes the live authorization path, so it needs its own design (request draining, `ensure_access_current` on swap) | M | A policy edit applied over HTTP takes effect for new requests while in-flight requests finish on the old bundle; no request fails during the swap; the audit records the bundle version |
| C2 | **Secrets:** `secret://` references, `env`/`file` providers, `webmind.secrets` plugin group, write-only API (`{set, fingerprint}`), redaction everywhere, credential-looking literals rejected in production | S | Grep-style test: secret values never appear in plan, diff, logs, audit, `doctor --json` or API responses |
| C3 | **Connection tests:** `webmind connections add/test/list`, `/v1/admin/connections/*`; per-type checks from ONBOARDING_UX §3 (incl. read-only privilege inspection, never write probes) | M | Each documented failure state produces its documented message in tests |
| P1-3 | Plugin registry + contract test kit (extended scope) | L | Audit criteria + a vector-store plugin returning a foreign id is dropped and audited |
| P1-4 | Database + HTTP-JSON sources with `native_acl` | M | Audit criteria + native ACL removal upstream hides the item after the next sync |
| C4 | **Guided setup:** `webmind init` wizard (TTY + non-interactive flags), `webmind integrate <target>` snippet generator and `--check <url>` | M | Wizard transcript tests; every generated snippet is executed or parsed in CI (README-test pattern) |

### Phase 4: Release 0.2.0 · ~3 engineer-weeks · LB items marked

| ID | Task | LB |
| --- | --- | --- |
| X1 | Error contract `{error:{code,message,request_id}}` + `X-Request-ID` (audit P2-9, promoted) | **LB** |
| P1-6 | Retention, erasure, data inventory | **LB** |
| P1-2 | Registry publication (npm name resolved), Trusted Publishing, CHANGELOG, `py.typed`, `openapi.json` snapshot | **LB** |
| P1-7, P1-8, P1-9, P1-10 | Rate limiting, provider resilience, quality gates, real-model baseline | recommended |

**0.2.0 release criteria:**
- All LB tasks are done.
- The `security` marker is green, including the new governance and plugin tests.
- The fresh-runner registry smoke test passes the end-to-end journey in §3.

### Phase 5: Product surfaces · post-0.2

| ID | Surface | Smallest useful UI | Size |
| --- | --- | --- | --- |
| U1 | Setup UI (Connection Hub + Integration Hub pages) | `serve --setup`, localhost-only one-time token, static assets built with the existing TS toolchain (no new UI framework), calls the Admin API only | L |
| U2 | Access Studio explorer | Read-only policy browser + persona "view as" simulator + diff viewer; editing stays in files/PRs | M |
| U3 | Operations Console | Status page (sync jobs, errors, index size, recent denials, migrations); audit P2-1/P2-2/P2-3 (JSON logs, `/metrics`, OTel extra) | M |

### Phase 6: Host-authorization integration and advanced · 0.3+

| ID | Task | Note |
| --- | --- | --- |
| H1 | Host authorization callback (`webmind.authz`, HTTP contract in INTEGRATION_CONTRACT §3), narrowing-only, fail-closed, batched, cached; `webmind authz-callback test` | M. Acceptance: timeout/malformed/extra answers → deny; cannot widen; p95 overhead < 350 ms with a 300 ms budget |
| H2 | Native-ACL connectors (SharePoint, Google Drive, Confluence) as separate plugin packages | Uses P1-3 + P1-4 contracts |
| H3 | Policy-discovery assistant (persona crawl or route manifest → **draft** rules → `policy diff` → human approval) | Suggestion-only; never enforced automatically |
| H4 | Delegated live queries (token exchange) for HTTP tools | Requires RFC 8693 support at the host IdP |
| — | Remaining audit P2/P3 items | Unchanged |

**Why host authorization is Phase 6, not earlier:**
- The configured policy engine with claim mapping (G1–G4) and native ACLs (P1-4) covers the large majority of deployments, deterministically and offline.
- H1 adds an availability dependency and latency, and it is only needed when per-item permissions live solely in the host application.
- The contract is designed now (narrowing-only, a condition inside policy statements), so adding it later requires no schema break.

## 3. End-to-end customer journey (0.2.0 target, acceptance test for the release)

Acme Engineering has an existing Next.js app with Entra ID login, a PostgreSQL product database, a Markdown
engineering handbook in Git, and a local Ollama server.

```bash
pip install webmind                                   # registry install, no clone
webmind init --non-interactive \
  --llm ollama --model llama3.2 --embeddings ollama:nomic-embed-text \
  --auth oidc --issuer https://login.microsoftonline.com/<tenant>/v2.0 --audience api://webmind
webmind connections add files --id handbook --path ./handbook --access roles=intern
webmind connections add database --id projects --url secret://env/PROJECTS_RO_URL --mode analytics,index
webmind connections test --all                        # read-only role confirmed, JWKS keys listed, model test OK
$EDITOR policies/acme.yaml                             # customer roles: intern … engineering_head, hr_manager, finance_head
webmind policy lint && webmind policy simulate --as sde_2 "project budgets by department"
webmind policy diff --against HEAD~1                   # reviewed in the PR
webmind migrate && webmind index && webmind serve
webmind integrate token:nextjs                         # forwards the user's Entra token (OIDC pass-through)
webmind integrate react                                # <WebMindProvider endpoint=… tokenUrl=…><WebMindFloating/></…>
```

**Verified outcomes (release smoke test, with a mock IdP and fixtures):**
1. An intern asks about incident runbooks and is denied, with the reason; the audit shows statement `incidents-no-interns` and `policy_version`.
2. An SDE-2 charts projects by status and only sees their projects; asking for budgets says the field is not available.
3. The Engineering Head sees all budgets.
4. The handbook's `incidents/` folder is restricted to SDE-1+ in a PR. With no file change and no re-index, the intern loses access on the next query (P0-3/G2).
5. `webmind users forget acme u-1042` removes that user's conversations, exports and metrics.
6. No step required cloning WebMind, copying users, exposing a secret to the browser, or running Docker.

## 4. First implementation milestone: recommendation

**Start with Milestone 1, "Trustworthy core":**
- P0-3 (revocation fix);
- P0-1 (SSRF);
- P1-1 (migrations);
- P0-2 (sync lease);
- G0 (`policy explain` on the current model);
- C0 (version keys).

That is about 3–4 engineer-weeks.

**Rationale:**
- It closes the two High-severity defects. One of them (P0-3) directly undermines the governance product being designed.
- It creates the migration framework that every later schema change (policy versions, leases, descriptors, retention) needs.
- `explain` becomes the verification tool for all governance work that follows.

It adds no new product surface, so nothing built afterwards inherits an unsafe or un-upgradable foundation.

## 5. Effort summary

| Block | Estimate | Cumulative (one engineer) | Two engineers |
| --- | --- | --- | --- |
| Milestone 1 | 3–4 wk | 4 wk | 3 wk |
| Phase 2 (governance) | 4–5 wk | 9 wk | parallel with Phase 3 |
| Phase 3 (connections/config) | 5–6 wk | 15 wk | ≈ 9 wk total |
| Phase 4 (release) | 3 wk | **≈ 18 wk to 0.2.0** | **≈ 12 wk** |

This replaces the audit's 8–10 week estimate, which did not include the governance v2, config-engine and
onboarding requirements added in this product definition. A smaller "0.2 = Milestone 1 + Phase 4 only" release
remains possible (about 7 weeks), but it would publish the 0.1 governance model and require `policy_model: 2` to
follow as an opt-in in 0.3. The C0 version keys make that path backward-compatible if chosen.
