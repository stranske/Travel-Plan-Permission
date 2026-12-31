# Planner Live-Test Runbook

This is the source-of-truth operator runbook for running the planner-facing
Travel Plan Permission service and exercising the live HTTP planner handshake.

Use it when you need to:

- start the planner-facing service locally or against a preview deployment,
- mint or configure a planner bearer token,
- run the blessed smoke path with repo-owned fixtures,
- debug readiness, auth, or contract mismatches without digging through old PRs.

## Prerequisites

Install the package plus development dependencies from the repo root:

```bash
pip install -e ".[dev]"
```

If you prefer `uv`, the equivalent setup is:

```bash
uv sync --extra dev
```

The repo-native entrypoints used below are:

- `tpp-planner-service`
- `tpp-planner-token`
- `tpp-planner-smoke`
- `tpp-cross-repo-smoke`

If they are not on your shell `PATH`, run them via `uv run <command>`.

## Required Runtime Configuration

Set the planner-facing base URL and auth contract before starting the service:

- `TPP_BASE_URL` is required and sets the base URL callers use for the live
  service.
- `TPP_OIDC_PROVIDER` is required and must be `azure_ad`, `okta`, or `google`.
- `TPP_AUTH_MODE` is required and must be `static-token` or
  `bootstrap-token`.
- `TPP_ACCESS_TOKEN` is required only for `static-token` mode and provides the
  fixed bearer token for simple local or preview tests.
- `TPP_BOOTSTRAP_SIGNING_SECRET` is required only for `bootstrap-token` mode
  and provides the shared secret for bounded bootstrap tokens.
- `TPP_BOOTSTRAP_TOKEN_TTL_SECONDS` is optional and defaults to `900` seconds.

## Blessed Local Path

### 1. Export runtime configuration

Bootstrap-token mode is the preferred local path because it exercises the
service-side token validation flow:

```bash
export TPP_BASE_URL="http://127.0.0.1:8000"
export TPP_OIDC_PROVIDER="google"
export TPP_AUTH_MODE="bootstrap-token"
export TPP_BOOTSTRAP_SIGNING_SECRET="replace-with-a-local-preview-secret"
```

If you need the simplest fixed-token path instead:

```bash
export TPP_BASE_URL="http://127.0.0.1:8000"
export TPP_OIDC_PROVIDER="google"
export TPP_AUTH_MODE="static-token"
export TPP_ACCESS_TOKEN="dev-token"
```

For the cross-repo restart smoke, stay in bootstrap-token mode and configure
both the disposable state store and the two test identities **before** starting
the service so any token setup failure happens before service startup or
mutating requests. Export the same `TPP_PORTAL_STATE_PATH` in every shell
(including the shell that starts the replacement process), and export the two
bootstrap tokens in the shell that runs `tpp-cross-repo-smoke`:

```bash
export TPP_PORTAL_STATE_PATH=/tmp/tpp-smoke-state.sqlite3
export TPP_PLANNER_TOKEN="$(tpp-planner-token --subject smoke-traveler)"
export TPP_MANAGER_TOKEN="$(tpp-planner-token --subject smoke-manager --permission approve)"
```

### 2. Start the planner-facing service

```bash
tpp-planner-service --host 127.0.0.1 --port 8000
```

Use `--reload` for local development if you want `uvicorn` auto-reload.
On a cold local checkout, especially when the repo or `.venv` lives under
cloud-synced storage, service startup can spend tens of seconds importing
spreadsheet dependencies before Uvicorn binds. Wait for `/readyz` rather than
treating the absence of immediate log output as a contract failure.

### 3. Confirm liveness and readiness

In a second shell:

```bash
curl -s http://127.0.0.1:8000/healthz
curl -s http://127.0.0.1:8000/readyz
```

`/healthz` should return `{"status":"ok"}`. `/readyz` should return HTTP `200`
with `"status":"ready"` before you attempt the planner routes or smoke command.

### 4. Mint a bootstrap token when using bootstrap mode

```bash
tpp-planner-token --subject trip-planner-local
```

The command prints a short-lived bearer token. Use it as:

```bash
Authorization: Bearer <token>
```

You can mint narrower or longer-lived tokens if needed:

```bash
tpp-planner-token --subject trip-planner-local --permission view --permission create --expires-in 1800
```

Skip this step when `TPP_AUTH_MODE=static-token`; the service will accept the
configured `TPP_ACCESS_TOKEN` directly.

### 5. Run the blessed smoke path

```bash
tpp-planner-smoke
```

The smoke command:

- checks `/readyz` before continuing,
- confirms unauthenticated snapshot access returns `401`,
- exercises the policy snapshot flow,
- submits a proposal over HTTP,
- reads execution status back,
- fetches the evaluation result.

By default it uses the packaged planner fixtures shipped with the repo. Override
them only when you need explicit external test data:

```bash
tpp-planner-smoke --fixtures-dir path/to/planner-fixtures
```

The same override also works through `TPP_PLANNER_FIXTURES_DIR`.

### 6. Run the deterministic cross-repo smoke

When a sibling `trip-planner` checkout is available, use only the disposable
local/CI state store and test identities configured in section 1 for this
mutating rehearsal; no real manager action is certified. With the service
running on `TPP_PORTAL_STATE_PATH` and both `TPP_PLANNER_TOKEN` and
`TPP_MANAGER_TOKEN` already exported before startup, run the smoke harness once
with receipt outputs:

```bash
tpp-cross-repo-smoke --trip-planner-root ../trip-planner \
  --receipt-output /tmp/tpp-approved-receipt.json \
  --consumer-state-output /tmp/tpp-consumer-state.json
```

The command validates the pinned `trip-planner` contract docs and proposal
fixture, submits the packaged synthetic proposal over live HTTP, and reads its
status and evaluation. Its separate **TripState store round trip** is a
smoke-written record; it is not evidence that the service persisted a manager
decision.

The smoke also prepares a synthetic immutable portal handoff, submits it through
the existing authenticated portal route, and records a synthetic manager approval
through the existing manager route. It reads the receipt and requires
`decision_recorded`, `approved`, nonempty decision timestamp and unchanged
submission linkage. `TPP_PLANNER_TOKEN` must carry `view`/`create`; the
approver token must carry `approve` in the same bootstrap identity namespace.

The output has two labelled parts. Read them as separate evidence:

- **Producer persistence evidence** (`producer-only diagnostics`): the
  submission, status and evaluation reloads, the smoke-written `TripState`
  record and the TPP-decoded portal receipt. Every line comes from a TPP entry
  point or TPP model.
- **Consumer compatibility evidence** (`consumer two-app check`): the
  `trip-planner` consumer entry point,
  `trip_planner/integrations/tpp/portal_receipt_client.py`
  (`OwnerPortalReceiptClient`), runs from the checkout and prints
  `consumer SHA executed: <sha>`. It submits one synthetic request with the
  traveler token as the trusted owner identity. TPP's manager route records the
  approval, and the consumer's own `validate_portal_receipt` decodes each receipt.
  The command prints `consumer readback before service restart:
  decision_recorded/approved` with the handoff, snapshot version, draft,
  request, execution and review identities.

The consumer needs the `trip-planner` package and its dependencies importable,
for example `pip install -e "../trip-planner[dev]"` in the same environment
with an interpreter that satisfies the pinned checkout's `requires-python`
(`>=3.15,<3.16`). The `Cross-Repo Smoke (trip-planner)` job in
`.github/workflows/ci.yml` and the Gate cross-repo step in
`.github/workflows/pr-00-gate.yml` both select **Python 3.15**;
Travel-Plan-Permission's primary Python CI matrix also exercises 3.13, 3.14
and 3.15.
`TPP_BASE_URL` must be a loopback `http` origin, or `https`, for the consumer's
origin check. If the checkout lacks the consumer entry point, the command exits
nonzero with `CrossRepoSmokeError` instead of reporting the producer diagnostics
alone.

Stop the original service process completely, start a new `tpp-planner-service`
process on the **same** `TPP_PORTAL_STATE_PATH`, wait for `/readyz` HTTP 200,
and perform the read-only verification:

```bash
tpp-cross-repo-smoke --verify-receipt /tmp/tpp-approved-receipt.json
```

This must print `portal receipt after service restart: decision_recorded/approved`.
It performs only a receipt GET and compares every persisted receipt field except
`observed_at` to the pre-restart observation. It never recreates the handoff or
resubmits/approves a missing decision. Lost state, wrong linkage, HTTP errors or
changed decisions cause a nonzero exit. The saved receipt contains no credentials.
Static-token mode cannot exercise these owner-bound receipt routes; use bootstrap
mode for this cross-repo smoke. `TRIP_PLANNER_REPO` remains the alternative to
`--trip-planner-root`.

Then repeat the consumer readback, which is also read-only:

```bash
git -C ../trip-planner rev-parse HEAD
tpp-cross-repo-smoke --trip-planner-root ../trip-planner \
  --verify-consumer-state /tmp/tpp-consumer-state.json
```

This must print `consumer readback after service restart:
decision_recorded/approved` with the same identities as before the restart. It
reloads the consumer's retained binding and receipt, re-reads them through the
consumer adapter, and never recreates the handoff or the approval.

