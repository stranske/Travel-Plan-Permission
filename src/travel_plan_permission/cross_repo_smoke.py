"""Deterministic cross-repo smoke harness for trip-planner plus TPP."""

from __future__ import annotations

import argparse
import importlib
import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass
from datetime import date, timedelta
from importlib import resources
from importlib.resources.abc import Traversable
from pathlib import Path
from types import ModuleType
from typing import Any
from urllib.parse import urlencode
from uuid import uuid4

import httpx
from pydantic import ValidationError

from .orchestration.graph import TripState
from .persistence import resolve_portal_state_store
from .planner_client import (
    PlannerJsonResponse,
    PlannerTransportError,
    Transport,
    TravelPlanPermissionClient,
    urllib_transport,
)
from .policy_api import (
    PlannerProposalOperationResponse,
)
from .portal_receipts import PortalReceipt

_FIXTURE_ROOT: Traversable = resources.files("travel_plan_permission").joinpath(
    "fixtures", "planner_integration"
)
_TRIP_PLANNER_ROOT_ENV = "TRIP_PLANNER_REPO"
_TRIP_PLANNER_PROPOSAL_FIXTURE = Path(
    "tests/fixtures/integrations/tpp/proposal_submit_deferred.json"
)
_TRIP_PLANNER_REQUIRED_FILES = (
    Path("docs/contracts/tpp-proposal-execution.md"),
    Path("docs/contracts/tpp-execution-contracts.md"),
    _TRIP_PLANNER_PROPOSAL_FIXTURE,
)
# The consumer entry point is trip-planner's own owner-authenticated portal adapter.
# A checkout carrying only the docs and fixture above cannot prove the two-app contract.
_TRIP_PLANNER_CONSUMER_ENTRY_POINT = Path("trip_planner/integrations/tpp/portal_receipt_client.py")
_TRIP_PLANNER_CONSUMER_MODULES = {
    "trip_planner.integrations.tpp.portal_receipt_client": (
        "OwnerPortalReceiptClient",
        "PortalOwnerIdentity",
    ),
    "trip_planner.integrations.tpp.portal_receipt": (
        "PortalReceiptBinding",
        "validate_portal_receipt",
    ),
}
_CONSUMER_STATE_SCHEMA = "tpp-cross-repo-consumer-state/v1"
_CONSUMER_IDENTITY_NAMESPACE = "tpp-bootstrap:cross-repo-smoke"
_CONSUMER_TRAVELER_USER_ID = "cross-repo-smoke-traveler"
_CONSUMER_IDENTITY_FIELDS = (
    "handoff_id",
    "snapshot_version",
    "snapshot_sha256",
    "draft_id",
    "request_id",
    "execution_id",
    "review_id",
    "submitted_at",
)
_DEFAULT_PROPOSAL_VERSION = "proposal-v1"
_PORTAL_STATE_ENV_VAR = "TPP_PORTAL_STATE_PATH"
_PORTAL_STATE_DEFAULT_PATH = Path("var") / "portal-runtime-state.sqlite3"
_SUBMIT_OPERATION = "submit_proposal"
_POLL_OPERATION = "poll_execution_status"
_TRIP_STATES_NAMESPACE = "trip_states_by_execution_id"


class CrossRepoSmokeError(RuntimeError):
    """Raised when the cross-repo smoke contract cannot be proven."""


@dataclass(frozen=True)
class CrossRepoSmokeResult:
    """Summary of the deterministic cross-repo smoke result."""

    trip_planner_root: Path
    state_path: Path
    trip_id: str
    proposal_id: str
    execution_id: str
    outcome: str
    portal_receipt: PortalReceipt
    trip_state_persisted: bool = False
    consumer: ConsumerSmokeResult | None = None


@dataclass(frozen=True)
class TripPlannerConsumer:
    """The imported trip-planner consumer adapter and the checkout it came from."""

    root: Path
    sha: str
    client_module: ModuleType
    receipt_module: ModuleType


@dataclass(frozen=True)
class ConsumerSmokeResult:
    """Consumer-owned readback, decoded by trip-planner's own receipt models."""

    consumer_sha: str
    handoff_id: str
    snapshot_version: str
    draft_id: str
    request_id: str
    execution_id: str
    review_id: str
    state: str
    decision: str
    state_record: dict[str, object]


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="tpp-cross-repo-smoke",
        description=(
            "Validate trip-planner contract fixtures against the local TPP policy "
            "API/store, record a manager decision, and verify it after a service restart."
        ),
    )
    parser.add_argument(
        "--trip-planner-root",
        default=None,
        help=(
            "Path to a trip-planner checkout. Defaults to TRIP_PLANNER_REPO or "
            "../trip-planner from the current directory."
        ),
    )
    parser.add_argument(
        "--state-path",
        default=None,
        help=(
            "Path for the temporary TPP proposal state file. Defaults to an isolated "
            "file under a temporary directory."
        ),
    )
    parser.add_argument(
        "--receipt-output",
        type=Path,
        help="Save the observed approved receipt for a later restart check (no credentials).",
    )
    parser.add_argument(
        "--verify-receipt",
        type=Path,
        help="Only re-read a saved receipt from the restarted HTTP service; never resubmit it.",
    )
    parser.add_argument(
        "--consumer-state-output",
        type=Path,
        help=(
            "Save the trip-planner consumer's retained binding and receipt for a later "
            "restart readback (no credentials)."
        ),
    )
    parser.add_argument(
        "--verify-consumer-state",
        type=Path,
        help=(
            "Only repeat the trip-planner consumer readback from saved consumer state; "
            "never recreate the handoff or the approval."
        ),
    )
    return parser


