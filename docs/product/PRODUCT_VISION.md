# WebMind: Product Vision

Status: design · 2026-12-02 · Builds on [the engineering audit](../audit/README.md) (commit `ec1e3f3`)

## 1. Product definition

**WebMind is a self-hostable, integration-first intelligence and access-governance layer for existing
applications.** Customers bring:
- their application,
- their data where it already lives,
- their identity system,
- their AI provider,
- their organizational rules.

WebMind adds grounded answers, search, navigation and permission-correct analytics, and embeds them into the
product with a short snippet.

Three commitments define it:

1. **Bring your own everything, move nothing.**
   - Users stay in the customer's identity provider.
   - Data stays in the customer's databases, sites and stores.
   - Models run wherever the customer chooses (local Ollama, a gateway, a vendor API, or none).
   - WebMind holds only derived indexes, audit records and short-lived exports.
2. **Authorization is deterministic and customer-defined.**
   - Customers define their own roles, departments, projects and rules. WebMind ships no business roles.
   - Every data access passes the identity → policy → ToolRegistry path.
   - Models and plugins never decide or bypass access.
3. **Local-first, infrastructure-optional.**
   - One process with SQLite runs on a laptop with no network.
   - PostgreSQL/pgvector, object storage, a worker process, OIDC and telemetry are opt-in upgrades.
   - None of them is a prerequisite.

**What WebMind is not:**
- an identity provider or user directory;
- a data warehouse or a system of record;
- a generic agent framework;
- a hosted SaaS that receives customer data.

## 2. Who it is for

| Persona | Goal | What they touch |
| --- | --- | --- |
| **Application developer** | Add an assistant to an existing app in an afternoon | `pip install`, `webmind init`, a token endpoint, the widget/React snippet |
| **Platform / IT administrator** | Connect sources, models and SSO; keep it running | Connection Hub (CLI/API/setup UI), Operations Console, YAML in Git |
| **Security / data-governance owner** | Prove who can see what; approve exceptions | Access Studio (policy files, explain, simulate, diff), audit log |
| **End user** (visitor, student, employee) | Ask questions; get answers limited to what they may see | Widget / React UI |

## 3. Deployment archetypes (all first-class)

| Archetype | Identity | Typical data | Tenancy |
| --- | --- | --- | --- |
| Public website / docs | Anonymous; optional login | Website crawl, Markdown/PDF | Single |
| Dynamic data platform (catalog, course listings, directory) | Anonymous + app login | Database rows, HTTP/JSON APIs | Single |
| Authenticated enterprise app | OIDC (Entra ID, Okta, Keycloak) or app JWT | Files, wiki exports, databases, analytics tables | Single org, many departments |
| University system | SSO via OIDC (Shibboleth bridges) | Websites, handbooks, course/record databases | Single org, faculties as attributes, or one tenant per campus |
| Multi-tenant product (B2B SaaS embedding WebMind) | The SaaS's own JWT/OIDC | Per-customer data | One WebMind tenant per customer organization |

## 4. Product surfaces

Each surface is first an **API + CLI**, which is the contract. It gets a minimal UI only where a UI removes real friction.

| Surface | Purpose | Foundation (first) | Smallest useful UI (later) |
| --- | --- | --- | --- |
| **Connection Hub** | AI providers, data sources, storage, identity providers, secrets, connection tests | `webmind connections add/test/list`, `POST /v1/admin/connections/test`, config validate/plan/apply | Setup wizard pages in a localhost-only setup UI |
| **Access Studio** | Roles, attributes, policies, grants, exceptions; preview, simulate, explain, diff | Policy files, `webmind policy lint/explain/simulate/diff`, `POST /v1/admin/policy/*` | Read-only policy explorer + persona simulator ("view as SDE-2 in payments") |
| **Integration Hub** | Snippets and contracts for embedding and token issuing | `webmind integrate <target>` prints a verified snippet (widget, React, Python, REST, token endpoint for FastAPI/Express/Django/Next.js) | One page with copyable snippets and a live "test token" check |
| **Operations Console** | Health, sync, audit, metrics, retention, upgrades | `webmind status/maintenance/migrate/backup`, `/v1/health/ready`, `/metrics`, admin audit API | Status page (sync jobs, errors, index size, recent denials) |