The existing `cross-repo-smoke` CI job carries out this exact process restart with
the pinned checkout, including the consumer readback before and after the
restart. The job fails if the original PID cannot terminate, if the new service
is not ready, or if its receipt or consumer read fails. Logs retain the
before/restart read outcomes; a passed store round trip alone cannot pass the job.

## Preview or remote base URLs

For preview or shared environments, point the same commands at the deployed base
URL instead of localhost:

```bash
export TPP_BASE_URL="https://preview.example.net"
```

Then reuse the same `tpp-planner-token` or `TPP_ACCESS_TOKEN` flow and run:

```bash
tpp-planner-smoke --base-url "$TPP_BASE_URL"
```

## Troubleshooting

### `/readyz` returns `503`

The runtime config is incomplete or invalid. Check for:

- missing `TPP_BASE_URL`,
- missing or invalid `TPP_OIDC_PROVIDER`,
- missing `TPP_AUTH_MODE`,
- missing `TPP_ACCESS_TOKEN` for `static-token`,
- missing or too-short `TPP_BOOTSTRAP_SIGNING_SECRET` for `bootstrap-token`.

### `/readyz` is unreachable and logs are still empty

The process may still be in Python import/startup before Uvicorn has bound the
socket. This is most visible on cold local checkouts with Dropbox or other
cloud-sync metadata on the virtualenv. Wait longer, or interrupt the foreground
process to inspect the traceback. If the trace is inside `openpyxl` imports, the
issue is startup latency; if it reports `ModuleNotFoundError` or config errors,
refresh the environment or fix runtime env vars before retrying.

### `tpp-planner-token` exits with a config error

The token command only works in bootstrap mode. Confirm:

```bash
echo "$TPP_AUTH_MODE"
echo "$TPP_BOOTSTRAP_SIGNING_SECRET"
```

The expected mode is `bootstrap-token`, and the signing secret must be present.

### Smoke fails with `Missing bearer token` or `Invalid bearer token`

The running service and the shell where you minted or supplied the token do not
agree on auth mode or token value. Re-export the auth variables and restart the
service if needed so both shells use the same config.

### Smoke fails because fixtures are unavailable

By default the command reads the packaged planner fixtures. If you passed
`--fixtures-dir` or `TPP_PLANNER_FIXTURES_DIR`, verify that the directory exists
and contains the expected planner integration JSON files.

### Planner routes return `404` for proposal or execution lookups

The service keeps proposal state in memory for bounded local or preview smoke
testing. Re-run the flow from proposal submission rather than calling status or
evaluation endpoints against a fresh process.

### Planner snapshot or evaluation payload looks wrong

Compare the live output to the canonical examples under
`tests/fixtures/planner_integration/` and the contract in
[`docs/contracts/planner-integration.md`](./contracts/planner-integration.md).

## Audit-Event Log Maintenance

The durable audit-event log is backed by a SQLite file at
`$TPP_AUDIT_STATE_PATH` (default: `var/portal-audit-events.sqlite3`).

### Exporting events

Pull a time-windowed CSV for compliance review without direct database access:

```bash
TPP_AUDIT_STATE_PATH=/var/lib/tpp/audit-events.sqlite3 \
  tpp-audit-export --since 2026-04-01 --until 2026-05-01 --output report.csv
```

Use `--output -` (the default) to write to stdout, or `--event-type` to filter
to a specific event type (e.g. `auth.request`).

Exit codes: `0` on success, `2` when the store path does not exist, `3` on
SQLite schema error.

### Periodic retention prune

The default retention window is **7 years** (configurable via
`TPP_AUDIT_RETENTION_DAYS`). Only the `tpp-audit-prune` task removes rows;
there is no other delete path.

Schedule this command as a weekly cron job on the host that owns the audit
store:

```bash
TPP_AUDIT_STATE_PATH=/var/lib/tpp/audit-events.sqlite3 \
  tpp-audit-prune
```

To override the retention window for a one-off prune (e.g. during a data
migration), pass `--retention-days`:

```bash
tpp-audit-prune --retention-days 1825 \
  --store-path /var/lib/tpp/audit-events.sqlite3
```

Rows whose age is exactly equal to the configured window are kept; only
strictly older rows are removed. This ensures a row written on day N is kept
until day N+retention+1.

## Related References

- [`README.md`](../README.md)
- [`docs/policy-api.md`](./policy-api.md)
- [`docs/contracts/planner-integration.md`](./contracts/planner-integration.md)
- [`docs/audit-trail.md`](./audit-trail.md)
