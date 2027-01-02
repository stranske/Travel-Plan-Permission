# Security model

## Roles and permissions

- **traveler** — `view`, `create`
- **approver** — `view`, `approve`
- **finance_admin** — `view`, `approve`, `export`
- **policy_admin** — `view`, `configure`
- **system_admin** — all permissions

Core permissions: `view`, `create`, `approve`, `export`, `configure`.

## Implemented endpoint permissions

`create_app()` in `src/travel_plan_permission/http_service.py` registers the
routes in this table: portal pages and `/api/planner/*`. Path templates match
the OpenAPI schema from that app. `/healthz` and `/readyz` are process probes
and are omitted here.

| Endpoint | Permission |
| --- | --- |
| `GET /portal` | `unauthenticated` |
| `GET /portal/demo` | `unauthenticated` |
| `GET /portal/draft/new` | `unauthenticated` |
| `POST /portal/draft` | `unauthenticated` |
| `GET /portal/draft/{draft_id}/edit` | `create` |
| `POST /portal/draft/{draft_id}/edit` | `create` |
| `POST /portal/handoff` | `unauthenticated` |
| `POST /portal/handoff/draft` | `handoff` |
| `POST /portal/handoff/receipt` | `handoff` |
| `GET /portal/expenses/new` | `unauthenticated` |
| `POST /portal/expenses/review` | `create` |
| `GET /portal/expenses/{draft_id}` | `view` |
| `GET /portal/expenses/{draft_id}/artifacts/{artifact_name}` | `export` |
| `GET /portal/review/{draft_id}` | `view` |
| `POST /portal/review/{draft_id}/submit` | `create` |
| `POST /portal/review/{draft_id}/exceptions` | `create` |
| `GET /portal/review/{draft_id}/artifacts/{artifact_name}` | `view` |
| `GET /portal/manager/reviews` | `view` |
| `GET /portal/manager/reviews/{review_id}` | `view` |
| `POST /portal/manager/reviews/{review_id}/decision` | `approve` |
| `GET /portal/admin` | `configure` |
| `POST /portal/admin/exceptions/{draft_id}/{exception_index}/decision` | `approve` |
| `GET /api/planner/intake-requirements` | `view` |
| `GET /api/planner/policy-snapshot` | `view` |
| `POST /api/planner/proposals` | `create` |
| `GET /api/planner/proposals/{proposal_id}/executions/{execution_id}` | `view` |
| `GET /api/planner/executions/{execution_id}/evaluation-result` | `view` |
| `POST /api/planner/portal-handoffs` | `create` |
| `GET /api/planner/portal-handoffs/{handoff_id}` | `view` |
| `POST /api/planner/portal-handoffs/{handoff_id}/browser-session` | `view` |

Bearer checks use those permissions. `GET /portal/review/{draft_id}` and
`GET /portal/review/{draft_id}/artifacts/{artifact_name}` also accept the draft
handoff view capability described under Trip-planner handoff capability.
`POST /portal/draft` remains usable without authentication for unowned direct
drafts, or accepts an individual bearer token with `create` permission to record
verified ownership required by `GET`/`POST /portal/draft/{draft_id}/edit`.
`unauthenticated` rows do not require a bearer token. `handoff` rows require
the signed handoff cookie or token instead of a role permission.

Endpoint permission alone does not open another traveler's owned records.
Approvers in the owner's identity namespace can read and decide that traveler's
manager reviews and read ordinary travel drafts. Callers with `export` but not
`create`, including `finance_admin`, can read and export that traveler's expenses
but receive 404 for the manager review, its decision route, the travel draft and
its artifacts, even though the role holds `approve`. `finance_admin` keeps
`approve` for exception decisions.

## Planned / not implemented

These paths are not registered by `create_app()`. They are omitted from
`API_ENDPOINT_PERMISSIONS`, so permission checks cannot authorize them.

