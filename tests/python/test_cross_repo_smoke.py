from __future__ import annotations

import ast
import inspect
import json
import os
import textwrap
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from urllib.parse import urlparse

import pytest
from fastapi.testclient import TestClient

import travel_plan_permission.cross_repo_smoke as cross_repo_smoke
import travel_plan_permission.validation as validation
from travel_plan_permission.cross_repo_smoke import (
    CrossRepoSmokeError,
    _assert_status_contract,
    _assert_submit_echoes_planner_fixture,
    _load_json,
    _object_field,
    _string_field,
    main,
    run_cross_repo_smoke,
)
from travel_plan_permission.http_service import PlannerProposalStore, create_app
from travel_plan_permission.persistence import resolve_portal_state_store
from travel_plan_permission.planner_auth import mint_bootstrap_token
from travel_plan_permission.planner_client import PlannerJsonResponse
from travel_plan_permission.policy_api import (
    PlannerCorrelationId,
    PlannerProposalEvaluationRequest,
    PlannerProposalExecutionStatus,
    PlannerProposalOperationResponse,
    PlannerProposalStatusRequest,
    PlannerProposalSubmissionRequest,
    TripPlan,
    get_evaluation_result,
    poll_execution_status,
    submit_proposal,
)
from travel_plan_permission.security import Permission

from .test_http_service import _set_bootstrap_runtime_env

_FAKE_CONSUMER_RECEIPT = textwrap.dedent('''
    """Test double for trip-planner's consumer receipt models (decodes on its own)."""

    from datetime import datetime

    from pydantic import BaseModel, ConfigDict


    class PortalReceiptBinding(BaseModel):
        model_config = ConfigDict(extra="forbid", frozen=True)

        handoff_id: str
        snapshot_version: str
        snapshot_sha256: str
        draft_id: str


    class TPPPortalReceipt(PortalReceiptBinding):
        contract_version: str
        state: str
        prepared_at: datetime
        observed_at: datetime
        request_id: str | None
        execution_id: str | None
        review_id: str | None
        submitted_at: datetime | None
        decision: str | None
        decision_at: datetime | None


    def decode_receipt(payload):
        return TPPPortalReceipt.model_validate(payload)


    def validate_portal_receipt(payload, *, binding, previous=None):
        receipt = decode_receipt(payload)
        if any(
            getattr(receipt, key) != getattr(binding, key)
            for key in PortalReceiptBinding.model_fields
        ):
            raise ValueError("receipt does not match the prepared snapshot")
        return receipt
    ''')

_FAKE_CONSUMER_CLIENT = textwrap.dedent('''
    """Test double for trip-planner's OwnerPortalReceiptClient over the harness transport."""

    import os
    from dataclasses import dataclass, field
    from urllib.parse import quote, urlencode

    from travel_plan_permission import cross_repo_smoke as _harness

    from .portal_receipt import decode_receipt


    @dataclass(frozen=True)
    class PortalOwnerIdentity:
        namespace: str
        subject: str
        authorization: str = field(repr=False, compare=False)

        def owner_binding(self):
            return {"namespace": self.namespace, "subject": self.subject}


    class OwnerPortalReceiptClient:
        def __init__(self, identity_resolver):
            self._identity_resolver = identity_resolver

        def resolve_owner(self, user_id):
            return self._identity_resolver(user_id)

        def _call(self, identity, method, path, body=None):
            response = _harness.portal_transport(
                method,
                os.environ["TPP_BASE_URL"].rstrip("/") + path,
                {"Authorization": identity.authorization},
                body,
                10.0,
            )
            if response.status_code != 200:
                raise RuntimeError(f"portal HTTP {response.status_code}")
            return response.body

        def prepare_handoff(self, *, identity, handoff_id, snapshot_version, answers):
            body = {
                "handoff_id": handoff_id,
                "snapshot_version": snapshot_version,
                "answers": answers,
            }
            return decode_receipt(
                self._call(identity, "POST", "/api/planner/portal-handoffs", body)
            )

        def read_receipt(self, *, identity, binding):
            query = urlencode({"snapshot_version": binding.snapshot_version})
            path = f"/api/planner/portal-handoffs/{quote(binding.handoff_id, safe='')}?{query}"
            return self._call(identity, "GET", path)

        def submit_request(self, *, identity, binding):
            self._call(identity, "POST", f"/portal/review/{quote(binding.draft_id, safe='')}/submit")
    ''')


def _write_trip_planner_consumer(root: Path) -> None:
    package = root / "trip_planner" / "integrations" / "tpp"
    package.mkdir(parents=True)
    for init in (
        root / "trip_planner" / "__init__.py",
        root / "trip_planner" / "integrations" / "__init__.py",
        package / "__init__.py",
    ):
        init.write_text("", encoding="utf-8")
    (package / "portal_receipt.py").write_text(_FAKE_CONSUMER_RECEIPT, encoding="utf-8")
    (package / "portal_receipt_client.py").write_text(_FAKE_CONSUMER_CLIENT, encoding="utf-8")


def _write_trip_planner_contracts(root: Path, *, consumer: bool = True) -> None:
    contracts = root / "docs" / "contracts"
    fixtures = root / "tests" / "fixtures" / "integrations" / "tpp"
    contracts.mkdir(parents=True)
    fixtures.mkdir(parents=True)
    (contracts / "tpp-proposal-execution.md").write_text(
        "\n".join(
            [
                "# TPP Proposal Submission And Result Storage",
                "Persist the returned `ProposalSubmissionRecord` with explicit linkage.",
                "The harness covers status polling after proposal submission.",
            ]
        ),
        encoding="utf-8",
    )
    (contracts / "tpp-execution-contracts.md").write_text(
        "\n".join(
            [
                "# TPP Execution Contracts",
                "Preserve correlation identifiers across every round-trip.",
            ]
        ),
        encoding="utf-8",
    )
    (fixtures / "proposal_submit_deferred.json").write_text(
        json.dumps(
            {
                "request": {
                    "operation": "submit_proposal",
                    "request_id": "req-submit-001",
                    "transport_pattern": "deferred",
                    "trip_id": "trip-planner-fixture-001",
                    "proposal_id": "planner-proposal-123",
                    "proposal_version": "planner-proposal-v2",
                    "organization_id": "org-fixture",
                    "payload": {"proposal_ref": "planner-proposal-123"},
                },
                "response": {
                    "operation": "submit_proposal",
                    "execution_status": {"state": "deferred", "terminal": False},
                    "result_payload": {"execution_id": "exec-001"},
                },
            }
        ),
        encoding="utf-8",
    )
    if consumer:
        _write_trip_planner_consumer(root)