def _load_json(path: Traversable | Path) -> dict[str, object]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise CrossRepoSmokeError(f"Required smoke fixture is missing: {path}") from exc
    if not isinstance(payload, dict):
        raise CrossRepoSmokeError(f"Smoke fixture must contain a JSON object: {path}")
    return payload


def _load_packaged_fixture(name: str) -> dict[str, object]:
    return _load_json(_FIXTURE_ROOT / name)


def _portal_handoff_answers(today: date) -> dict[str, object]:
    depart_date = today + timedelta(days=45)
    return_date = depart_date + timedelta(days=4)
    event_start = depart_date + timedelta(days=1)
    event_end = depart_date + timedelta(days=3)
    answers = _load_packaged_fixture("portal_handoff.json")
    answers.update(
        {
            "booking_date": (today - timedelta(days=21)).isoformat(),
            "depart_date": depart_date.isoformat(),
            "return_date": return_date.isoformat(),
            "event_dates": f"{event_start:%m/%d/%Y} - {event_end:%m/%d/%Y}",
            "flight_pref_outbound.depart_time": f"{depart_date.isoformat()}T07:15",
            "flight_pref_outbound.arrive_time": f"{depart_date.isoformat()}T09:40",
            "flight_pref_return.depart_time": f"{return_date.isoformat()}T18:10",
            "flight_pref_return.arrive_time": f"{return_date.isoformat()}T20:30",
        }
    )
    return answers


def _proposal_submission_trip_plan(today: date) -> dict[str, object]:
    trip_plan = _load_packaged_fixture("proposal_submission.json")
    depart_date = today + timedelta(days=45)
    return_date = depart_date + timedelta(days=3)
    trip_plan["departure_date"] = depart_date.isoformat()
    trip_plan["return_date"] = return_date.isoformat()
    expenses = trip_plan.get("expenses")
    if isinstance(expenses, list):
        trip_plan["expenses"] = [
            (
                {**item, "expense_date": depart_date.isoformat()}
                if isinstance(item, dict) and "expense_date" in item
                else item
            )
            for item in expenses
        ]
    return trip_plan


def _object_field(payload: dict[str, object], field: str, *, context: str) -> dict[str, object]:
    value = payload.get(field)
    if not isinstance(value, dict):
        raise CrossRepoSmokeError(f"{context} must include an object field: {field}.")
    if any(not isinstance(key, str) for key in value):
        raise CrossRepoSmokeError(f"{context}.{field} must use string keys.")
    return dict(value)


def _string_field(payload: dict[str, object], field: str, *, context: str) -> str:
    value = payload.get(field)
    if not isinstance(value, str) or not value:
        raise CrossRepoSmokeError(f"{context} must include a non-empty string field: {field}.")
    return value


def _resolve_trip_planner_root(configured_root: str | None) -> Path:
    root = configured_root or os.getenv(_TRIP_PLANNER_ROOT_ENV)
    if root is None:
        root = str(Path.cwd().parent / "trip-planner")
    resolved = Path(root).expanduser().resolve()
    missing = [str(path) for path in _TRIP_PLANNER_REQUIRED_FILES if not (resolved / path).exists()]
    if missing:
        raise CrossRepoSmokeError(
            "trip-planner checkout is missing required TPP contract files: " + ", ".join(missing)
        )
    return resolved


def _git(trip_planner_root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(trip_planner_root), *args],
        capture_output=True,
        check=False,
        text=True,
        timeout=10,
    )


def _trip_planner_checkout_sha(trip_planner_root: Path) -> str:
    try:
        completed = _git(trip_planner_root, "rev-parse", "HEAD")
        sha = completed.stdout.strip()
        if completed.returncode != 0 or not sha:
            return "unknown (not a git checkout)"
        # Tracked edits mean the executed consumer is not the code at this SHA. Untracked
        # files (for example egg-info from an editable install) do not change that.
        modified = _git(trip_planner_root, "diff", "--quiet", "HEAD", "--").returncode != 0
    except (OSError, subprocess.SubprocessError):
        return "unknown (git unavailable)"
    return f"{sha} (modified working tree)" if modified else sha


def _purge_trip_planner_modules() -> None:
    # Always import the consumer fresh from the checkout under test, never a cached copy.
    for name in list(sys.modules):
        if name == "trip_planner" or name.startswith("trip_planner."):
            del sys.modules[name]
    importlib.invalidate_caches()


