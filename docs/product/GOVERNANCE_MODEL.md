# WebMind: Governance Model

Status: design 2026-12-02 · **policy model 2 implemented 2026-12-04 (G2)**. The implementation notes below
state where the implementation differs from the original design in §2–§9.

## 0. Implementation (G2, 2026-12-04)

| Topic | As implemented |
| --- | --- |
| Enabling | Top-level `policy_model: 2`. Model 1 rejects v2-only keys (`security.policies`, `security.host_authorization`) instead of ignoring them |
| Where statements live | Without tenant governance: `security.policies` (a list), split across `webmind.d/` fragments or `!include` files if wanted. With `security.tenants` (G3): `security.tenants.<id>.policies` per tenant, plus explicit `scope: all_tenants` deny-only baselines in `security.policies` |
| Evaluator | `security/governance.py`. One evaluator per model: model 1 keeps `PolicyEngine.can_access`; model 2 reuses it with the principal's role closure for rules, then adds statements, native ACL and the host callback |
| Precedence | Tenant → resource state/configured source → capability (callers) → rule (current config, inherited roles) and statements: a matching **deny** denies; otherwise a rule **or** allow is required; default deny → native ACL → host callback. Order-independent |
| Inheritance | Applies to rules and statement subjects (`exact: true` opts out). **Exemptions stay exact** (`unless_roles` and a deny's `except.roles`): inheriting an exempt role (reviewer → employee) must not lift a row restriction. This deliberately differs from §2, and is covered by a regression test |
| Conditions | `attribute` + `eq` / `in` / `prefix` / `exists`, against a literal `value` or a document `label`. No expressions; a missing attribute never matches |
| Rows | Union of allow scopes (an allow without `rows`, including the dataset rule, admits every row) minus deny scopes; existing `row_filters`/`date_window` still apply. Missing attribute: an allow scope admits nothing; a deny scope removes everything |
| Fields | A field is protected if it has an `access` rule or an `allow` statement names it; a matching deny always hides it; every query part (select, filter, group, aggregate, order, date range) uses the same check |
| Query time | Document rules are re-derived from the current configuration on every request; the stored snapshot is not read. Configuration changes apply on restart (there is no hot reload until C1b), with no re-index |
| Native ACL | `<meta name="webmind:acl:users|groups">` and `webmind:label:*` in HTML, stored in `resources.native_metadata` (migration `0003`). Narrowing only. Groups come from the principal's `groups` attribute |
| Host callback | `security.host_authorization`, per source/dataset (instead of `when.external` per statement). It is only asked about resources policy already allowed; batched, HMAC-signed, bounded timeout, positional answers; any failure denies; not cached; audited as `host_authz` |
| Management | `webmind policy explain | show | validate | simulate | diff` (CLI). The `/v1/admin/policy/*` API and `personas.yaml` conventions remain G4 |
| Tenants (G3, 2026-12-04) | `security.tenants.<id>.{roles, policies}`. Roles resolve in the principal's tenant namespace only (own `roles`, else the shared `security.roles`); same names in two tenants are independent roles. Cross-tenant inheritance, statement, rule and exemption references are rejected; unscoped global statements are rejected; `all_tenants` statements may only deny. The tenant comes from the verified token only: in tenant mode it is mandatory and must be configured (401 otherwise). Unknown tenants are denied everything. Another tenant's dataset is "unknown" (S14). Policy tools take `--tenant` |
| Not implemented | Per-tenant issuers and claim mapping/JWKS (G1), a tenant-scoped admin identity (the admin API still uses one static key), `who`/lint as an API (G4), `between` row predicates, statement-level `when.external` |

## 1. Today's model (facts) and the gaps that matter

**Today (0.1):**
- Roles are a single global map `security.roles: {name: {capabilities, inherits}}`.
- Sources, path rules, datasets and columns carry an `AccessRule`:
  - `visibility: public | restricted`;
  - `roles` — any-of;
  - `attributes` — every key must match one of the listed values.
- Datasets add `row_filters` (`column == principal.<attribute>`, with `unless_roles` exemptions and `applies_to`) and an attribute-driven `date_window`.
- `PolicyEngine.can_access` is deny-by-default and checks the tenant first.
- Capabilities gate actions; access rules gate data.

That foundation is sound and stays. The gaps below are measured against the requirements:

| # | Gap | Evidence | Effect |
| --- | --- | --- | --- |
| G1 | **Policy tightening does not reach unchanged, already-indexed content** | Reproduced 2026-12-02: a public file is indexed, a `path_rule` restricts it to role `hr`, re-sync; anonymous retrieval still returns it. It disappears only after the file content changes. Cause: resource ACLs are snapshotted at ingest (`sync.py:320`); the `not_modified` path (`_touch`, `sync.py:262`) never refreshes `access`. The comment "policy changes apply without re-indexing" (`sync.py:329`) holds only for fetched-but-identical content | **Revocation silently fails.** Security defect: P0-3 |
| G2 | Role inheritance applies to capabilities only, not to access rules | `can_access` compares `rule.roles` with the token's raw `principal.roles` (`policy.py`); the demo config works around it by listing `[employee, reviewer, manager, admin]` on every rule | Hierarchies such as Intern < SDE-1 < … < Engineering Head must be repeated by hand; error-prone (fails closed, so not a leak) |
| G3 | Roles are global, not per tenant | `SecurityConfig.roles` is one dict | Two organizations cannot define their own role sets |
| G4 | No explicit deny, exceptions, per-user grants or expiry | `AccessRule` has no effect/subject-user/expires fields | Common governance requests ("everyone in Engineering except interns", "grant Alice until March") are inexpressible |
| G5 | Row rules are equality-only and always conjunctive | `RowFilterConfig.equals_attribute` | No "rows where `project_id` ∈ my projects", and no "owner = me OR department = mine" |
| G6 | Fixed claim names; no group → role mapping | `roles_claim`, `attributes_claim` | IdP groups (`eng-sde2`, GUIDs in Entra ID) cannot be mapped to customer roles without a custom token endpoint |
| G7 | No explain, simulate or diff | — | Admins cannot verify a policy before or after applying it |
| G8 | Audit does not record which policy version decided | `security/audit.py` | Decisions cannot be reproduced after policy edits |

## 2. Entities

```
Tenant (organization)          hard isolation boundary; own roles, policies, sources, datasets, issuers
 ├─ Attribute schema           declared attribute names + allowed values (department, team, projects, campus…)
 ├─ Roles                      customer-defined; hierarchical (inherits); grant capabilities
 ├─ Policies                   allow/deny statements over subjects × resources × actions (+ rows, fields, conditions)
 ├─ Resources                  documents (source, path, labels, native ACL), datasets, columns, tools
 └─ Principals                 derived per request from verified identity claims (never stored as a directory)
```

| Entity | Defined by | Stored in WebMind? |
| --- | --- | --- |
| Tenant | Config (`tenants:`), selected by a verified token claim and bound to an issuer | Config |
| User | The customer's IdP/app | **No.** Only `user_key` on conversations, exports and audit |
| Department / team / project | Principal **attributes** from claims (multi-valued). Optional hierarchy paths (`engineering/payments`) | Declared in the attribute schema for validation and UI pick-lists; values come from tokens |
| Role | Customer config, per tenant | Config |
| Group | IdP claim, mapped to roles or kept as an attribute (`groups`) for native-ACL matching | No |
| Resource | Connectors (documents with `source`, `uri`, `labels`, optional `native_acl`), config (datasets/columns/tools) | Descriptors in the index |

Departments, teams and projects are attributes rather than WebMind objects. The customer's IdP or app already
owns them; mirroring them would create a second directory to keep in sync, which conflicts with "don't migrate
users into WebMind".

## 3. Policy language (policy model v2)

v2 is **additive**. Every 0.1 configuration remains valid and compiles into the same internal form (§7).

```yaml
policy_model: 2                         # top-level key (C0). Absent = 1 (0.1 semantics, see §7); 2 is not implemented yet
security:
  tenants:
    acme:
      issuers: ["https://login.acme.example/"]     # tokens for tenant acme must come from here
      attributes:                                   # attribute schema (validation + pick-lists)
        department: { values: [engineering, hr, finance], hierarchical: true }
        projects:   { multi: true }
        level:      { values: [intern, sde1, sde2, sde3, head] }
      roles:
        employee:         { capabilities: [chat, search, navigate, "documents:read"] }
        intern:           { inherits: [employee] }
        sde_1:            { inherits: [intern],  capabilities: ["records:read", analytics] }
        sde_2:            { inherits: [sde_1] }
        sde_3:            { inherits: [sde_2],   capabilities: [export] }
        engineering_head: { inherits: [sde_3],   capabilities: [reports] }
        hr_manager:       { inherits: [employee], capabilities: ["records:read", analytics, export] }
        finance_head:     { inherits: [employee], capabilities: ["records:read", analytics, export, reports] }
      policies: !include policies/acme/*.yaml
```

A policy statement:

```yaml
- id: eng-wiki-read                     # unique per tenant; appears in explain output and audit
  description: Engineers read the engineering wiki
  effect: allow                         # allow | deny
  subjects:                             # match = user listed  OR  (role matches AND every attribute matches)
    roles: [intern]                     # any-of; includes inheritors => intern, sde_1, sde_2, sde_3, engineering_head
    exact: false                        # true = only the listed roles, not their inheritors
    users: []                           # user ids (individual grants), matched regardless of roles/attributes
    attributes: { department: engineering }   # all listed keys must match (prefix match if hierarchical)
    authenticated: true                 # or `anonymous: true` for public statements (same as 0.1 AccessRule)
  resources:
    sources: [eng-wiki]                 # and/or: paths (regex), labels, datasets, columns, tools
    paths: ["^handbook/", "^runbooks/"]
  actions: ["documents:read"]           # capabilities this statement covers (default: all data-read actions)
  rows:                                 # datasets only: row predicate(s), principal-relative
    any:
      - { column: department, op: eq, principal: department }
      - { column: owner_id,   op: eq, principal: user_id }
      - { column: project_id, op: in, principal: projects }
    applies_to: all_queries             # or protected_fields (0.1 semantics)
  when:                                 # optional extra conditions
    date_window: { from: access_from, to: access_until }
    external: host-docs                 # host authorization check (narrowing only, §8)
  except: { users: [u-778] }            # deny statements only: carve-outs
  expires: 2027-03-31                   # grants/exceptions; expired statements are ignored and reported by lint
  reason: "Q1 planning, approved by CTO (ENG-42)"   # required when users/expires is set
```

**Operators are deliberately few:**
- **Row predicates:** `eq`, `in`, `prefix` (for hierarchical paths), `between` (dates), each with a literal or a principal reference.
- **Combinators:** `any` and `all`.

There are no free-form expressions and no CEL/Rego in core. This keeps evaluation compilable to SQL, explainable,
and safe to edit in a UI. A Rego/Cedar adapter can be a plugin if a customer insists on one.

## 4. Evaluation and precedence (deterministic)

Each request is evaluated in a fixed order. A step stops the evaluation and denies when it fails.

1. **Invariants:**
   - a valid token, or anonymous access allowed;
   - the tenant resolved and bound to the token's issuer;
   - read-only source access.
   - No policy can change these.
2. **Capability gate:** the action (for example `records:read`) must be among the principal's capabilities, which are the union over the role closure.
3. **Resource decision.** For each candidate resource, dataset or column:
   1. If any **deny** statement matches (subject ∧ resource ∧ action, not exempted by `except`, not expired), the result is **deny**. Deny overrides allow.
   2. Otherwise, if any **allow** statement matches, the result is **allow**. All matching allows are recorded.
   3. Otherwise the result is **deny** (default).
4. **Rows (datasets).**
   - Visible rows = the **union** (OR) of the row predicates of all matching allow statements. An allow with no `rows` means all rows.
   - Deny statements with `rows` remove their rows (AND NOT).
   - Then the `date_window` conditions apply.
5. **Fields.**
   - A column with its own statements is *protected*: it is usable only if a statement naming that column allows it.
   - Unprotected columns follow the dataset decision (today's `ColumnConfig.access` semantics).
   - A protected column used anywhere in a query (select, filter, group, aggregate, order) brings row predicates whose `applies_to` is `protected_fields` into force (today's behavior).
6. **Narrowing checks:** `when.external` and native ACLs (§8) can only turn an allow into a deny.

**Conflict handling:**
- **Multiple roles:** permissions are the union of allows. Any matching deny still wins. Example: an HR Manager who is also SDE-2 gets HR's rows, because HR's allow has no row predicate.
- **User grant versus role deny:** the deny wins. The way to exempt one person is `except` on the deny, which keeps exceptions visible next to the rule they weaken.
- **Statement order is irrelevant**, so the same files in any order give the same decision.
- **Lint reports:**
  - allows fully shadowed by a deny;
  - statements naming unknown roles, sources or columns (this one is an error);
  - expired statements;
  - grants without a `reason`;
  - a `public` dataset that exposes columns without field rules.

## 5. Worked example: Acme (customer-defined roles)

| Policy id | Effect | Subjects | Resources | Rows / fields |
| --- | --- | --- | --- | --- |
| `eng-wiki-read` | allow | role `intern`+ (inheritors), department `engineering` | source `eng-wiki` | — |
| `incidents-no-interns` | deny | role `intern` only (`exact: true`) | `eng-wiki` paths `^incidents/` | except user `u-778` (on-call shadow) |
| `projects-own` | allow | role `sde_1`+ | dataset `projects` | rows: `project_id in principal.projects` |
| `projects-dept-lead` | allow | role `sde_3`+ | dataset `projects` | rows: `department prefix principal.department` |
| `projects-all-heads` | allow | roles `engineering_head`, `finance_head` | dataset `projects` | all rows |
| `budget-field` | allow | roles `engineering_head`, `finance_head` | column `projects.budget` | — |
| `salary-field` | allow | role `hr_manager`; role `finance_head` | column `employees.salary` | HR: all rows; Finance: `department = principal.department` |
| `employees-self` | allow | role `employee`+ | dataset `employees` | rows: `id = principal.user_id`; fields exclude `salary` unless matched above |
| `grant-alice-roadmap` | allow | user `alice` | source `strategy` path `^roadmap-2027` | expires 2027-03-31, reason recorded |

`exact: true` limits the subject to that role only, excluding its inheritors. This is the one escape from the role closure, so that "interns may not" does not also bind SDE-1 and above.

**Simulated outcomes** (`webmind policy simulate`), each traceable to policy ids:

| Principal | "Show incident runbooks" | "Project budgets by department" | "My salary" |
| --- | --- | --- | --- |
| Intern, engineering | denied (`incidents-no-interns`) | denied: no `budget` field allow | own row, `salary` hidden (`employees-self`, `salary-field` not matched) |
| Intern `u-778` | allowed (`eng-wiki-read`; deny excepted) | denied | as above |
| SDE-2, engineering/payments, projects [p1,p7] | allowed | denied (budget protected) | own row only |
| SDE-3, engineering/payments | allowed | denied (budget protected); can count projects in `engineering/payments*` | own row only |
| Engineering Head | allowed | allowed, all departments | own row only |
| HR Manager | denied (not engineering) | denied | all rows incl. salary |
| Finance Head, finance | denied | allowed | salary for finance department rows |
| Anonymous | denied (authentication required) | denied | denied |

These tables become the **governance test fixtures**. P1-G1 requires that the simulator and the live query path
return identical decisions for every cell.

## 6. Explain, simulate, diff

| Tool | CLI | Admin API | Output |
| --- | --- | --- | --- |
| Lint | `webmind policy lint` | `POST /v1/admin/policy/lint` | Errors (unknown refs) and warnings (shadowed, expired, broad public exposure) |
| Explain one decision | `webmind policy explain --as <persona> --resource <selector> --action <cap>` | `POST /v1/admin/policy/explain` | Decision, every matching statement, the deciding statement, row predicate in plain words and SQL form, field verdicts |
| Simulate a question | `webmind policy simulate --as <persona> "<question>"` | `POST /v1/admin/policy/simulate` | Planned tools, reachable resources/datasets/fields, rows predicate. **Runs against the index metadata, returns no content** |
| Who can access | `webmind policy who --resource <selector>` | `POST /v1/admin/policy/who` | Roles, attribute combinations and users (from grants) that would be allowed |
| Diff a change | `webmind policy diff --against <file/git-ref>` | `POST /v1/admin/policy/diff` | Per role/persona: resources, fields and row scopes gained or lost. Required review artifact for PRs |

A **persona** is a named, saved principal (roles + attributes + optional user id) kept in `personas.yaml`. Personas are used by:
- simulate, explain and diff;
- the governance test suite;
- the Access Studio "view as" UI.

They are not users and grant nothing.

The audit log adds `policy_version` (the content hash of the compiled policy bundle) and the deciding statement id to every decision.

## 7. Backward compatibility (0.1 configurations)

**Mapping from 0.1 constructs:**

| 0.1 construct | Compiles to |
| --- | --- |
| `security.roles` (global) | Roles of the default tenant. With `tenants:` present, global roles become a shared base that tenant roles may extend |
| `access: {visibility: public}` | `allow` statement, subjects `anonymous: true` + `authenticated: true` |
| `access: {visibility: restricted, roles, attributes}` | `allow` statement with those subjects; roles matched **exactly** in model 1 (0.1 semantics), **with inheritance** in model 2 |
| `path_rules` (first match wins) | Model 1: a first-match chain is preserved. Model 2: each rule becomes a statement scoped to its pattern, and a source-level default applies only where no path rule matches |
| `ColumnConfig.access` | Field statement (column becomes protected) |
| `row_filters` + `unless_roles` | Allow with row predicate for everyone matching the dataset rule, plus allow without predicate for `unless_roles` |
| `date_window` | `when.date_window` on the dataset allow |

**Migration path:**
- `webmind config upgrade --policy-model 2` rewrites the file and prints a `policy diff` showing any decision that changes.
- The only expected change is role inheritance widening, which is shown explicitly so the owner accepts it.

## 8. Where authorization facts come from: evaluation of host authorization discovery

**The question:** instead of mapping every role to data by hand, could WebMind derive what a user may access from the host application? The candidate sources are:
- what the UI shows;
- backend permission checks;
- user claims;
- API responses.

### 8.1 Options

| Option | How it would work | Reliable? | Secure? | Covers rows/fields? | Verdict |
| --- | --- | --- | --- | --- | --- |
| **A. Front-end observation** | Crawl or render the app as each user; whatever links, pages or buttons are visible defines access | **No.** UI visibility is presentation, not authorization. Hidden menus often guard nothing (the API still serves the data). Visible items can still be refused by the backend. Feature flags, A/B tests, pagination and client-side rendering make the observed set incomplete and unstable | **No.** It requires WebMind to hold and replay user sessions. A UI bug that over-shows becomes a data leak in WebMind. It can't be audited ("why could X see Y?" → "because a button was visible") | No | **Reject for enforcement** |
| **B. Inferring backend rules** (static analysis of host code, probing APIs as users and learning patterns) | Learn rules from code or from 200/403 responses | **No.** It produces inferred rules with no correctness guarantee. Coverage is limited to probed resources, and it breaks silently when the host changes | **No.** Probing APIs with user credentials is itself a risk; inference errors are leaks | Partially | **Reject** |
| **C1. Identity claims** | The host or IdP puts roles, groups, department and projects in the token; WebMind maps claims → roles/attributes | **Yes**: signed, explicit, per request | **Yes**: verified signature, issuer and audience | Via policies | **Core (exists; add mapping)** |
| **C2. Source-native ACLs** | Connectors read the permissions stored *with the data*: share lists, ACL columns, group grants. They are stored as resource descriptors and matched at query time against the principal's user id and groups | **Yes**, for systems that have ACLs. Staleness is bounded by sync interval | **Yes**, if matched deterministically in the engine and refreshed on each sync | Documents: yes. Rows: via owner/ACL columns as row predicates | **Adopt (connector contract)** |
| **C3. Host authorization callback** (policy decision delegation) | For selected sources or datasets, WebMind asks the host backend in one batched, signed call: "may user U read resources r1…rn?" The host answers with its own real backend checks | **Yes**: it reuses the host's actual authorization code (the same code that guards its API) | **Yes, if:** fail-closed, narrowing-only, signed both ways, short cache, bounded latency | Documents: yes. Rows: only as pre-filter keys (e.g. allowed project ids) | **Adopt as optional** |
| **C4. Delegated live queries** | At answer time, a tool calls the host API **with the user's own token** (or a token-exchanged one), so the host enforces | **Yes**, for live data | Needs token exchange (RFC 8693) or short-lived delegated tokens and strict scoping. Content cannot be pre-indexed per user | Yes (host-enforced) | **Later (P3), for live HTTP tools** |
| **D. Configured policy engine (+ Access Studio)** | Customer defines roles, attributes and statements; simulate/explain/diff | **Yes**: deterministic, testable, fast (SQL-compilable) | **Yes**: one auditable authority, default deny | Yes (rows, fields, actions) | **Core (exists; extend to v2)** |

### 8.2 The front-end/back-end mismatch, concretely

| Situation | Front end shows | Backend allows | Option A would… |
| --- | --- | --- | --- |
| "Security by hiding" (menu hidden, API open) | No | Yes | Under-grant (safe but wrong). Worse: teams rely on it, then the UI changes |
| Optimistic UI / stale cache shows a record the user lost access to | Yes | No | **Leak** |
| Admin-only button rendered disabled but present in the DOM | Ambiguous | No | Depends on the heuristic: **leak risk** |
| Data loaded lazily per scroll/page | Partial | Yes | Under-grant, nondeterministic |
| Row-level filtering done by the API | Shows filtered rows only | Rows filtered | Cannot express as a rule; would need per-user snapshots |

**Conclusion:** the backend's decision is the only trustworthy host-side signal, and only when the host states it
explicitly (C2/C3), never when WebMind guesses it (A/B).

### 8.3 Chosen architecture: policy engine as the single decision point, host facts as inputs (hybrid D + C1 + C2 + C3)

```
token (claims) ─► claim mapping ─► Principal{tenant, user, roles*, attributes, groups}
                                         │
config policies (D) ─────────────────────┤
resource descriptors + native ACLs (C2) ─┤──► PolicyEngine ──► ToolRegistry ──► retrieval / analytics
host authorization callback (C3) ────────┘      (decides)         (enforces)
                     narrowing only: can turn allow → deny, never deny → allow
```

**Rules that make the hybrid safe:**
1. **One decision point.** Host facts enter the engine as conditions:
   - a `when.external` check;
   - `resources.native_acl: true` matching;
   - mapped claims.
   They never bypass the engine, so explain, audit and simulate still cover them.
2. **Narrowing only.**
   - An external check or native ACL can restrict what a policy statement allows.
   - Something no statement allows cannot become reachable. A host bug can therefore deny too much, but never expose more than the WebMind policy.
   - Customers who want the host to be the full authority for a source write one broad allow for that source, `when: {external: …}`. That is an explicit, reviewable choice.
3. **Fail closed.** If the callback times out, errors or returns a malformed response, the decision is deny. The UI says some sources were unavailable.
4. **Bounded cost.**
   - One batched call per query, covering the retrieval candidates after the policy pre-filter (default 50).
   - A 300 ms budget, and a per-(user, resource) cache of at most 60 s.
   - Over-fetch so top-k stays full after narrowing.
   - The cache is keyed by policy version and user, and invalidated on token change.
5. **Signed both ways.**
   - Requests carry an HMAC or `private_key_jwt` signature plus a nonce and timestamp.
   - Responses are bound to the request id.
   - Callbacks are configured per source/dataset, never per request.
6. **Native ACL freshness.**
   - Re-synced on every sync. Revocations are reflected within the sync interval.
   - Documents that need instant revocation add a C3 check.

**Why not "pure host" (C3 everywhere)?**
- Every query would depend on host availability and latency.
- Analytics rows and fields can't be checked per item at scale.
- Anonymous and public content would need host calls.
- There would be no offline simulation.

**Why not "pure configured policy" (D only)?**
- Data whose permissions are per-item and owned by the host (sharing in a document system, per-customer records in a SaaS) would have to be duplicated into WebMind config. That is the friction the proposal tries to remove, and it is a real gap.

**Policy-discovery assistant (optional, P3; suggestion only).** The useful part of the original idea is onboarding
speed, and that can be kept safely:
1. In a staging environment, an administrator supplies test personas (tokens).
2. WebMind crawls the host as each persona, or reads the host's route/permission manifest if one exists.
3. It produces **draft** path rules and a coverage report: "these 40 URLs were visible only to `hr_manager`".
4. The drafts go through `policy diff`, and a human approves them.

Nothing discovered is enforced until it is written into policy files and reviewed.

### 8.4 Limitations of the chosen approach

- C2 needs connector support per system. Website crawls have no native ACLs, so path rules or labels are still needed.
- C3 adds latency and an availability dependency for the sources that use it. Hosts must implement one endpoint, but WebMind ships a contract test kit and snippets.
- Row-level host decisions (C3) work only as key lists ("allowed project ids"). Large per-user key sets (more than about 10k ids) should instead become a native ACL column or a claim-mapped attribute.
- Claims are fixed for the token's lifetime (≤ 1 h by default). Role revocation takes effect when the token expires, or immediately when the host also uses C3.

## 9. Enforcement architecture changes required

1. **Query-time ACL evaluation (fixes G1).**
   - Store resource *descriptors* (tenant, source, uri, labels, native ACL) at ingest, never decisions.
   - Compile the current policy bundle into SQL predicates over descriptors, as part of the audit's P2-4 ACL pre-filter, and evaluate complex conditions in Python on the reduced set.
   - A policy change takes effect on the next query, with no re-sync.
2. **Policy bundle compiler.**
   - YAML → validated statements → an immutable compiled bundle (role closure, statement index by resource type, SQL fragments) with a content hash `policy_version`.
   - Hot reload swaps bundles atomically.
   - The audit records the hash.
3. **Claim mapping** in `IdentityVerifier`: claim paths, group → role maps, attribute normalization (lists, hierarchical paths), and the tenant–issuer binding.
4. **Plugin boundary.**
   - Connectors return descriptors and native ACL entries.
   - Query-time plugins (LLM, embedding, vector store) receive only already-authorized candidate ids or text.
   - Vector store plugins must accept an `allowed` filter and are contract-tested to never return ids outside it. Results are re-checked against the allowed set in core regardless.

## 10. Security test obligations (added to the release-blocking `security` marker)

| Test | Proves |
| --- | --- |
| Revocation without content change (G1 probe) | Tightening a rule hides unchanged content on the next query |
| Deny overrides allow; `except` scoping; expiry | Precedence is deterministic |
| Role closure (model 2) vs exact roles (model 1) | Backward compatibility, and inheritance as designed |
| Union of row predicates across roles; deny rows removed | Row semantics |
| Protected field never reachable via filter, group, order or aggregate | Field semantics (extends today's tests) |
| External check timeout/error/malformed → deny; cannot widen | Narrowing-only, fail-closed |
| Native ACL removed upstream → hidden after sync | C2 freshness |
| Vector-store plugin returning a foreign id → dropped by core | Plugin cannot bypass |
| Simulator ≡ live path for every cell of §5 | Explainability is truthful |
| Token for tenant B from tenant A's issuer → 401 | Tenant–issuer binding |