def _configure_live_smoke_env(monkeypatch: pytest.MonkeyPatch, state_path: Path) -> None:
    _set_bootstrap_runtime_env(monkeypatch)
    monkeypatch.setattr(cross_repo_smoke, "portal_transport", _LivePlannerTransport())
    monkeypatch.setenv("TPP_BASE_URL", "http://live-tpp.test")
    for name, subject, permissions in (
        ("TPP_PLANNER_TOKEN", "smoke-traveler", (Permission.VIEW, Permission.CREATE)),
        ("TPP_MANAGER_TOKEN", "smoke-manager", (Permission.APPROVE,)),
    ):
        monkeypatch.setenv(
            name,
            mint_bootstrap_token(
                subject=subject,
                permissions=permissions,
                provider="google",
                secret="bootstrap-secret-123",
                expires_in_seconds=600,
            ),
        )
    monkeypatch.setenv("TPP_PORTAL_STATE_PATH", str(state_path))


class _LivePlannerTransport:
    @staticmethod
    def _close_store(store: PlannerProposalStore) -> None:
        if store.store is not None:
            store.store.close()

    def __call__(
        self,
        method: str,
        url: str,
        headers: dict[str, str],
        json_body: dict[str, object] | None,
        timeout: float,
    ) -> PlannerJsonResponse:
        assert timeout > 0
        allowed_authorizations = {"Bearer " + os.environ["TPP_PLANNER_TOKEN"]}
        manager_token = os.environ.get("TPP_MANAGER_TOKEN", "").strip()
        if manager_token:
            allowed_authorizations.add("Bearer " + manager_token)
        assert headers["Authorization"] in allowed_authorizations
        path = urlparse(url).path
        state_path = Path(os.environ["TPP_PORTAL_STATE_PATH"])
        store = PlannerProposalStore(state_path=state_path)
        try:
            if path.startswith(("/api/planner/portal-handoffs", "/portal/")):
                with TestClient(create_app(store)) as client:
                    options = (
                        {"data": json_body}
                        if headers.get("Content-Type") == "application/x-www-form-urlencoded"
                        else {"json": json_body}
                    )
                    response = client.request(
                        method, url, headers=headers, follow_redirects=False, **options
                    )
                    try:
                        body = response.json()
                    except ValueError:
                        body = None
                    return PlannerJsonResponse(response.status_code, body, response.text)
            return self._dispatch(method, path, json_body, store)
        finally:
            self._close_store(store)

    def _dispatch(
        self,
        method: str,
        path: str,
        json_body: dict[str, object] | None,
        store: PlannerProposalStore,
    ) -> PlannerJsonResponse:
        if method == "POST" and path == "/api/planner/proposals":
            assert isinstance(json_body, dict)
            trip_plan = TripPlan.model_validate(json_body["trip_plan"])
            proposal_request = PlannerProposalSubmissionRequest.model_validate(json_body["request"])
            response = submit_proposal(trip_plan, proposal_request)
            store.record_submission(trip_plan, proposal_request, response)
            return PlannerJsonResponse(200, response.model_dump(mode="json"), "")

        if method == "GET" and path.startswith("/api/planner/proposals/"):
            parts = path.split("/")
            proposal_id = parts[4]
            execution_id = parts[6]
            stored = store.lookup_submission(execution_id)
            assert stored is not None
            response = poll_execution_status(
                stored.trip_plan,
                PlannerProposalStatusRequest(
                    trip_id=stored.request.trip_id,
                    proposal_id=proposal_id,
                    proposal_version=stored.request.proposal_version,
                    execution_id=execution_id,
                ),
            )
            return PlannerJsonResponse(200, response.model_dump(mode="json"), "")

        if method == "GET" and path.startswith("/api/planner/executions/"):
            execution_id = path.split("/")[4]
            stored = store.lookup_submission(execution_id)
            assert stored is not None
            evaluation_response = get_evaluation_result(
                stored.trip_plan,
                PlannerProposalEvaluationRequest(
                    trip_id=stored.request.trip_id,
                    proposal_id=stored.request.proposal_id,
                    proposal_version=stored.request.proposal_version,
                    execution_id=execution_id,
                ),
            )
            return PlannerJsonResponse(200, evaluation_response.model_dump(mode="json"), "")

        return PlannerJsonResponse(404, {"detail": f"unhandled {method} {path}"}, "")


class _RecordingTransport:
    def __init__(self, inner: _LivePlannerTransport) -> None:
        self._inner = inner
        self.post_count = 0

    def __call__(
        self,
        method: str,
        url: str,
        headers: dict[str, str],
        json_body: dict[str, object] | None,
        timeout: float,
    ) -> PlannerJsonResponse:
        if method == "POST":
            self.post_count += 1
        return self._inner(method, url, headers, json_body, timeout)