def _load_trip_planner_consumer(trip_planner_root: Path) -> TripPlannerConsumer:
    """Import trip-planner's consumer adapter from this exact checkout or fail."""

    root = trip_planner_root.resolve()
    entry_point = root / _TRIP_PLANNER_CONSUMER_ENTRY_POINT
    if not entry_point.is_file():
        raise CrossRepoSmokeError(
            "trip-planner checkout is missing the consumer entry point: "
            f"{_TRIP_PLANNER_CONSUMER_ENTRY_POINT} (OwnerPortalReceiptClient). "
            "A docs-and-fixture checkout cannot prove the two-app contract."
        )
    _purge_trip_planner_modules()
    sys.path.insert(0, str(root))
    modules: dict[str, ModuleType] = {}
    try:
        for module_name, attributes in _TRIP_PLANNER_CONSUMER_MODULES.items():
            try:
                module = importlib.import_module(module_name)
            except Exception as exc:
                raise CrossRepoSmokeError(
                    "trip-planner consumer entry point could not be imported: "
                    f"{module_name} ({type(exc).__name__}: {exc})"
                ) from exc
            module_file = getattr(module, "__file__", None)
            if module_file is None or not Path(module_file).resolve().is_relative_to(root):
                raise CrossRepoSmokeError(
                    f"trip-planner consumer entry point {module_name} was imported from "
                    f"{module_file}, not from the checkout at {root}."
                )
            missing = [name for name in attributes if not hasattr(module, name)]
            if missing:
                raise CrossRepoSmokeError(
                    f"trip-planner consumer entry point {module_name} lacks: " + ", ".join(missing)
                )
            modules[module_name] = module
    finally:
        sys.path.remove(str(root))
    client_name, receipt_name = _TRIP_PLANNER_CONSUMER_MODULES
    return TripPlannerConsumer(
        root=root,
        sha=_trip_planner_checkout_sha(root),
        client_module=modules[client_name],
        receipt_module=modules[receipt_name],
    )


def _load_trip_planner_proposal_fixture(
    trip_planner_root: Path,
) -> tuple[dict[str, object], dict[str, object]]:
    fixture = _load_json(trip_planner_root / _TRIP_PLANNER_PROPOSAL_FIXTURE)
    request_payload = _object_field(
        fixture,
        "request",
        context="trip-planner proposal fixture",
    )
    response_payload = _object_field(
        fixture,
        "response",
        context="trip-planner proposal fixture",
    )
    if request_payload.get("operation") != _SUBMIT_OPERATION:
        raise CrossRepoSmokeError("trip-planner proposal fixture must submit a proposal.")
    if response_payload.get("operation") != _SUBMIT_OPERATION:
        raise CrossRepoSmokeError("trip-planner proposal fixture response must submit a proposal.")
    result_payload = _object_field(
        response_payload,
        "result_payload",
        context="trip-planner proposal fixture response",
    )
    _string_field(result_payload, "execution_id", context="trip-planner proposal result payload")
    return request_payload, response_payload


def _validate_trip_planner_contracts(
    trip_planner_root: Path,
) -> tuple[dict[str, object], dict[str, object]]:
    proposal_doc = (trip_planner_root / "docs/contracts/tpp-proposal-execution.md").read_text(
        encoding="utf-8"
    )
    execution_doc = (trip_planner_root / "docs/contracts/tpp-execution-contracts.md").read_text(
        encoding="utf-8"
    )
    request_payload, response_payload = _load_trip_planner_proposal_fixture(trip_planner_root)
    required_doc_phrases = (
        "Persist the returned `ProposalSubmissionRecord`",
        "status polling",
        "correlation identifiers",
    )
    docs = f"{proposal_doc}\n{execution_doc}"
    missing_phrases = [phrase for phrase in required_doc_phrases if phrase not in docs]
    if missing_phrases:
        raise CrossRepoSmokeError(
            "trip-planner TPP docs are missing required contract language: "
            + ", ".join(missing_phrases)
        )
    return request_payload, response_payload


def _proposal_request_from_trip_planner_fixture(
    request_payload: dict[str, object],
) -> dict[str, object]:
    trip_id = _string_field(request_payload, "trip_id", context="trip-planner proposal request")
    proposal_id = _string_field(
        request_payload,
        "proposal_id",
        context="trip-planner proposal request",
    )
    payload = _object_field(request_payload, "payload", context="trip-planner proposal request")
    proposal_version = request_payload.get("proposal_version")
    if not isinstance(proposal_version, str) or not proposal_version:
        # The current trip-planner fixture predates proposal_version; keep only that
        # compatibility default while deriving the rest of the envelope from trip-planner.
        proposal_version = _DEFAULT_PROPOSAL_VERSION
    proposal_request: dict[str, object] = {
        "trip_id": trip_id,
        "proposal_id": proposal_id,
        "proposal_version": proposal_version,
        "payload": payload,
    }
    for optional_field in (
        "request_id",
        "correlation_id",
        "transport_pattern",
        "organization_id",
        "submitted_at",
    ):
        value = request_payload.get(optional_field)
        if value is not None:
            proposal_request[optional_field] = value
    return proposal_request


def _assert_submit_echoes_planner_fixture(
    *,
    submit_contract: PlannerProposalOperationResponse,
    proposal_request: dict[str, object],
    response_payload: dict[str, object],
) -> None:
    if submit_contract.operation != response_payload.get("operation"):
        raise CrossRepoSmokeError("Proposal submission did not echo the planner operation.")
    if submit_contract.transport_pattern != proposal_request.get("transport_pattern", "deferred"):
        raise CrossRepoSmokeError("Proposal submission did not preserve transport_pattern.")
    for field in ("trip_id", "proposal_id", "proposal_version"):
        if submit_contract.result_payload.get(field) != proposal_request[field]:
            raise CrossRepoSmokeError(f"Proposal submission did not echo {field}.")