| Endpoint | Permission |
| --- | --- |
| `GET /api/itineraries` | `view` |
| `POST /api/itineraries` | `create` |
| `GET /api/itineraries/:id` | `view` |
| `POST /api/approvals/:id/decision` | `approve` |
| `POST /api/approvals/delegate` | `approve` |
| `POST /api/exports/expenses` | `export` |
| `GET /api/exports/audit` | `export` |
| `POST /api/policy/version` | `configure` |
| `POST /api/policy/rules` | `configure` |
| `POST /api/admin/roles` | `configure` |
| `POST /api/admin/sso/validate` | `configure` |

## Planner integration auth contract

The current planner-facing integration seam uses a bearer-token contract for
the planner HTTP surface. The service now requires an explicit auth mode so
startup and readiness can fail deterministically before the service claims it is
ready for planner traffic.

When `trip-planner` calls TPP over a network boundary, it should send:

- `Authorization: Bearer <planner bearer token>`
- a `trip_id` inside the snapshot request payload
- `known_policy_version` when the planner is revalidating cached guidance

The expected deployment config shape is:

- `TPP_BASE_URL`
- `TPP_OIDC_PROVIDER`
- `TPP_AUTH_MODE`
- `TPP_ACCESS_TOKEN` when `TPP_AUTH_MODE=static-token`
- `TPP_BOOTSTRAP_SIGNING_SECRET` when `TPP_AUTH_MODE=bootstrap-token`
- `TPP_BOOTSTRAP_TOKEN_TTL_SECONDS` optionally bounds local or preview bootstrap tokens
- `TPP_OIDC_AUDIENCE` when `TPP_AUTH_MODE=oidc`
- `TPP_OIDC_ROLE_MAP` optionally maps verified subjects to existing roles
- `TPP_OIDC_ROLE_MAP_FILE` optionally points at the same JSON role-map shape
  when the mapping is provided as a mounted config file
- `TPP_OIDC_SUBJECT_CLAIM` optionally selects the verified token claim used as
  the authenticated subject and role-map lookup key; it defaults to `sub`
- `TPP_OIDC_ISSUER` and `TPP_OIDC_JWKS_URL` optionally override provider defaults

### Supported auth modes

- `static-token` keeps the existing fixed bearer-token model and is suitable for
  simple environments where the caller and service share one secret.
- `bootstrap-token` is the preferred local or preview mode. Operators mint a
  short-lived token with `tpp-planner-token`, and the service validates its
  signature, provider, expiry, and required endpoint permission.
- `oidc` is the resource-server mode for Azure AD, Okta, and Google bearer
  tokens. The service fetches the provider JWKS, caches it for at least 10
  minutes, validates the token signature plus `iss`, `aud`, `exp`, `nbf`, and
  `sub`, then maps the verified subject onto the existing RBAC roles.

The planner-facing endpoints currently require:

- `view` for intake requirements, policy snapshot, execution status, evaluation-result reads, and portal-handoff status
- `create` for proposal submission and portal-handoff preparation

The snapshot response advertises the currently supported SSO providers
(`azure_ad`, `okta`, `google`) and the required `view` permission so planner
runtime config can be checked against the published seam.

OIDC role mapping is intentionally small for v1. Without
`TPP_OIDC_ROLE_MAP`, every verified subject receives the `traveler` role. To
grant a different role, provide JSON such as:

```bash
export TPP_OIDC_ROLE_MAP='{"sub:user@example.com":"approver"}'
```

Accepted role values are the existing security model roles: `traveler`,
`approver`, `finance_admin`, `policy_admin`, and `system_admin`.
Use `TPP_OIDC_ROLE_MAP_FILE` instead of `TPP_OIDC_ROLE_MAP` to load the same
JSON object from disk. Do not set both sources at once; the service reports
`/readyz` as `misconfigured` with both `TPP_OIDC_ROLE_MAP` and
`TPP_OIDC_ROLE_MAP_FILE` listed in `invalid_config` when both are present, and
planner routes return 503 until the conflict is fixed.
`TPP_OIDC_SUBJECT_CLAIM` changes the subject claim used for lookup, so role maps
may key entries as `<claim>:<value>` when matching on something other than
`sub`.

