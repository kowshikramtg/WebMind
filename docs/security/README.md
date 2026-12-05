# Security model

## Principles

1. **Identity comes from the host application** as a signed JWT. WebMind never trusts
   identity from the model or unsigned request fields. Invalid tokens are rejected, never
   downgraded to anonymous.
2. **Authorization is deterministic and happens first.** `PolicyEngine` computes capabilities
   (RBAC with inheritance) and evaluates resource/dataset rules (roles, attributes, tenant).
   Retrieval pre-filters by the allowed resource ids inside the search query, so restricted
   text is never scored, returned or sent to an LLM.
3. **The model proposes, WebMind disposes.** A plan is just tool names and arguments. Every
   tool call is validated and checked against the caller's capabilities in
   `ToolRegistry.execute`. A model cannot add capabilities or widen a query.
4. **No model-written SQL.** Typed specs are compiled by `DatasetRegistry` to parameterized
   `SELECT`s using only configured columns. Tenant, row-level and date-window filters are
   appended unconditionally. Sessions are read-only at the driver (SQLite `mode=ro`,
   `query_only`; PostgreSQL/MySQL read-only transactions), with timeouts and row caps.
   Still give WebMind a read-only database role.
5. **Read-only is technical.** Connectors have no write methods; the config rejects
   `read_only_default: false`; write-like requests are refused and audited. The only
   things WebMind writes are its own index, audit log and expiring export files.
6. **Defense in depth.** Column-level access rules cover every use of a field (select, filter, group, aggregate, order, date range), so a hidden field cannot be probed through filters. Public analytics is a deliberate, per-dataset, per-field opt-in. Retrieved rows are re-checked against the principal after loading.
   Conversations are bound to tenant + user and store only questions and the last query
   spec, never earlier answers, and every follow-up is re-authorized.

## Hardening already in place

Object keys cannot escape the store root; the filesystem connector refuses paths and
symlinks outside its root; the crawler stays on one host, honors robots.txt, caps response
size and refuses sitemap DTDs; exports neutralize spreadsheet formulas and are owner-only with
a uniform 404; the widget renders server text with `textContent` and allows only http(s)
links; webhook and admin keys use constant-time comparison; responses carry
`nosniff`, `no-referrer`, `X-Frame-Options: DENY`, `Cache-Control: no-store`; secrets are
`SecretStr` and never logged; there is no telemetry.

## Prompt injection

Source text is wrapped as numbered, untrusted sources, and the system prompt says to ignore
instructions inside them. This reduces risk but is not a guarantee: a successful injection
can change the *wording* of an answer. It cannot change *what data is accessible*, because
the model never sees data the user can't access and cannot call tools they can't use.
Citations the model invents are stripped.

## Explaining a decision: `webmind policy explain`

`webmind policy explain` answers "why can (or can't) this user see this?" for a document or a dataset field.

It reports:
- **Decision:** ALLOW or DENY.
- **Checks:** every check in the order the live API applies it.
- **Applicable rule:** for documents, where the rule came from (source default or which path rule).
- **Principal:** roles, inherited roles and capabilities, including which role grants the capability.
- **Row scope:** for datasets, the row filters and the exact SQL condition every query of that kind adds.

```bash
webmind policy explain --anonymous --resource internal/staff-handbook.html
webmind policy explain --user dana --role employee --attr department=research --resource research-report-q1-2026.pdf
webmind policy explain --user alice --role reviewer --attr department=engineering \
    --attr review_from=2026-01-01 --attr review_to=2026-06-30 --dataset projects
webmind policy explain --user sam --role student --dataset projects --column budget --action analytics --json
webmind policy explain --token "$JWT" --resource about.html     # verify a real host-application token
```

**Options:**
- Exactly one identity: `--user` (with `--tenant`, repeatable `--role`, repeatable `--attr key=value`; a repeated key becomes a list), `--anonymous`, or `--token` (verified exactly as the API verifies it).
- One target: `--resource` (document URI or public URL; `--source` if the URI exists in several sources) or `--dataset` (`--column` optional).
- `--action`: the capability exercised. The default is `documents:read` for documents and `records:read` for datasets; `analytics` explains aggregates, whose row filters can differ.

**Exit codes:** `0` ALLOW, `1` DENY, `2` invalid input (for example a token that fails verification, or roles without a `--user`).

**Guarantees:**
- **Same decision as the API.** The command evaluates nothing on its own: it calls the functions the API uses (token verification, capability checks, the per-resource decision shared by search, chat, navigation, listing and direct reads, and the dataset `authorize`/field/row-scope code).
- **Tested against the live API.** Tests compare it with the live API for every persona and target of the demo access matrix.
- **Fail-closed identity.** Missing claims are never filled in: roles without a user id are refused, unknown roles grant nothing, and a missing attribute never matches.
- **Tenant isolation.** Lookups are confined to the principal's tenant. A document or dataset of another tenant is reported exactly like one that does not exist, and none of its rules, URLs or titles appear in the output.

## Policy model 2: managing and checking policies

```bash
webmind policy show                     # roles (inherited roles, capabilities), rules, statements, host check
webmind policy validate                 # schema + semantic checks before activation (exit 1 on errors)
webmind policy simulate --user tom --role intern --attr department=engineering   # every decision for one identity
webmind policy diff --policy-model 2 --personas personas.yaml   # what switching this file to model 2 changes
webmind policy diff --against candidate.yaml                    # what another file changes
webmind policy show --tenant acme                               # tenant governance: one tenant's effective policy
webmind policy validate --tenant acme                           # its statement counts and findings
webmind policy simulate --tenant acme --user ann --role editor  # tenant mode: --tenant is required
webmind policy explain --tenant acme --user ann --role editor --dataset acme_projects
webmind policy diff --against candidate.yaml --tenant acme      # only this tenant's personas
```

- **`explain`:** shows every rule, statement, native ACL and host callback step that produced the decision, with the precise denial reason.
- **`simulate` and `diff`:** use the same live functions. `diff` compares documents, datasets, fields **and row scopes**, and is read-only: it never calls the host callback and never writes. A personas file is a YAML list of `{name, user, roles, attributes, tenant}` (`anonymous: true` for visitors). Without one, `diff` uses one persona per role, which cannot exercise attribute rules.

## Identity providers (G1)

Each tenant can trust its own identity providers (JWKS, issuer/audience binding, algorithm allowlist, claim mapping).
Tokens are verified with that provider's keys only, and the tenant is bound by configuration. Provider failures
reject the token; there is never a fallback to the shared key. See [IDENTITY.md](IDENTITY.md).

```bash
webmind auth validate --fetch                    # providers per tenant, claim mappings, keys (no secrets printed)
webmind auth verify --token-file token.txt       # the canonical principal a token produces, or why it is rejected
webmind policy explain --token "$(cat token.txt)" --resource handbook.html   # what that principal may do
```

## Known limitations (0.1.0)

- Rate limiting is in-memory and per process.
- Anonymous visitors share the public corpus; a conversation id is unguessable but anonymous
  conversations are not identity-bound beyond that.
- Retained historical versions are not queryable, but they remain in object storage until
  retention removes them.
- PostgreSQL row-level security is not used; isolation is enforced in application queries.
- Audit events are in the same database as the data (no tamper-evidence).
- Dependency vulnerability scanning runs in CI (`pip-audit`), not as a gate on installs.

Report vulnerabilities privately: see [SECURITY.md](../../SECURITY.md).