def _assert_status_contract(
    *,
    status_contract: PlannerProposalOperationResponse,
    execution_id: str,
) -> None:
    if status_contract.operation != _POLL_OPERATION:
        raise CrossRepoSmokeError("Reloaded status returned the wrong operation.")
    if status_contract.submission_status != "pending":
        raise CrossRepoSmokeError("Reloaded status did not preserve pending submission state.")
    if status_contract.result_payload.get("execution_id") != execution_id:
        raise CrossRepoSmokeError("Reloaded status returned the wrong execution_id.")
    execution_status = status_contract.execution_status
    if execution_status is None:
        raise CrossRepoSmokeError("Reloaded status did not include execution_status.")
    if execution_status.state != "deferred":
        raise CrossRepoSmokeError("Reloaded status did not preserve deferred execution state.")
    if execution_status.terminal is not False:
        raise CrossRepoSmokeError("Reloaded deferred execution status must remain non-terminal.")
    if execution_status.poll_after_seconds is None or execution_status.poll_after_seconds <= 0:
        raise CrossRepoSmokeError(
            "Reloaded deferred execution status must include positive poll_after_seconds."
        )


def _assert_state_store_reloads(
    *,
    state_path: Path,
    proposal_id: str,
    execution_id: str,
    trip_id: str,
) -> None:
    store = resolve_portal_state_store(state_path)
    if store is None:
        raise CrossRepoSmokeError(f"No store configured for state path: {state_path}")
    persisted = store.load_snapshot()
    store.close()
    if persisted is None:
        raise CrossRepoSmokeError(f"TPP proposal state was not written: {state_path}")
    proposals = persisted.get("proposals_by_execution_id")
    if not isinstance(proposals, dict) or execution_id not in proposals:
        raise CrossRepoSmokeError(
            "Persisted TPP proposal state does not contain the submitted execution_id."
        )
    stored = proposals[execution_id]
    if not isinstance(stored, dict):
        raise CrossRepoSmokeError("Persisted TPP proposal state has invalid entry shape.")
    request_payload = stored.get("request")
    trip_payload = stored.get("trip_plan")
    if not isinstance(request_payload, dict) or request_payload.get("proposal_id") != proposal_id:
        raise CrossRepoSmokeError("Persisted TPP proposal state lost the proposal_id.")
    if not isinstance(trip_payload, dict) or trip_payload.get("trip_id") != trip_id:
        raise CrossRepoSmokeError("Persisted TPP proposal state lost the trip/workspace id.")


def _persist_trip_state(
    *,
    state_path: Path,
    execution_id: str,
    trip_id: str,
    trip_plan: dict[str, object],
    evaluation_outcome: str,
    policy_result: dict[str, object],
    blocking_issues: list[dict[str, object]],
) -> None:
    store = resolve_portal_state_store(state_path)
    if store is None:
        raise CrossRepoSmokeError(f"No store configured for state path: {state_path}")
    try:
        persisted = store.load_snapshot() or {}
        trip_states = persisted.setdefault(_TRIP_STATES_NAMESPACE, {})
        if not isinstance(trip_states, dict):
            raise CrossRepoSmokeError("Persisted TripState namespace has invalid shape.")
        state = TripState(
            plan_json=trip_plan,
            planner_turn={"source": "trip_planner", "execution_id": execution_id},
            policy_result=policy_result,
            checkpoint_metadata={
                "state_model": "TripState",
                "trip_id": trip_id,
                "policy_status": evaluation_outcome,
            },
            follow_up_action={
                "source": "policy_check",
                "execution_id": execution_id,
                "trip_id": trip_id,
                "policy_status": evaluation_outcome,
                "required": True,
                "blocking_issue_codes": [
                    issue.get("code")
                    for issue in blocking_issues
                    if isinstance(issue.get("code"), str)
                ],
            },
        )
        trip_states[execution_id] = json.loads(state.model_dump_json())
        store.save_snapshot(persisted)
    finally:
        store.close()


def _assert_trip_state_reloads(
    *,
    state_path: Path,
    execution_id: str,
    trip_id: str,
    expected_outcome: str,
) -> None:
    store = resolve_portal_state_store(state_path)
    if store is None:
        raise CrossRepoSmokeError(f"No store configured for state path: {state_path}")
    persisted = store.load_snapshot()
    store.close()
    if persisted is None:
        raise CrossRepoSmokeError(f"TPP TripState was not written: {state_path}")
    trip_states = persisted.get(_TRIP_STATES_NAMESPACE)
    if not isinstance(trip_states, dict) or execution_id not in trip_states:
        raise CrossRepoSmokeError("Persisted TripState state does not contain execution_id.")
    state_payload = trip_states[execution_id]
    if not isinstance(state_payload, dict):
        raise CrossRepoSmokeError("Persisted TripState entry has invalid shape.")
    try:
        state = TripState.model_validate(state_payload)
    except ValidationError as exc:
        raise CrossRepoSmokeError("Persisted TripState entry failed model validation.") from exc
    if state.planner_turn is None or state.planner_turn.get("source") != "trip_planner":
        raise CrossRepoSmokeError("Persisted TripState lost planner_turn source.")
    if not state.policy_result:
        raise CrossRepoSmokeError("Persisted TripState lost policy_result.")
    if state.checkpoint_metadata is None:
        raise CrossRepoSmokeError("Persisted TripState lost checkpoint metadata.")
    if state.checkpoint_metadata.get("state_model") != "TripState":
        raise CrossRepoSmokeError("Persisted TripState checkpoint has wrong state model.")
    if state.checkpoint_metadata.get("trip_id") != trip_id:
        raise CrossRepoSmokeError("Persisted TripState checkpoint has wrong trip id.")
    if state.checkpoint_metadata.get("policy_status") != expected_outcome:
        raise CrossRepoSmokeError("Persisted TripState checkpoint has wrong policy status.")
    if state.follow_up_action is None:
        raise CrossRepoSmokeError("Persisted TripState lost follow-up action.")
    if state.follow_up_action.get("execution_id") != execution_id:
        raise CrossRepoSmokeError("Persisted TripState follow-up has wrong execution id.")


