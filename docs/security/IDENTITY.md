# Identity architecture (G1): tenant identity providers and claim mapping

Status: implemented 2026-12-05 (policy model 2 with tenant governance). Configuration reference:
[configuration.md § Tenant identity providers](../configuration.md#tenant-identity-providers-g1).

## Pipeline and trust boundaries

```
identity provider ──token──► IdentityVerifier.verify ──► canonical Principal ──► tenant resolution (G3)
                               (one choke point)                                      │
                                                                                      ▼
                                              host callback (narrowing only) ◄── G2/G3 governance engine
```

1. **Token verification** (`security/identity.py`, `IdentityVerifier.verify`) is the only place a token becomes a principal. The HTTP API, the SDK's `verify_token`, `webmind auth verify` and `webmind policy explain/simulate --token` all call it.
2. **Routing:**
   - The token's unverified `iss` selects the providers that declare that exact issuer, and its `aud` narrows them to exactly one. The configuration guarantees an `(issuer, audience)` pair belongs to one provider.
   - Routing decides nothing by itself: the selected provider then verifies the signature, issuer, audience and times.
   - A token whose issuer belongs to a provider is never tried against another provider or the shared key. A failure there is final.
3. **Verification with the provider's own keys only:**
   - Keys come from the provider's JWKS (`security/jwks.py`).
   - The header `alg` must be in the provider's explicit allowlist, which is asymmetric only. This rejects `none`, HS* and algorithm-confusion tokens.
   - A key's declared `alg` must match the token's.
   - `exp`, `iat`, `iss` and `aud` are required, `nbf` is honoured, and clock skew is bounded by `leeway_seconds`.
   - Lifetime is capped (`max_token_lifetime_seconds`), and tokens issued in the future are rejected.
   - A payload with duplicate claim names is rejected, because parsers disagree about which value wins.
4. **Tenant binding:**
   - The principal's tenant is **the tenant whose configuration declares the provider**.
   - If `claims.tenant` is mapped, that verified claim must be present and equal the bound tenant. It can confirm the binding, never change it.
   - A provider can therefore only ever produce principals of its own tenant. Another tenant's keys can never authenticate a user of this tenant: their issuer routes elsewhere, and their signatures fail here.
   - The bound tenant then goes through G3 resolution: it must be a configured tenant.
5. **Canonical principal:** only mapped claims are read.

   | Principal field | Source | Used for authorization |
   | --- | --- | --- |
   | `user_id` | `claims.subject` (string or integer; required) | yes (statements' `users`, native ACL) |
   | `tenant_id` | provider binding (cross-checked by `claims.tenant`) | yes |
   | `roles` | `claims.roles`, through `claims.role_map` when set | yes, resolved in the tenant's role namespace |
   | `attributes.groups` | `claims.groups` | yes (conditions, native ACL) |
   | `attributes.<name>` | `claims.attributes.<name>` | yes (ABAC) |
   | `email`, `display_name` | `claims.email`, `claims.name` | **no** (informational, `/v1/me`) |
   | `identity_provider`, `issuer` | the verifying provider | **no** (informational, audit, `/v1/me`) |

6. **Authorization** is unchanged: the same G2/G3 governance engine, role inheritance, exact-role exemptions, row/field scopes and host callback. A provider grants nothing by itself. Its values become roles only in the tenant's own namespace (with `role_map`, only the roles you list), and the tenant's rules and statements decide.
7. **Host callback:** receives the verified, normalized subject only: `id`, `tenant`, `authenticated` and the mapped `roles`. No raw claims are sent.

## Claim handling rules (deterministic)

| Situation | Result |
| --- | --- |
| Claim reference | A top-level claim name, e.g. `department` or `https://example.org/roles`. A leading `/` makes it a JSON pointer into nested claims, e.g. `/realm_access/roles` |
| Mapped claim **missing** or JSON `null` | Absent. Roles: none. Groups/attributes: no key, so conditions on it never match (fail closed). Listed in `claims.required`: the token is rejected |
| Mapped claim **empty** (`[]`, `""` for a list) | Present and empty, e.g. `groups: []`. `required` is satisfied |
| Roles/groups not a string or list of strings | Token rejected |
| Attribute value nested (object, list of objects) | Token rejected. Dropping it could defeat a `deny` statement on that attribute |
| Duplicate values | De-duplicated, order kept; empty strings dropped |
| `role_map` set | Only listed provider values become roles; others (even one literally named `admin`) are dropped. Several values may map to one role. Maps from `claims.roles`, or from `claims.groups` if roles are not mapped |
| Unmapped claims (including the 0.1 `attributes` object) | Ignored: they never reach the principal |
| `claims.tenant` mapped but absent, or different from the provider's tenant | Token rejected |
| Duplicate claim names in the payload | Token rejected |
| Subject missing, empty, boolean, an object, or > 256 characters | Token rejected |

## Keys: JWKS fetching, caching and rotation

- **Source:** `jwks_url` (https; http only on loopback, never in production) or `jwks_file` (pinned keys, offline).
  - **No discovery:** there is no OIDC discovery and no URL is taken from a token, so `jku`, `x5u` and the like are ignored.
  - **Host allowlist:** the JWKS host must be the issuer's host or listed in `jwks_hosts`. Private, link-local and reserved IP literals are rejected.
  - **Network:** redirects are not followed and proxy environment variables are ignored.
  - **Size:** responses are capped at 256 KB and 50 keys.
- **Accepted keys:**
  - Only public signing keys whose type fits the allowlist (RSA for RS*/PS*, EC for ES*).
  - `use` must be absent or `sig`.
  - Symmetric (`oct`) keys and private key material are ignored.
  - A `kid` that appears twice is unusable.
- **Caching:**
  - Keys are cached for `jwks_cache_seconds` (default 900).
  - After that they are refetched before use. If the refetch fails, **tokens are rejected** (fail closed): expired keys are never used.
  - Within the cache lifetime, cached keys keep working during a provider outage.
- **Rotation:**
  - A token with an unknown `kid` triggers one refetch, at most once per `jwks_refresh_min_seconds` (default 60), so unknown key ids cannot flood the provider.
  - A key the provider retires stops verifying at the next refresh.
- **`kid`:** required by default (`require_kid`). Without it, a token is accepted only when `require_kid: false` and the JWKS holds exactly one key.

## Shared-key tokens (0.1 path) and migration

The shared-key path (`security.authentication.jwt`, set `enabled: false` to remove it) is unchanged.

**Which tenants accept shared-key tokens:**
- Tenants without providers accept them.
- Tenants with providers reject them, unless the tenant sets `identity.allow_shared_secret: true` during a migration window.
- A token whose issuer belongs to a provider is never verified with the shared key, so a provider failure never falls back to it.

**Onboarding a tenant to its own provider:**
1. Add `security.tenants.<id>.identity.providers` with `allow_shared_secret: true`.
2. Run `webmind auth validate --fetch`, then verify a sample token with `webmind auth verify --token-file token.txt` and check the principal. `policy explain --token` shows the decisions it leads to.
3. Restart. Both token kinds now work for that tenant.
4. Move the host application to provider tokens.
5. Remove `allow_shared_secret` and restart. Once no tenant needs the shared key, set `jwt.enabled: false`.

**Rotating keys:** nothing to configure when the provider publishes the new key in its JWKS before signing with it; unknown `kid`s trigger a refresh. With `jwks_file`, add the new key to the file first, restart, and remove the old key after the switch.

**Changing issuer:** add a second provider for the new issuer, with a different `id` and the same tenant; restart; remove the old provider after the switch. A tenant may have several providers.

**Rolling back:** remove the tenant's `identity` block, or set `allow_shared_secret: true`, and restart. No data migration and no re-index is involved; the database schema is unchanged.

## Diagnostics

- `webmind auth validate [--tenant T] [--fetch] [--json]`: per tenant, its providers (issuer, audiences, algorithms, key source, claim mapping), whether shared-key tokens are accepted, and findings. `--fetch` loads each provider's keys and lists their `kid`s.
- `webmind auth verify --token-file FILE|-`: verifies one token exactly as the API does. It prints the canonical principal or the rejection reason, never the token.
- `webmind doctor`: loads each provider's keys and reports usable key counts, or the failure class. No secrets and no tokens are printed.

## Known limitations

- **No OIDC discovery.** `jwks_url` must be configured explicitly, on purpose.
- **One shared-key path for all tenants.** Per-tenant HS secrets are not supported; use providers.
- **Hostname-only network constraint.** WebMind checks the configured JWKS host, not the address it resolves to. Restrict egress at the network layer if DNS could point a provider's hostname at internal addresses.
- **Per-process cache.** Each worker fetches keys independently.
- **Admin API unchanged.** It still uses the static admin key; tenant-scoped admin login is a separate workstream.