The setup UI is a **client of the same configuration engine** as the CLI and API ([ONBOARDING_UX](ONBOARDING_UX.md)).
It never has private validation logic and never stores configuration that YAML cannot express.

## 5. Core user journeys

### J1: Developer, public website (target: under 15 minutes)
1. `pip install webmind` → `webmind init`. The wizard asks for the site URL and LLM choice (Ollama detected, or "none" for extractive answers).
2. `webmind doctor` → `webmind index` → `webmind serve`.
3. Paste `<script src="…/v1/widget.js" data-endpoint="…">` into the site layout.
4. The assistant answers only from public pages, with citations.

### J2: Developer, authenticated app with existing login
1. `webmind init --auth oidc` → enter the issuer URL. WebMind fetches the discovery document, JWKS and claims sample.
2. The claim-mapping step maps IdP groups to customer-defined roles and claims to attributes (`department`, `projects`).
3. The developer adds a token pass-through, or a 10-line token endpoint, from `webmind integrate fastapi|express|nextjs`.
4. The widget shows "Signed in as …". Answers follow that user's permissions.

### J3: Governance owner, defining access
1. Write or edit `policies/*.yaml` (or use the Access Studio explorer to inspect).
2. `webmind policy lint`, then `webmind policy diff --against main`: "this change exposes 23 documents and the `salary` field to role `hr_manager`".
3. `webmind policy simulate --as sde_2 --attr department=payments "show project budgets"` shows the exact datasets, rows and fields reachable, plus the rule that decided each one.
4. The change merges through normal code review, and the hot reload is audited with the policy version hash.

### J4: Administrator, adding a database source
1. `webmind connections add database --id courses`.
2. The connection URL is given as a secret reference. `webmind connections test courses` checks it: reachable, read-only role confirmed, columns discovered.
3. Choose a mode: **index** (rows become searchable documents) and/or **analytics** (semantic-layer dataset). Attach access rules.
4. Sync runs incrementally on the `updated_at` watermark.

### J5: Operator, running in production
- PostgreSQL + pgvector.
- A reverse proxy with trusted proxy headers.
- An optional `webmind worker` process for syncs.
- `/metrics` scraped.
- `webmind migrate` on upgrade.
- `webmind maintenance` applies retention.
- `webmind users forget` handles erasure requests.

### J6: B2B SaaS, multi-tenant
- Each customer organization is a WebMind tenant, with its own roles, policies, sources and signing issuer.
- A token's tenant must match its issuer binding.
- Tenant admins see only their tenant's audit and configuration.

## 6. Authorization philosophy (summary)

One authority decides access: **WebMind's policy engine**, using facts from three places:
1. **Identity claims** from the customer's IdP or app: roles, groups, departments, projects.
2. **Customer-defined policies**: roles, hierarchies, resource/dataset/field/row/action rules, grants and exceptions.
3. **Optional host-supplied decisions**, for data whose permissions only the host application knows:
   - source-native ACLs synced by connectors;
   - a batched authorization callback to the host backend.

Host-supplied decisions can only **narrow** what a policy already permits. Front-end visibility (hidden menus,
disabled buttons) is never treated as authorization. The full evaluation of the "discover authorization from the
host app" approach, with alternatives and the chosen hybrid, is in
[GOVERNANCE_MODEL §8](GOVERNANCE_MODEL.md#8-where-authorization-facts-come-from-evaluation-of-host-authorization-discovery).

## 7. Non-negotiable invariants

1. All data access goes through identity → policy → ToolRegistry.
   - No plugin, model output or UI path reads storage directly on behalf of a user.
2. Default deny.
   - Tenant isolation, authentication validity and read-only source access cannot be overridden by any policy.
3. Policy changes take effect at query time, including for already-indexed content.
   - This is **not true today**; see [IMPLEMENTATION_ROADMAP](IMPLEMENTATION_ROADMAP.md) P0-3.
4. Credentials stay server-side.
   - Secret values are write-only through every interface and never reach browsers, models, logs or audit details.
5. Every access decision is reproducible.
   - The audit log records the policy version that produced it, and `explain` can replay it.
6. Configuration-as-code is the source of truth.
   - UIs produce the same validated configuration, so there is no hidden state.