def _resolve_base_url() -> str:
    base_url = os.getenv("TPP_BASE_URL", "").strip()
    if not base_url:
        raise CrossRepoSmokeError("TPP_BASE_URL is required for the live cross-repo smoke.")
    return base_url


def _resolve_planner_token() -> str:
    token = os.getenv("TPP_PLANNER_TOKEN") or os.getenv("TPP_ACCESS_TOKEN") or ""
    if not token.strip():
        raise CrossRepoSmokeError(
            "A planner bearer token is required. Set TPP_PLANNER_TOKEN or TPP_ACCESS_TOKEN."
        )
    return token.strip()


def _resolve_state_path(configured_path: Path | None) -> Path:
    env_path = os.getenv(_PORTAL_STATE_ENV_VAR)
    if env_path:
        resolved_env_path = Path(env_path).expanduser().resolve()
        if configured_path is not None and configured_path.resolve() != resolved_env_path:
            raise CrossRepoSmokeError(
                f"{_PORTAL_STATE_ENV_VAR} must match --state-path for live smoke persistence."
            )
        return resolved_env_path
    if configured_path is not None:
        return configured_path.resolve()
    return (Path.cwd() / _PORTAL_STATE_DEFAULT_PATH).resolve()


def portal_transport(
    method: str,
    url: str,
    headers: dict[str, str],
    body: dict[str, object] | None,
    timeout: float,
    *,
    http_transport: httpx.BaseTransport | None = None,
) -> PlannerJsonResponse:
    """Send real portal JSON/forms without following a manager's 303 redirect."""
    try:
        with httpx.Client(
            timeout=timeout, follow_redirects=False, transport=http_transport
        ) as client:
            if headers.get("Content-Type") == "application/x-www-form-urlencoded":
                response = client.request(
                    method,
                    url,
                    headers=headers,
                    data={k: str(v) for k, v in (body or {}).items()},
                )
            else:
                response = client.request(method, url, headers=headers, json=body)
    except httpx.HTTPError as exc:
        raise CrossRepoSmokeError(f"Live portal transport failed: {exc}") from exc
    try:
        payload = response.json()
    except ValueError:
        payload = None
    return PlannerJsonResponse(response.status_code, payload, response.text)


def _portal_request(
    transport: Transport,
    *,
    method: str,
    path: str,
    token: str,
    body: dict[str, object] | None = None,
    form: bool = False,
    expected_status: int = 200,
    timeout: float = 10.0,
) -> object:
    headers = {"Authorization": f"Bearer {token}"}
    if form:
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    response = transport(method, _resolve_base_url().rstrip("/") + path, headers, body, timeout)
    if response.status_code != expected_status:
        raise CrossRepoSmokeError(
            f"Portal {method} {path} failed with HTTP {response.status_code}."
        )
    return response.body


def _parse_receipt(payload: object) -> PortalReceipt:
    try:
        return PortalReceipt.model_validate(payload)
    except ValidationError as exc:
        raise CrossRepoSmokeError("Portal returned an invalid receipt.") from exc


def verify_portal_receipt(
    expected: PortalReceipt,
    *,
    transport: Transport | None = None,
    timeout: float = 10.0,
) -> PortalReceipt:
    """Read only service state; the saved receipt cannot supply a missing decision."""
    query = urlencode({"snapshot_version": expected.snapshot_version})
    observed = _parse_receipt(
        _portal_request(
            transport or portal_transport,
            method="GET",
            path=f"/api/planner/portal-handoffs/{expected.handoff_id}?{query}",
            token=_resolve_planner_token(),
            timeout=timeout,
        )
    )
    if (
        observed.state != "decision_recorded"
        or observed.decision != "approved"
        or not observed.decision_at
    ):
        raise CrossRepoSmokeError(
            "Portal receipt must report decision_recorded/approved with a decision timestamp."
        )
    # observed_at necessarily changes across reads; all persisted identity/evidence must survive.
    if observed.model_dump(exclude={"observed_at"}) != expected.model_dump(exclude={"observed_at"}):
        raise CrossRepoSmokeError("Portal receipt changed after the manager decision/restart.")
    return observed


def _resolve_manager_token() -> str:
    manager_token = os.getenv("TPP_MANAGER_TOKEN", "").strip()
    if not manager_token:
        raise CrossRepoSmokeError(
            "TPP_MANAGER_TOKEN with VIEW and APPROVE permissions is required for the decision smoke."
        )
    return manager_token


_REVIEW_REVISION_RE = re.compile(
    r'<input[^>]*name="review_revision"[^>]*value="([^"]+)"', re.IGNORECASE
)


def _read_review_revision(
    transport: Transport, *, review_id: str, viewer_token: str, timeout: float
) -> str:
    """Read the revision token the manager form embeds, as a browser would."""
    path = f"/portal/manager/reviews/{review_id}?actor_role=manager"
    response = transport(
        "GET",
        _resolve_base_url().rstrip("/") + path,
        {"Authorization": f"Bearer {viewer_token}"},
        None,
        timeout,
    )
    if response.status_code != 200:
        raise CrossRepoSmokeError(f"Portal GET {path} failed with HTTP {response.status_code}.")
    match = _REVIEW_REVISION_RE.search(response.text or "")
    if match is None:
        raise CrossRepoSmokeError("Manager review page did not expose a review_revision token.")
    return match.group(1)