def test_cross_repo_smoke_proves_submission_status_evaluation_and_reload(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    trip_planner_root = tmp_path / "trip-planner"
    _write_trip_planner_contracts(trip_planner_root)
    state_path = tmp_path / "tpp-state.sqlite3"
    _configure_live_smoke_env(monkeypatch, state_path)

    result = run_cross_repo_smoke(
        trip_planner_root=trip_planner_root,
        state_path=state_path,
        transport=_LivePlannerTransport(),
    )

    assert result.trip_id == "trip-planner-fixture-001"
    assert result.proposal_id == "planner-proposal-123"
    assert result.execution_id
    assert result.outcome in {"compliant", "non_compliant", "exception_required"}
    assert result.trip_state_persisted is True
    store = resolve_portal_state_store(state_path)
    assert store is not None
    persisted = store.load_snapshot()
    store.close()
    assert persisted is not None
    assert result.execution_id in persisted["proposals_by_execution_id"]
    assert persisted["plans_by_trip_id"][result.trip_id]["trip_id"] == result.trip_id
    stored = persisted["proposals_by_execution_id"][result.execution_id]
    assert stored["request"]["proposal_version"] == "planner-proposal-v2"
    assert stored["request"]["payload"] == {"proposal_ref": "planner-proposal-123"}
    trip_state = persisted["trip_states_by_execution_id"][result.execution_id]
    assert trip_state["planner_turn"]["source"] == "trip_planner"
    assert trip_state["planner_turn"]["execution_id"] == result.execution_id
    assert trip_state["policy_result"]
    assert trip_state["checkpoint_metadata"]["state_model"] == "TripState"
    assert trip_state["checkpoint_metadata"]["trip_id"] == result.trip_id
    assert trip_state["follow_up_action"]["policy_status"] == result.outcome
    assert trip_state["follow_up_action"]["execution_id"] == result.execution_id


def test_cross_repo_smoke_persists_trip_state_after_evaluation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    trip_planner_root = tmp_path / "trip-planner"
    _write_trip_planner_contracts(trip_planner_root)
    state_path = tmp_path / "trip-state.sqlite3"
    _configure_live_smoke_env(monkeypatch, state_path)

    result = run_cross_repo_smoke(
        trip_planner_root=trip_planner_root,
        state_path=state_path,
        transport=_LivePlannerTransport(),
    )

    store = resolve_portal_state_store(state_path)
    assert store is not None
    persisted = store.load_snapshot()
    store.close()
    assert persisted is not None
    trip_states = persisted["trip_states_by_execution_id"]
    assert result.execution_id in trip_states
    trip_state = trip_states[result.execution_id]
    assert trip_state["planner_turn"] == {
        "source": "trip_planner",
        "execution_id": result.execution_id,
    }
    assert trip_state["checkpoint_metadata"]["state_model"] == "TripState"
    assert trip_state["checkpoint_metadata"]["policy_status"] == result.outcome
    assert trip_state["follow_up_action"]["source"] == "policy_check"
    assert trip_state["follow_up_action"]["trip_id"] == result.trip_id
    assert trip_state["policy_result"]["policy_version"]


def test_cross_repo_smoke_fails_when_trip_state_persistence_is_skipped(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    trip_planner_root = tmp_path / "trip-planner"
    _write_trip_planner_contracts(trip_planner_root)
    state_path = tmp_path / "missing-trip-state.sqlite3"
    _configure_live_smoke_env(monkeypatch, state_path)

    def _skip_trip_state_persistence(**_: object) -> None:
        return None

    monkeypatch.setattr(
        cross_repo_smoke,
        "_persist_trip_state",
        _skip_trip_state_persistence,
    )

    with pytest.raises(CrossRepoSmokeError, match="TripState state does not contain execution_id"):
        run_cross_repo_smoke(
            trip_planner_root=trip_planner_root,
            state_path=state_path,
            transport=_LivePlannerTransport(),
        )


def test_run_cross_repo_smoke_uses_live_client_instead_of_direct_policy_calls() -> None:
    source = textwrap.dedent(inspect.getsource(cross_repo_smoke.run_cross_repo_smoke))
    tree = ast.parse(source)
    client_variables = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Assign):
            continue
        if not isinstance(node.value, ast.Call):
            continue
        if not isinstance(node.value.func, ast.Name):
            continue
        if node.value.func.id != "TravelPlanPermissionClient":
            continue
        for target in node.targets:
            if isinstance(target, ast.Name):
                client_variables.add(target.id)

    client_method_calls = set()
    forbidden_direct_calls = set()
    forbidden_non_client_method_calls = set()
    forbidden_policy_calls = {
        "get_policy_snapshot",
        "submit_proposal",
        "poll_execution_status",
        "get_evaluation_result",
    }
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        if isinstance(node.func, ast.Name):
            if node.func.id in forbidden_policy_calls:
                forbidden_direct_calls.add(node.func.id)
            continue
        if not isinstance(node.func, ast.Attribute):
            continue
        if isinstance(node.func.value, ast.Name) and node.func.value.id in client_variables:
            client_method_calls.add(node.func.attr)
            continue
        if node.func.attr in forbidden_policy_calls:
            forbidden_non_client_method_calls.add(node.func.attr)

    assert client_variables == {"client"}
    assert {
        "submit_proposal",
        "poll_status",
        "fetch_evaluation_result",
    }.issubset(client_method_calls)
    assert not forbidden_direct_calls
    assert not forbidden_non_client_method_calls


def test_cross_repo_smoke_cli_reports_missing_trip_planner_checkout(
    tmp_path: Path,
    capsys,
) -> None:
    missing_root = tmp_path / "missing-trip-planner"

    exit_code = main(["--trip-planner-root", str(missing_root)])

    captured = capsys.readouterr()
    assert exit_code == 1
    assert "trip-planner checkout is missing required TPP contract files" in captured.err


def test_cross_repo_smoke_resolves_root_via_trip_planner_repo_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys,
) -> None:
    """TRIP_PLANNER_REPO env var is used when no --trip-planner-root arg is given.

    This mirrors the sibling-checkout layout used by the cross-repo-smoke CI job,
    where the workflow sets TRIP_PLANNER_REPO=${{ github.workspace }}/trip-planner.
    """
    trip_planner_root = tmp_path / "trip-planner"
    _write_trip_planner_contracts(trip_planner_root)
    state_path = tmp_path / "env-state.sqlite3"
    _configure_live_smoke_env(monkeypatch, state_path)
    monkeypatch.setattr(cross_repo_smoke, "urllib_transport", _LivePlannerTransport())
    monkeypatch.setenv("TRIP_PLANNER_REPO", str(trip_planner_root))

    exit_code = main(["--state-path", str(state_path)])

    assert exit_code == 0
    captured = capsys.readouterr()
    assert "trip-planner contracts: ok" in captured.out
    assert "TripState store round trip: ok" in captured.out


def test_cross_repo_smoke_resolves_root_via_sibling_checkout_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys,
) -> None:
    """../trip-planner fallback is used when neither arg nor env var is set.

    This covers the local developer layout where the trip-planner repo is checked
    out as a sibling directory alongside Travel-Plan-Permission.
    """
    trip_planner_root = tmp_path / "trip-planner"
    _write_trip_planner_contracts(trip_planner_root)
    state_path = tmp_path / "fallback-state.sqlite3"
    _configure_live_smoke_env(monkeypatch, state_path)
    monkeypatch.setattr(cross_repo_smoke, "urllib_transport", _LivePlannerTransport())
    # Simulate CWD being inside the TPP checkout (tmp_path / "travel-plan-permission")
    tpp_dir = tmp_path / "travel-plan-permission"
    tpp_dir.mkdir()
    monkeypatch.delenv("TRIP_PLANNER_REPO", raising=False)
    monkeypatch.chdir(tpp_dir)

    exit_code = main(["--state-path", str(state_path)])

    assert exit_code == 0
    captured = capsys.readouterr()
    assert "trip-planner contracts: ok" in captured.out
    assert "TripState store round trip: ok" in captured.out