OIDC authentication failures are exposed as HTTP 401 responses with a
structured detail body containing `error_code` and `message`, plus a
`WWW-Authenticate: Bearer error="invalid_token"` challenge header. Permission
failures after a valid token continue to return role-aware authorization errors.

For local and preview live tests, `TPP_ACCESS_TOKEN` is a bounded bootstrap
credential, not an auth bypass. Startup fails unless the token is paired with a
subject and one of the modeled roles, and planner-facing routes still
authorize that role against the endpoint permission map before serving the
request.

## Delegation

Approvers can assign a backup approver for `approve` actions. The delegation contract is audit-logged and scoped to approval permissions so a backup can approve on behalf of the primary approver.

## Audit logging

Authentication, authorization, delegation, and role changes are logged with actor, subject, timestamp, outcome, and metadata. Role changes are always recorded as `pending_admin_approval` and later as `approved`/`rejected`.

## Role assignment workflow

Role changes require admin approval (system or policy admins). Requests are tracked with IDs, and approval or rejection is logged for audit trails.

## SSO integration plan

Planned providers with token validation details:

- Azure AD — issuer `https://login.microsoftonline.com/{tenant_id}/v2.0`, JWKS `https://login.microsoftonline.com/common/discovery/v2.0/keys`
- Okta — issuer `https://{yourOktaDomain}/oauth2/default`, JWKS `https://{yourOktaDomain}/oauth2/default/v1/keys`
- Google — issuer `https://accounts.google.com`, JWKS `https://www.googleapis.com/oauth2/v3/certs`

All plans rely on OIDC token validation with PKCE and JWKS verification.

## Security team review

Before rollout, share this model with the security review board for sign-off on role coverage, endpoint mapping, and audit scope.

## Current shipped admin surface

The portal now exposes a practical admin/runtime layer for the current product stage:

- `/portal/admin` shows the active auth mode, the currently selected view-as role (`actor_role`), and the concrete permissions associated with that simulated role selection.
- `/portal/manager/reviews` and `/portal/manager/reviews/{review_id}` expose role-aware review actions. Read-only roles can inspect review state, while approve-capable roles can record review and exception decisions; the UI treats `actor_role` as a simulated role view rather than as the authenticated caller identity.
- The admin views are intentionally lightweight and in-repo. They are not a full enterprise identity marketplace, SSO admin console, or policy-authoring studio.

## Trip-planner handoff capability

The browser handoff from `trip-planner` uses an HMAC-signed, short-lived HttpOnly
cookie instead of placing traveler data or a bearer token in the URL. The first
capability may complete one handoff form. TPP then replaces it with a capability
whose subject is the exact saved draft ID and whose permission set contains only
`view`. Normal authenticated portal authorization takes precedence when present,
and the capability alone cannot submit, approve, reject, or enumerate drafts.

### Direct browser drafts

A successful `POST /portal/draft` issues the same 15-minute view capability for
that saved draft before redirecting to its review page. The cookie is HttpOnly,
SameSite=Lax, scoped to `/portal`, and Secure over HTTPS. It permits review and
existing draft-preview artifact downloads only; submission, exception mutation,
manager approval and expense exports retain their bearer permission checks.
Creating another draft replaces the browser's current draft capability.

The direct form checks signing configuration before saving. It uses the stripped
`TPP_HANDOFF_SIGNING_SECRET` when nonempty, falling back to the stripped
`TPP_ACCESS_TOKEN` only when the dedicated secret is unset or blank. The selected
secret must contain at least 16 characters; a nonempty but shorter dedicated
secret is rejected even when the fallback token is long enough. Invalid signing
configuration returns HTTP 503 with the entered values and a retry action; no
draft is saved.

Regression gate:

```bash
PYTHONPATH=src python -m pytest tests/python/test_http_service.py -k direct_draft -q
```

Removing cookie issuance from the direct save route must
fail the follow-redirect review assertion with HTTP 401 instead of 200.

## Later hardening work

The following still remain future hardening items rather than shipped-now product surface:

- external identity provider self-service configuration
- durable user/role provisioning outside the in-memory runtime
- richer segregation-of-duties controls and reimbursement-specific finance workflows