def _approve_manager_review(
    transport: Transport, *, review_id: str, manager_token: str, timeout: float
) -> None:
    review_revision = _read_review_revision(
        transport, review_id=review_id, viewer_token=manager_token, timeout=timeout
    )
    _portal_request(
        transport,
        method="POST",
        path=f"/portal/manager/reviews/{review_id}/decision",
        token=manager_token,
        body={
            "action": "approve",
            "rationale": "Synthetic cross-repo smoke approval",
            "review_revision": review_revision,
        },
        form=True,
        expected_status=303,
        timeout=timeout,
    )


def _record_portal_decision(*, transport: Transport, timeout: float) -> PortalReceipt:
    manager_token = _resolve_manager_token()
    token = _resolve_planner_token()
    handoff_id = "cross-repo-" + uuid4().hex
    version = "cross-repo-v1"
    prepared = _parse_receipt(
        _portal_request(
            transport,
            method="POST",
            path="/api/planner/portal-handoffs",
            token=token,
            body={
                "handoff_id": handoff_id,
                "snapshot_version": version,
                "answers": _portal_handoff_answers(date.today()),
            },
            timeout=timeout,
        )
    )
    if (
        prepared.handoff_id != handoff_id
        or prepared.snapshot_version != version
        or prepared.state != "prepared"
    ):
        raise CrossRepoSmokeError("Portal did not prepare the requested immutable snapshot.")
    _portal_request(
        transport,
        method="POST",
        path=f"/portal/review/{prepared.draft_id}/submit",
        token=token,
        timeout=timeout,
    )
    path = f"/api/planner/portal-handoffs/{handoff_id}?" + urlencode({"snapshot_version": version})
    pending = _parse_receipt(
        _portal_request(transport, method="GET", path=path, token=token, timeout=timeout)
    )
    if (
        pending.state != "pending_review"
        or not pending.review_id
        or not pending.execution_id
        or not pending.request_id
        or not pending.submitted_at
        or pending.draft_id != prepared.draft_id
        or pending.snapshot_sha256 != prepared.snapshot_sha256
    ):
        raise CrossRepoSmokeError(
            "Portal submission did not yield the bound pending manager review."
        )
    _approve_manager_review(
        transport,
        review_id=pending.review_id,
        manager_token=manager_token,
        timeout=timeout,
    )
    recorded = _parse_receipt(
        _portal_request(transport, method="GET", path=path, token=token, timeout=timeout)
    )
    if any(
        getattr(recorded, k) != getattr(pending, k)
        for k in (
            "handoff_id",
            "snapshot_version",
            "snapshot_sha256",
            "draft_id",
            "request_id",
            "execution_id",
            "review_id",
            "submitted_at",
        )
    ):
        raise CrossRepoSmokeError("Manager decision lost its immutable submission linkage.")
    return verify_portal_receipt(recorded, transport=transport, timeout=timeout)


def _consumer_identity(consumer: TripPlannerConsumer) -> Any:
    # The minted VIEW/CREATE bootstrap token is the trusted traveler credential; the
    # consumer forwards it as the owner's Authorization and never the manager token.
    return consumer.client_module.PortalOwnerIdentity(
        namespace=_CONSUMER_IDENTITY_NAMESPACE,
        subject=_CONSUMER_TRAVELER_USER_ID,
        authorization=f"Bearer {_resolve_planner_token()}",
    )


def _consumer_client(consumer: TripPlannerConsumer, identity: Any) -> Any:
    return consumer.client_module.OwnerPortalReceiptClient(lambda _user_id: identity)


def _consumer_identities(receipt: Any) -> dict[str, object]:
    return {field: getattr(receipt, field) for field in _CONSUMER_IDENTITY_FIELDS}


def _assert_consumer_approved(receipt: Any, *, context: str) -> None:
    if (
        receipt.state != "decision_recorded"
        or receipt.decision != "approved"
        or receipt.decision_at is None
    ):
        raise CrossRepoSmokeError(
            f"{context}: consumer readback must report decision_recorded/approved "
            f"with a decision timestamp (observed {receipt.state}/{receipt.decision})."
        )
    missing = [field for field, value in _consumer_identities(receipt).items() if not value]
    if missing:
        raise CrossRepoSmokeError(
            f"{context}: consumer readback lost identities: " + ", ".join(missing)
        )


def _consumer_result(
    consumer: TripPlannerConsumer, receipt: Any, state_record: dict[str, object]
) -> ConsumerSmokeResult:
    return ConsumerSmokeResult(
        consumer_sha=consumer.sha,
        handoff_id=receipt.handoff_id,
        snapshot_version=receipt.snapshot_version,
        draft_id=receipt.draft_id,
        request_id=receipt.request_id,
        execution_id=receipt.execution_id,
        review_id=receipt.review_id,
        state=receipt.state,
        decision=receipt.decision,
        state_record=state_record,
    )