def test_cross_repo_smoke_fails_when_fixture_operation_is_renamed(
    tmp_path: Path,
    capsys,
) -> None:
    """A fixture with a renamed operation (broken contract) causes exit code 1.

    This mirrors the scenario where submit_proposal is renamed on either side
    of the contract boundary — the harness catches the mismatch and fails the job.
    """
    trip_planner_root = tmp_path / "trip-planner"
    contracts = trip_planner_root / "docs" / "contracts"
    fixtures = trip_planner_root / "tests" / "fixtures" / "integrations" / "tpp"
    contracts.mkdir(parents=True)
    fixtures.mkdir(parents=True)
    (contracts / "tpp-proposal-execution.md").write_text(
        "# TPP Proposal Submission And Result Storage\n"
        "Persist the returned `ProposalSubmissionRecord` with explicit linkage.\n"
        "The harness covers status polling after proposal submission.\n",
        encoding="utf-8",
    )
    (contracts / "tpp-execution-contracts.md").write_text(
        "# TPP Execution Contracts\nPreserve correlation identifiers across every round-trip.\n",
        encoding="utf-8",
    )
    # Deliberately broken: operation renamed from "submit_proposal" to "submit_trip"
    (fixtures / "proposal_submit_deferred.json").write_text(
        json.dumps(
            {
                "request": {
                    "operation": "submit_trip",  # broken — was "submit_proposal"
                    "trip_id": "trip-001",
                    "proposal_id": "prop-001",
                    "payload": {},
                },
                "response": {
                    "operation": "submit_trip",
                    "execution_status": {"state": "deferred", "terminal": False},
                    "result_payload": {"execution_id": "exec-001"},
                },
            }
        ),
        encoding="utf-8",
    )

    exit_code = main(["--trip-planner-root", str(trip_planner_root)])

    captured = capsys.readouterr()
    assert exit_code == 1
    assert "must submit a proposal" in captured.err


# ---------------------------------------------------------------------------
# Unit tests for internal helpers — cover error branches not hit by integration
# ---------------------------------------------------------------------------


def _make_op_response(**kwargs) -> PlannerProposalOperationResponse:
    defaults: dict = {
        "operation": "submit_proposal",
        "submission_status": "pending",
        "request_id": "req-1",
        "correlation_id": PlannerCorrelationId(value="corr-1"),
        "transport_pattern": "deferred",
        "received_at": datetime.now(UTC),
    }
    defaults.update(kwargs)
    return PlannerProposalOperationResponse(**defaults)


def _make_exec_status(**kwargs) -> PlannerProposalExecutionStatus:
    defaults: dict = {
        "state": "deferred",
        "terminal": False,
        "summary": "deferred",
        "external_status": "202 Accepted",
        "poll_after_seconds": 30.0,
    }
    defaults.update(kwargs)
    return PlannerProposalExecutionStatus(**defaults)


# -- _load_json ---------------------------------------------------------------


def test_load_json_raises_for_missing_file(tmp_path: Path) -> None:
    with pytest.raises(CrossRepoSmokeError, match="Required smoke fixture is missing"):
        _load_json(tmp_path / "nonexistent.json")


def test_load_json_raises_for_non_dict_content(tmp_path: Path) -> None:
    path = tmp_path / "bad.json"
    path.write_text("[1, 2, 3]", encoding="utf-8")
    with pytest.raises(CrossRepoSmokeError, match="must contain a JSON object"):
        _load_json(path)


# -- _object_field ------------------------------------------------------------


def test_object_field_raises_when_value_is_not_dict() -> None:
    with pytest.raises(CrossRepoSmokeError, match="must include an object field"):
        _object_field({"key": "not-a-dict"}, "key", context="ctx")


def test_object_field_raises_for_non_string_keys() -> None:
    with pytest.raises(CrossRepoSmokeError, match=r"ctx\.key must use string keys"):
        _object_field({"key": {1: "integer-key"}}, "key", context="ctx")


# -- _string_field ------------------------------------------------------------


def test_string_field_raises_when_field_is_missing() -> None:
    with pytest.raises(CrossRepoSmokeError, match="must include a non-empty string field"):
        _string_field({}, "missing_key", context="ctx")


def test_string_field_raises_when_field_is_empty() -> None:
    with pytest.raises(CrossRepoSmokeError, match="must include a non-empty string field"):
        _string_field({"key": ""}, "key", context="ctx")


# -- _validate_trip_planner_contracts -----------------------------------------


def test_validate_contracts_raises_when_doc_phrases_missing(tmp_path: Path) -> None:
    contracts = tmp_path / "docs" / "contracts"
    fixtures = tmp_path / "tests" / "fixtures" / "integrations" / "tpp"
    contracts.mkdir(parents=True)
    fixtures.mkdir(parents=True)
    (contracts / "tpp-proposal-execution.md").write_text(
        "# TPP\nNo required phrases here.", encoding="utf-8"
    )
    (contracts / "tpp-execution-contracts.md").write_text(
        "# Contracts\nAlso missing.", encoding="utf-8"
    )
    (fixtures / "proposal_submit_deferred.json").write_text(
        json.dumps(
            {
                "request": {
                    "operation": "submit_proposal",
                    "trip_id": "t1",
                    "proposal_id": "p1",
                    "payload": {},
                },
                "response": {
                    "operation": "submit_proposal",
                    "result_payload": {"execution_id": "e1"},
                },
            }
        ),
        encoding="utf-8",
    )

    with pytest.raises(CrossRepoSmokeError, match="missing required contract language"):
        from travel_plan_permission.cross_repo_smoke import (
            _validate_trip_planner_contracts,
        )

        _validate_trip_planner_contracts(tmp_path)


def test_validate_contracts_raises_when_response_operation_wrong(
    tmp_path: Path,
) -> None:
    contracts = tmp_path / "docs" / "contracts"
    fixtures = tmp_path / "tests" / "fixtures" / "integrations" / "tpp"
    contracts.mkdir(parents=True)
    fixtures.mkdir(parents=True)
    (contracts / "tpp-proposal-execution.md").write_text(
        "Persist the returned `ProposalSubmissionRecord`\nstatus polling\n",
        encoding="utf-8",
    )
    (contracts / "tpp-execution-contracts.md").write_text(
        "correlation identifiers\n", encoding="utf-8"
    )
    (fixtures / "proposal_submit_deferred.json").write_text(
        json.dumps(
            {
                "request": {
                    "operation": "submit_proposal",
                    "trip_id": "t1",
                    "proposal_id": "p1",
                    "payload": {},
                },
                "response": {
                    "operation": "wrong_operation",  # broken response op
                    "result_payload": {"execution_id": "e1"},
                },
            }
        ),
        encoding="utf-8",
    )

    with pytest.raises(CrossRepoSmokeError, match="fixture response must submit a proposal"):
        from travel_plan_permission.cross_repo_smoke import (
            _validate_trip_planner_contracts,
        )

        _validate_trip_planner_contracts(tmp_path)


# -- _proposal_request_from_trip_planner_fixture (missing proposal_version) --