def read_back_consumer_state(
    consumer: TripPlannerConsumer, state_record: dict[str, object]
) -> ConsumerSmokeResult:
    """Repeat the consumer-owned readback from retained state; never write to TPP."""

    if state_record.get("schema") != _CONSUMER_STATE_SCHEMA:
        raise CrossRepoSmokeError("Consumer state record has the wrong schema.")
    receipt_module = consumer.receipt_module
    try:
        identity = _consumer_identity(consumer)
        owner_binding = identity.owner_binding()
    except CrossRepoSmokeError:
        raise
    except Exception as exc:
        raise CrossRepoSmokeError(
            f"trip-planner consumer identity failed: {type(exc).__name__}: {exc}"
        ) from exc
    if state_record.get("owner") != owner_binding:
        raise CrossRepoSmokeError("Consumer state record belongs to a different owner.")
    try:
        binding = receipt_module.PortalReceiptBinding.model_validate(state_record.get("binding"))
        retained = receipt_module.validate_portal_receipt(
            state_record.get("receipt"), binding=binding
        )
        client = _consumer_client(consumer, identity)
        observed = receipt_module.validate_portal_receipt(
            client.read_receipt(
                identity=client.resolve_owner(_CONSUMER_TRAVELER_USER_ID),
                binding=binding,
            ),
            binding=binding,
            previous=retained,
        )
    except CrossRepoSmokeError:
        raise
    except Exception as exc:
        raise CrossRepoSmokeError(
            f"trip-planner consumer readback failed: {type(exc).__name__}: {exc}"
        ) from exc
    _assert_consumer_approved(retained, context="Retained consumer state")
    _assert_consumer_approved(observed, context="Consumer readback")
    if retained.model_dump(exclude={"observed_at"}) != observed.model_dump(exclude={"observed_at"}):
        raise CrossRepoSmokeError("Consumer readback changed after the manager decision/restart.")
    return _consumer_result(consumer, observed, state_record)


def run_consumer_smoke(
    consumer: TripPlannerConsumer,
    *,
    transport: Transport,
    timeout: float = 10.0,
) -> ConsumerSmokeResult:
    """Submit one synthetic request through trip-planner's own portal adapter."""

    manager_token = _resolve_manager_token()
    receipt_module = consumer.receipt_module
    handoff_id = "cross-repo-consumer-" + uuid4().hex
    snapshot_version = "cross-repo-consumer-v1"
    answers = {key: str(value) for key, value in _portal_handoff_answers(date.today()).items()}
    try:
        identity = _consumer_identity(consumer)
        owner_binding = identity.owner_binding()
        client = _consumer_client(consumer, identity)
        owner = client.resolve_owner(_CONSUMER_TRAVELER_USER_ID)
        prepared = client.prepare_handoff(
            identity=owner,
            handoff_id=handoff_id,
            snapshot_version=snapshot_version,
            answers=answers,
        )
        if prepared.state != "prepared":
            raise CrossRepoSmokeError(
                f"Consumer preparation returned {prepared.state}, not prepared."
            )
        binding = receipt_module.PortalReceiptBinding.model_validate(
            prepared.model_dump(include=set(receipt_module.PortalReceiptBinding.model_fields))
        )
        client.submit_request(identity=owner, binding=binding)
        pending = receipt_module.validate_portal_receipt(
            client.read_receipt(identity=owner, binding=binding),
            binding=binding,
            previous=prepared,
        )
        if pending.state != "pending_review" or not pending.review_id:
            raise CrossRepoSmokeError(
                f"Consumer submission yielded {pending.state}, not a pending manager review."
            )
        _approve_manager_review(
            transport,
            review_id=pending.review_id,
            manager_token=manager_token,
            timeout=timeout,
        )
        recorded = receipt_module.validate_portal_receipt(
            client.read_receipt(identity=owner, binding=binding),
            binding=binding,
            previous=pending,
        )
    except CrossRepoSmokeError:
        raise
    except Exception as exc:
        raise CrossRepoSmokeError(
            f"trip-planner consumer adapter failed: {type(exc).__name__}: {exc}"
        ) from exc
    _assert_consumer_approved(recorded, context="Consumer decision")
    pending_identities = _consumer_identities(pending)
    if _consumer_identities(recorded) != pending_identities:
        raise CrossRepoSmokeError("Consumer decision lost its immutable submission linkage.")
    state_record: dict[str, object] = {
        "schema": _CONSUMER_STATE_SCHEMA,
        "consumer_sha": consumer.sha,
        "owner": owner_binding,
        "binding": binding.model_dump(mode="json"),
        "receipt": recorded.model_dump(mode="json"),
    }
    # Round-trip the retained state through JSON so the pre-restart readback exercises
    # the same serialized record the post-restart step reloads.
    return read_back_consumer_state(consumer, json.loads(json.dumps(state_record)))


def run_cross_repo_smoke(
    *,
    trip_planner_root: Path,
    state_path: Path | None = None,
    transport: Transport | None = None,
    timeout: float = 10.0,
) -> CrossRepoSmokeResult:
    """Run the cross-repo smoke through the live planner-facing HTTP transport.

    The producer-only diagnostics (submission, status, evaluation, smoke-written
    TripState and the TPP-decoded portal receipt) are reported separately from the
    consumer result, which only trip-planner's own adapter and models produce.
    """

    request_payload, response_payload = _validate_trip_planner_contracts(trip_planner_root)
    consumer = _load_trip_planner_consumer(trip_planner_root)
    trip_plan = _proposal_submission_trip_plan(date.today())
    proposal_request = _proposal_request_from_trip_planner_fixture(request_payload)
    trip_id = _string_field(proposal_request, "trip_id", context="planner proposal request")
    trip_plan["trip_id"] = trip_id
    base_url = _resolve_base_url()
    token = _resolve_planner_token()
    resolved_state_path = _resolve_state_path(state_path)

    client = TravelPlanPermissionClient(
        base_url=base_url,
        token=token,
        timeout=timeout,
        transport=transport or urllib_transport,
    )
    try:
        submit_contract = client.submit_proposal(
            trip_plan=trip_plan,
            request_payload=proposal_request,
        )
        _assert_submit_echoes_planner_fixture(
            submit_contract=submit_contract,
            proposal_request=proposal_request,
            response_payload=response_payload,
        )
        result_payload = submit_contract.result_payload
        proposal_id = result_payload.get("proposal_id")
        execution_id = result_payload.get("execution_id")
        if not isinstance(proposal_id, str) or not proposal_id:
            raise CrossRepoSmokeError("Proposal submission did not return a proposal_id.")
        if not isinstance(execution_id, str) or not execution_id:
            raise CrossRepoSmokeError("Proposal submission did not return an execution_id.")

        _assert_state_store_reloads(
            state_path=resolved_state_path,
            proposal_id=proposal_id,
            execution_id=execution_id,
            trip_id=trip_id,
        )

        status_contract = client.poll_status(
            proposal_id=proposal_id,
            execution_id=execution_id,
        )
        _assert_status_contract(status_contract=status_contract, execution_id=execution_id)

        evaluation = client.fetch_evaluation_result(execution_id=execution_id)
        if evaluation.proposal_id != proposal_id or evaluation.execution_id != execution_id:
            raise CrossRepoSmokeError("Reloaded evaluation lost proposal/execution linkage.")
        _persist_trip_state(
            state_path=resolved_state_path,
            execution_id=execution_id,
            trip_id=trip_id,
            trip_plan=trip_plan,
            evaluation_outcome=evaluation.outcome,
            policy_result=evaluation.policy_result.model_dump(mode="json"),
            blocking_issues=[issue.model_dump(mode="json") for issue in evaluation.blocking_issues],
        )
        _assert_trip_state_reloads(
            state_path=resolved_state_path,
            execution_id=execution_id,
            trip_id=trip_id,
            expected_outcome=evaluation.outcome,
        )
    except PlannerTransportError as exc:
        raise CrossRepoSmokeError(f"Live planner transport failed: {exc}") from exc

    receipt = _record_portal_decision(transport=transport or portal_transport, timeout=timeout)
    consumer_result = run_consumer_smoke(
        consumer, transport=transport or portal_transport, timeout=timeout
    )

    return CrossRepoSmokeResult(
        trip_planner_root=trip_planner_root,
        state_path=resolved_state_path,
        trip_id=trip_id,
        proposal_id=proposal_id,
        execution_id=execution_id,
        outcome=evaluation.outcome,
        trip_state_persisted=True,
        portal_receipt=receipt,
        consumer=consumer_result,
    )


def _print_consumer_readback(result: ConsumerSmokeResult, *, when: str) -> None:
    print(
        f"consumer readback {when}: {result.state}/{result.decision} "
        f"handoff={result.handoff_id} snapshot_version={result.snapshot_version} "
        f"draft={result.draft_id} request={result.request_id} "
        f"execution={result.execution_id} review={result.review_id}"
    )


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        if args.verify_receipt:
            expected = _parse_receipt(_load_json(args.verify_receipt))
            receipt = verify_portal_receipt(expected)
            print(
                f"portal receipt after service restart: decision_recorded/approved for {receipt.handoff_id}"
            )
            return 0
        trip_planner_root = _resolve_trip_planner_root(args.trip_planner_root)
        if args.verify_consumer_state:
            consumer = _load_trip_planner_consumer(trip_planner_root)
            print(f"consumer SHA executed: {consumer.sha}")
            readback = read_back_consumer_state(consumer, _load_json(args.verify_consumer_state))
            _print_consumer_readback(readback, when="after service restart")
            return 0
        state_path = Path(args.state_path).expanduser().resolve() if args.state_path else None
        result = run_cross_repo_smoke(
            trip_planner_root=trip_planner_root,
            state_path=state_path,
        )
        print("producer-only diagnostics (TPP entry points and TPP-decoded records):")
        print(f"trip-planner contracts: ok at {result.trip_planner_root}")
        print(f"proposal submission: ok for {result.proposal_id}")
        print(f"proposal status reload: ok for {result.execution_id}")
        print(f"evaluation reload: ok with outcome {result.outcome}")
        print(f"TripState store round trip: ok for {result.execution_id} (smoke-written record)")
        print(f"portal receipt: decision_recorded/approved for {result.portal_receipt.handoff_id}")
        if args.receipt_output:
            args.receipt_output.write_text(
                result.portal_receipt.model_dump_json(indent=2) + "\n", encoding="utf-8"
            )
        if result.consumer is None:
            raise CrossRepoSmokeError("The two-app check did not run the trip-planner consumer.")
        print("consumer two-app check (trip-planner adapter and receipt models):")
        print(f"consumer SHA executed: {result.consumer.consumer_sha}")
        _print_consumer_readback(result.consumer, when="before service restart")
        if args.consumer_state_output:
            args.consumer_state_output.write_text(
                json.dumps(result.consumer.state_record, indent=2) + "\n",
                encoding="utf-8",
            )
    except (CrossRepoSmokeError, OSError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