def test_cross_repo_smoke_uses_default_proposal_version_when_fixture_omits_it(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    trip_planner_root = tmp_path / "trip-planner"
    contracts = trip_planner_root / "docs" / "contracts"
    fixtures = trip_planner_root / "tests" / "fixtures" / "integrations" / "tpp"
    contracts.mkdir(parents=True)
    fixtures.mkdir(parents=True)
    (contracts / "tpp-proposal-execution.md").write_text(
        "Persist the returned `ProposalSubmissionRecord`\nstatus polling\n",
        encoding="utf-8",
    )
    (contracts / "tpp-execution-contracts.md").write_text(
        "correlation identifiers\n", encoding="utf-8"
    )
    # Fixture intentionally omits proposal_version so the default is used
    (fixtures / "proposal_submit_deferred.json").write_text(
        json.dumps(
            {
                "request": {
                    "operation": "submit_proposal",
                    "trip_id": "trip-no-version",
                    "proposal_id": "prop-no-version",
                    "transport_pattern": "deferred",
                    "payload": {"ref": "p1"},
                },
                "response": {
                    "operation": "submit_proposal",
                    "result_payload": {"execution_id": "exec-no-version"},
                },
            }
        ),
        encoding="utf-8",
    )
    _write_trip_planner_consumer(trip_planner_root)
    state_path = tmp_path / "state.sqlite3"
    _configure_live_smoke_env(monkeypatch, state_path)

    result = run_cross_repo_smoke(
        trip_planner_root=trip_planner_root,
        state_path=state_path,
        transport=_LivePlannerTransport(),
    )

    assert result.proposal_id == "prop-no-version"


# -- _assert_submit_echoes_planner_fixture ------------------------------------


def test_assert_submit_echoes_raises_on_operation_mismatch() -> None:
    contract = _make_op_response(
        operation="submit_proposal",
        result_payload={"trip_id": "t", "proposal_id": "p", "proposal_version": "v"},
    )
    with pytest.raises(CrossRepoSmokeError, match="did not echo the planner operation"):
        _assert_submit_echoes_planner_fixture(
            submit_contract=contract,
            proposal_request={
                "trip_id": "t",
                "proposal_id": "p",
                "proposal_version": "v",
                "transport_pattern": "deferred",
            },
            response_payload={"operation": "other_op"},
        )


def test_assert_submit_echoes_raises_on_transport_pattern_mismatch() -> None:
    contract = _make_op_response(
        transport_pattern="sync",
        result_payload={"trip_id": "t", "proposal_id": "p", "proposal_version": "v"},
    )
    with pytest.raises(CrossRepoSmokeError, match="did not preserve transport_pattern"):
        _assert_submit_echoes_planner_fixture(
            submit_contract=contract,
            proposal_request={
                "trip_id": "t",
                "proposal_id": "p",
                "proposal_version": "v",
                "transport_pattern": "deferred",
            },
            response_payload={"operation": "submit_proposal"},
        )


def test_assert_submit_echoes_raises_on_field_mismatch() -> None:
    contract = _make_op_response(
        result_payload={
            "trip_id": "wrong-trip",
            "proposal_id": "p",
            "proposal_version": "v",
        }
    )
    with pytest.raises(CrossRepoSmokeError, match="did not echo trip_id"):
        _assert_submit_echoes_planner_fixture(
            submit_contract=contract,
            proposal_request={
                "trip_id": "expected-trip",
                "proposal_id": "p",
                "proposal_version": "v",
                "transport_pattern": "deferred",
            },
            response_payload={"operation": "submit_proposal"},
        )


# -- _assert_status_contract --------------------------------------------------


def test_assert_status_contract_raises_on_wrong_operation() -> None:
    contract = _make_op_response(
        operation="submit_proposal",
        result_payload={"execution_id": "e1"},
        execution_status=_make_exec_status(),
    )
    with pytest.raises(CrossRepoSmokeError, match="wrong operation"):
        _assert_status_contract(status_contract=contract, execution_id="e1")


def test_assert_status_contract_raises_on_wrong_submission_status() -> None:
    contract = _make_op_response(
        operation="poll_execution_status",
        submission_status="succeeded",
        result_payload={"execution_id": "e1"},
        execution_status=_make_exec_status(),
    )
    with pytest.raises(CrossRepoSmokeError, match="preserve pending submission state"):
        _assert_status_contract(status_contract=contract, execution_id="e1")


def test_assert_status_contract_raises_on_execution_id_mismatch() -> None:
    contract = _make_op_response(
        operation="poll_execution_status",
        result_payload={"execution_id": "wrong-id"},
        execution_status=_make_exec_status(),
    )
    with pytest.raises(CrossRepoSmokeError, match="wrong execution_id"):
        _assert_status_contract(status_contract=contract, execution_id="expected-id")


def test_assert_status_contract_raises_when_execution_status_none() -> None:
    contract = _make_op_response(
        operation="poll_execution_status",
        result_payload={"execution_id": "e1"},
        execution_status=None,
    )
    with pytest.raises(CrossRepoSmokeError, match="did not include execution_status"):
        _assert_status_contract(status_contract=contract, execution_id="e1")


def test_assert_status_contract_raises_on_non_deferred_state() -> None:
    contract = _make_op_response(
        operation="poll_execution_status",
        result_payload={"execution_id": "e1"},
        execution_status=_make_exec_status(state="running"),
    )
    with pytest.raises(CrossRepoSmokeError, match="preserve deferred execution state"):
        _assert_status_contract(status_contract=contract, execution_id="e1")


def test_assert_status_contract_raises_when_terminal_true() -> None:
    contract = _make_op_response(
        operation="poll_execution_status",
        result_payload={"execution_id": "e1"},
        execution_status=_make_exec_status(terminal=True),
    )
    with pytest.raises(CrossRepoSmokeError, match="must remain non-terminal"):
        _assert_status_contract(status_contract=contract, execution_id="e1")


def test_assert_status_contract_raises_when_poll_after_seconds_none() -> None:
    contract = _make_op_response(
        operation="poll_execution_status",
        result_payload={"execution_id": "e1"},
        execution_status=_make_exec_status(poll_after_seconds=None),
    )
    with pytest.raises(CrossRepoSmokeError, match="positive poll_after_seconds"):
        _assert_status_contract(status_contract=contract, execution_id="e1")


# -- live runtime config ------------------------------------------------------


def test_cross_repo_smoke_requires_live_base_url(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    trip_planner_root = tmp_path / "trip-planner"
    _write_trip_planner_contracts(trip_planner_root)
    monkeypatch.delenv("TPP_BASE_URL", raising=False)
    monkeypatch.setenv("TPP_PLANNER_TOKEN", "token")

    with pytest.raises(CrossRepoSmokeError, match="TPP_BASE_URL is required"):
        run_cross_repo_smoke(
            trip_planner_root=trip_planner_root,
            state_path=tmp_path / "state.sqlite3",
            transport=_LivePlannerTransport(),
        )


def test_cross_repo_smoke_fails_when_live_service_is_unreachable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    trip_planner_root = tmp_path / "trip-planner"
    _write_trip_planner_contracts(trip_planner_root)
    monkeypatch.setenv("TPP_BASE_URL", "http://127.0.0.1:9")
    monkeypatch.setenv("TPP_PLANNER_TOKEN", "dummy")
    monkeypatch.setenv("TPP_PORTAL_STATE_PATH", str(tmp_path / "state.sqlite3"))

    exit_code = main(
        [
            "--trip-planner-root",
            str(trip_planner_root),
            "--state-path",
            str(tmp_path / "state.sqlite3"),
        ]
    )

    assert exit_code == 1


# -- main with --state-path ---------------------------------------------------


def test_cross_repo_smoke_cli_accepts_explicit_state_path(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys,
) -> None:
    trip_planner_root = tmp_path / "trip-planner"
    _write_trip_planner_contracts(trip_planner_root)
    state_path = tmp_path / "explicit-state.sqlite3"
    _configure_live_smoke_env(monkeypatch, state_path)
    monkeypatch.setattr(cross_repo_smoke, "urllib_transport", _LivePlannerTransport())

    exit_code = main(
        ["--trip-planner-root", str(trip_planner_root), "--state-path", str(state_path)]
    )

    captured = capsys.readouterr()
    assert exit_code == 0
    assert "trip-planner contracts: ok" in captured.out
    assert "TripState store round trip: ok" in captured.out
    assert state_path.exists()


def test_cross_repo_smoke_requires_manager_token_before_transport_posts(
    tmp_path, monkeypatch
) -> None:
    root = tmp_path / "trip-planner"
    _write_trip_planner_contracts(root)
    state_path = tmp_path / "missing-manager.sqlite3"
    _set_bootstrap_runtime_env(monkeypatch)
    monkeypatch.setenv("TPP_BASE_URL", "http://live-tpp.test")
    monkeypatch.setenv(
        "TPP_PLANNER_TOKEN",
        mint_bootstrap_token(
            subject="smoke-traveler",
            permissions=(Permission.VIEW, Permission.CREATE),
            provider="google",
            secret="bootstrap-secret-123",
            expires_in_seconds=600,
        ),
    )
    monkeypatch.delenv("TPP_MANAGER_TOKEN", raising=False)
    monkeypatch.setenv("TPP_PORTAL_STATE_PATH", str(state_path))
    inner = _LivePlannerTransport()
    recording = _RecordingTransport(inner)

    with pytest.raises(
        CrossRepoSmokeError,
        match="TPP_MANAGER_TOKEN with APPROVE permission is required",
    ):
        run_cross_repo_smoke(trip_planner_root=root, state_path=state_path, transport=recording)

    assert recording.post_count == 0


def test_cross_repo_smoke_reads_real_manager_decision(tmp_path, monkeypatch):
    class FrozenDate(date):
        @classmethod
        def today(cls) -> FrozenDate:
            return cls(2027, 1, 15)

    monkeypatch.setattr(validation, "date", FrozenDate)
    monkeypatch.setattr(cross_repo_smoke, "date", FrozenDate, raising=False)
    root = tmp_path / "trip-planner"
    _write_trip_planner_contracts(root)
    state_path = tmp_path / "decisions.sqlite3"
    _configure_live_smoke_env(monkeypatch, state_path)
    result = run_cross_repo_smoke(
        trip_planner_root=root, state_path=state_path, transport=_LivePlannerTransport()
    )
    assert result.portal_receipt.state == "decision_recorded"
    assert result.portal_receipt.decision == "approved"
    assert result.portal_receipt.decision_at is not None
    assert result.portal_receipt.review_id and result.portal_receipt.execution_id


@pytest.mark.parametrize(
    "today",
    [
        date(
            2026, 11, 26
        ),  # Date when the old static 2026-12-02 fixture dropped below 7-day notice.
        date(2029, 2, 28),  # Far-future month/year boundary.
    ],
)
def test_portal_handoff_answers_computes_relative_dates_in_isolation(
    today: date,
) -> None:
    raw_fixture = cross_repo_smoke._load_packaged_fixture("portal_handoff.json")
    for date_field in (
        "booking_date",
        "depart_date",
        "return_date",
        "event_dates",
        "flight_pref_outbound.depart_time",
        "flight_pref_outbound.arrive_time",
        "flight_pref_return.depart_time",
        "flight_pref_return.arrive_time",
    ):
        assert date_field not in raw_fixture

    answers = cross_repo_smoke._portal_handoff_answers(today)

    expected_depart = today + timedelta(days=45)
    expected_return = expected_depart + timedelta(days=4)
    expected_event_start = expected_depart + timedelta(days=1)
    expected_event_end = expected_depart + timedelta(days=3)

    assert answers["booking_date"] == (today - timedelta(days=21)).isoformat()
    assert answers["depart_date"] == expected_depart.isoformat()
    assert answers["return_date"] == expected_return.isoformat()
    assert (date.fromisoformat(str(answers["depart_date"])) - today).days >= 7
    assert (
        answers["event_dates"] == f"{expected_event_start:%m/%d/%Y} - {expected_event_end:%m/%d/%Y}"
    )
    assert answers["flight_pref_outbound.depart_time"] == f"{expected_depart.isoformat()}T07:15"
    assert answers["flight_pref_outbound.arrive_time"] == f"{expected_depart.isoformat()}T09:40"
    assert answers["flight_pref_return.depart_time"] == f"{expected_return.isoformat()}T18:10"
    assert answers["flight_pref_return.arrive_time"] == f"{expected_return.isoformat()}T20:30"


def test_portal_smoke_submits_after_static_travel_dates_lose_required_notice(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class FixedDate(date):
        @classmethod
        def today(cls) -> FixedDate:
            # The old December 2 departure was six days away. Policy requires seven.
            return cls(2026, 11, 26)

    monkeypatch.setattr(cross_repo_smoke, "date", FixedDate, raising=False)
    monkeypatch.setattr(validation, "date", FixedDate)
    _configure_live_smoke_env(monkeypatch, tmp_path / "portal-dates.sqlite3")

    receipt = cross_repo_smoke._record_portal_decision(
        transport=_LivePlannerTransport(), timeout=10.0
    )

    assert receipt.state == "decision_recorded"
    assert receipt.decision == "approved"


@pytest.mark.parametrize(
    "today",
    [
        date(2026, 11, 26),
        date(2028, 1, 15),  # After the packaged proposal_submission.json 2027-06-15 date expires.
    ],
)
def test_proposal_submission_trip_plan_computes_relative_dates_in_isolation(
    today: date,
) -> None:
    trip_plan = cross_repo_smoke._proposal_submission_trip_plan(today)

    expected_depart = today + timedelta(days=45)
    expected_return = expected_depart + timedelta(days=3)

    assert trip_plan["departure_date"] == expected_depart.isoformat()
    assert trip_plan["return_date"] == expected_return.isoformat()
    assert (date.fromisoformat(str(trip_plan["departure_date"])) - today).days >= 7
    expenses = trip_plan["expenses"]
    assert isinstance(expenses, list) and expenses
    assert isinstance(expenses[0], dict)
    assert expenses[0]["expense_date"] == expected_depart.isoformat()


def test_cross_repo_smoke_survives_after_static_proposal_and_portal_dates_expire(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class FutureDate(date):
        @classmethod
        def today(cls) -> FutureDate:
            # Past both the old 2026-12-02 portal fixture and the 2027-06-15 proposal fixture.
            return cls(2028, 1, 15)

    monkeypatch.setattr(cross_repo_smoke, "date", FutureDate, raising=False)
    monkeypatch.setattr(validation, "date", FutureDate)
    root = tmp_path / "trip-planner"
    _write_trip_planner_contracts(root)
    state_path = tmp_path / "future-dates.sqlite3"
    _configure_live_smoke_env(monkeypatch, state_path)

    result = run_cross_repo_smoke(
        trip_planner_root=root,
        state_path=state_path,
        transport=_LivePlannerTransport(),
    )

    assert result.trip_state_persisted is True
    assert result.portal_receipt.state == "decision_recorded"
    assert result.portal_receipt.decision == "approved"


def test_cross_repo_smoke_rejects_missing_manager_decision(tmp_path, monkeypatch):
    root = tmp_path / "trip-planner"
    _write_trip_planner_contracts(root)
    state_path = tmp_path / "missing-decision.sqlite3"
    _configure_live_smoke_env(monkeypatch, state_path)
    monkeypatch.setattr(
        PlannerProposalStore, "apply_manager_review_action", lambda *_a, **_kw: None
    )
    with pytest.raises(CrossRepoSmokeError, match="decision_recorded/approved"):
        run_cross_repo_smoke(
            trip_planner_root=root,
            state_path=state_path,
            transport=_LivePlannerTransport(),
        )


@pytest.mark.parametrize("damage", ["decision", "snapshot_sha256", "review_id", "unavailable"])
def test_restart_read_fails_closed_without_replaying_writes(tmp_path, monkeypatch, damage):
    root = tmp_path / "trip-planner"
    _write_trip_planner_contracts(root)
    state_path = tmp_path / "restart.sqlite3"
    _configure_live_smoke_env(monkeypatch, state_path)
    observed = run_cross_repo_smoke(
        trip_planner_root=root, state_path=state_path, transport=_LivePlannerTransport()
    ).portal_receipt
    calls = []

    def damaged_read(method, url, headers, body, timeout):
        calls.append(method)
        assert method == "GET" and body is None
        response = _LivePlannerTransport()(method, url, headers, body, timeout)
        if damage == "unavailable":
            return PlannerJsonResponse(503, {"detail": "unavailable"}, "")
        payload = dict(response.body)
        payload[damage] = "pending" if damage == "decision" else "wrong-linkage"
        return PlannerJsonResponse(200, payload, "")

    monkeypatch.setattr(cross_repo_smoke, "portal_transport", damaged_read)
    saved = tmp_path / "receipt.json"
    saved.write_text(observed.model_dump_json())
    assert main(["--verify-receipt", str(saved)]) == 1
    assert calls == ["GET"]


def test_restart_cli_reads_persisted_approval_without_trip_checkout(tmp_path, monkeypatch, capsys):
    root = tmp_path / "trip-planner"
    _write_trip_planner_contracts(root)
    state_path = tmp_path / "restart-ok.sqlite3"
    _configure_live_smoke_env(monkeypatch, state_path)
    saved = tmp_path / "receipt.json"
    monkeypatch.setattr(cross_repo_smoke, "urllib_transport", _LivePlannerTransport())
    assert main(["--trip-planner-root", str(root), "--receipt-output", str(saved)]) == 0
    assert saved.exists() and "Bearer" not in saved.read_text()
    monkeypatch.setenv("TRIP_PLANNER_REPO", str(tmp_path / "nonexistent"))
    monkeypatch.delenv("TPP_MANAGER_TOKEN", raising=False)
    assert main(["--verify-receipt", str(saved)]) == 0
    assert "after service restart: decision_recorded/approved" in capsys.readouterr().out


# -- consumer two-app check ---------------------------------------------------


def test_consumer_entry_point_missing_fails_fixture_only_checkout(tmp_path, monkeypatch, capsys):
    root = tmp_path / "trip-planner"
    _write_trip_planner_contracts(root, consumer=False)
    state_path = tmp_path / "fixture-only.sqlite3"
    _configure_live_smoke_env(monkeypatch, state_path)

    with pytest.raises(CrossRepoSmokeError, match="missing the consumer entry point"):
        run_cross_repo_smoke(
            trip_planner_root=root,
            state_path=state_path,
            transport=_LivePlannerTransport(),
        )

    monkeypatch.setattr(cross_repo_smoke, "urllib_transport", _LivePlannerTransport())
    assert main(["--trip-planner-root", str(root), "--state-path", str(state_path)]) == 1
    assert "trip_planner/integrations/tpp/portal_receipt_client.py" in capsys.readouterr().err


_CONSUMER_CLIENT_PATH = Path("trip_planner/integrations/tpp/portal_receipt_client.py")


def _assert_loader_rejects(root: Path, match: str) -> None:
    import sys

    path_before = list(sys.path)
    with pytest.raises(CrossRepoSmokeError, match=match):
        cross_repo_smoke._load_trip_planner_consumer(root)
    assert sys.path == path_before


def test_consumer_loader_rejects_import_exception(tmp_path):
    root = tmp_path / "trip-planner"
    _write_trip_planner_contracts(root)
    (root / _CONSUMER_CLIENT_PATH).write_text("raise RuntimeError('boom')\n", encoding="utf-8")
    _assert_loader_rejects(root, "could not be imported: .*RuntimeError: boom")


def test_consumer_loader_rejects_missing_required_export(tmp_path):
    root = tmp_path / "trip-planner"
    _write_trip_planner_contracts(root)
    client = root / _CONSUMER_CLIENT_PATH
    source = client.read_text(encoding="utf-8")
    broken = source.replace("class OwnerPortalReceiptClient:", "class RenamedReceiptClient:")
    assert broken != source
    client.write_text(broken, encoding="utf-8")
    _assert_loader_rejects(root, "lacks: OwnerPortalReceiptClient")


def test_consumer_loader_rejects_module_outside_checkout(tmp_path):
    elsewhere = tmp_path / "installed"
    _write_trip_planner_consumer(elsewhere)
    root = tmp_path / "trip-planner"
    _write_trip_planner_contracts(root)
    # The checkout's package redirects its submodules to another installed copy.
    (root / "trip_planner" / "__init__.py").write_text(
        f"__path__ = [{str(elsewhere / 'trip_planner')!r}]\n", encoding="utf-8"
    )
    _assert_loader_rejects(root, "not from the checkout at")


def _break_consumer_identity(root: Path) -> None:
    client = root / _CONSUMER_CLIENT_PATH
    source = client.read_text(encoding="utf-8")
    broken = source.replace(
        "    def owner_binding(self):",
        "    def __post_init__(self):\n"
        "        raise TypeError('incompatible identity')\n\n"
        "    def owner_binding(self):",
    )
    assert broken != source
    client.write_text(broken, encoding="utf-8")


def test_consumer_identity_constructor_failure_is_controlled(tmp_path, monkeypatch, capsys):
    root = tmp_path / "trip-planner"
    _write_trip_planner_contracts(root)
    state_path = tmp_path / "identity.sqlite3"
    _configure_live_smoke_env(monkeypatch, state_path)
    monkeypatch.setattr(cross_repo_smoke, "urllib_transport", _LivePlannerTransport())
    saved = tmp_path / "consumer-state.json"
    args = ["--trip-planner-root", str(root), "--state-path", str(state_path)]
    assert main([*args, "--consumer-state-output", str(saved)]) == 0
    capsys.readouterr()

    _break_consumer_identity(root)
    assert main(args) == 1
    assert "consumer adapter failed: TypeError: incompatible identity" in capsys.readouterr().err
    assert main(["--trip-planner-root", str(root), "--verify-consumer-state", str(saved)]) == 1
    assert "consumer identity failed: TypeError: incompatible identity" in (capsys.readouterr().err)


def test_consumer_readback_reports_approved_identities(tmp_path, monkeypatch):
    root = tmp_path / "trip-planner"
    _write_trip_planner_contracts(root)
    state_path = tmp_path / "consumer.sqlite3"
    _configure_live_smoke_env(monkeypatch, state_path)

    result = run_cross_repo_smoke(
        trip_planner_root=root, state_path=state_path, transport=_LivePlannerTransport()
    )

    consumer = result.consumer
    assert consumer is not None
    assert (consumer.state, consumer.decision) == ("decision_recorded", "approved")
    assert consumer.handoff_id.startswith("cross-repo-consumer-")
    assert consumer.handoff_id != result.portal_receipt.handoff_id
    assert consumer.snapshot_version and consumer.draft_id and consumer.request_id
    assert consumer.execution_id and consumer.review_id
    assert consumer.consumer_sha.startswith("unknown")
    receipt = consumer.state_record["receipt"]
    assert isinstance(receipt, dict)
    assert receipt["review_id"] == consumer.review_id
    assert "Bearer" not in json.dumps(consumer.state_record)


def test_consumer_sha_reports_tracked_edits_but_not_untracked_files(tmp_path):
    import subprocess

    root = tmp_path / "trip-planner"
    _write_trip_planner_contracts(root)
    git = ["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@example.com"]
    subprocess.run([*git, "init", "-q"], check=True)
    subprocess.run([*git, "add", "-A"], check=True)
    subprocess.run([*git, "commit", "-q", "-m", "pin"], check=True)
    head = subprocess.run(
        [*git, "rev-parse", "HEAD"], check=True, capture_output=True, text=True
    ).stdout.strip()

    (root / "trip_planner.egg-info").mkdir()
    assert cross_repo_smoke._load_trip_planner_consumer(root).sha == head

    decoder = root / "trip_planner" / "integrations" / "tpp" / "portal_receipt.py"
    decoder.write_text(decoder.read_text(encoding="utf-8") + "\n# local edit\n", encoding="utf-8")
    assert cross_repo_smoke._load_trip_planner_consumer(root).sha == (
        f"{head} (modified working tree)"
    )


def test_consumer_receipt_decoder_break_fails_and_restore_passes(tmp_path, monkeypatch):
    root = tmp_path / "trip-planner"
    _write_trip_planner_contracts(root)
    state_path = tmp_path / "decoder.sqlite3"
    _configure_live_smoke_env(monkeypatch, state_path)
    decoder = root / "trip_planner" / "integrations" / "tpp" / "portal_receipt.py"
    original = decoder.read_text(encoding="utf-8")
    decoder.write_text(
        original.replace(
            "    return TPPPortalReceipt.model_validate(payload)",
            "    if isinstance(payload, dict):\n"
            "        payload = {**payload, 'decision': None}\n"
            "    return TPPPortalReceipt.model_validate(payload)",
        ),
        encoding="utf-8",
    )

    with pytest.raises(CrossRepoSmokeError, match="consumer readback must report"):
        run_cross_repo_smoke(
            trip_planner_root=root,
            state_path=state_path,
            transport=_LivePlannerTransport(),
        )

    decoder.write_text(original, encoding="utf-8")
    result = run_cross_repo_smoke(
        trip_planner_root=root, state_path=state_path, transport=_LivePlannerTransport()
    )
    assert result.consumer is not None and result.consumer.decision == "approved"


def test_consumer_state_retention_break_fails_restart_readback_and_restore_passes(
    tmp_path, monkeypatch, capsys
):
    root = tmp_path / "trip-planner"
    _write_trip_planner_contracts(root)
    state_path = tmp_path / "retention.sqlite3"
    _configure_live_smoke_env(monkeypatch, state_path)
    monkeypatch.setattr(cross_repo_smoke, "urllib_transport", _LivePlannerTransport())
    saved = tmp_path / "consumer-state.json"
    assert (
        main(
            [
                "--trip-planner-root",
                str(root),
                "--state-path",
                str(state_path),
                "--consumer-state-output",
                str(saved),
            ]
        )
        == 0
    )
    out = capsys.readouterr().out
    assert "producer-only diagnostics" in out
    assert "consumer SHA executed: unknown" in out
    assert "consumer readback before service restart: decision_recorded/approved" in out
    retained = saved.read_text(encoding="utf-8")
    assert "Bearer" not in retained

    broken = json.loads(retained)
    broken["binding"]["snapshot_sha256"] = "0" * 64
    saved.write_text(json.dumps(broken), encoding="utf-8")
    assert main(["--trip-planner-root", str(root), "--verify-consumer-state", str(saved)]) == 1
    assert "does not match the prepared snapshot" in capsys.readouterr().err

    monkeypatch.delenv("TPP_MANAGER_TOKEN", raising=False)
    saved.write_text(retained, encoding="utf-8")
    assert main(["--trip-planner-root", str(root), "--verify-consumer-state", str(saved)]) == 0
    assert "consumer readback after service restart: decision_recorded/approved" in (
        capsys.readouterr().out
    )
