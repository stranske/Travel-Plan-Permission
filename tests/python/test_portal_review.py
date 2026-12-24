from __future__ import annotations

from copy import deepcopy

import pytest
from fastapi.testclient import TestClient

from travel_plan_permission import portal_review
from travel_plan_permission.http_service import (
    PlannerProposalStore,
    PortalArtifact,
    create_app,
)
from travel_plan_permission.policy_api import PolicyCheckResult, PolicyIssue
from travel_plan_permission.review_workflow import (
    ReviewAction,
    ReviewStatus,
    apply_review_action,
)

from .test_http_service import (
    AUTH_HEADER,
    _create_portal_draft,
    _get_portal_review,
    _portal_form_payload,
    _seed_manager_review,
    _set_runtime_env,
)


def _blocking_policy_result() -> PolicyCheckResult:
    return PolicyCheckResult(
        status="fail",
        issues=[
            PolicyIssue(
                code="blocking_rule",
                message="Blocking issue.",
                severity="error",
            )
        ],
        policy_version="v1",
    )


def _advisory_policy_result() -> PolicyCheckResult:
    return PolicyCheckResult(
        status="pass",
        issues=[
            PolicyIssue(
                code="advisory_rule",
                message="Advisory issue.",
                severity="warning",
            )
        ],
        policy_version="v1",
    )


def test_align_portal_fare_answers_mirrors_single_chosen_fare() -> None:
    aligned = portal_review._align_portal_fare_answers(
        {"flight_pref_outbound.roundtrip_cost": "512.40"}
    )
    assert aligned["flight_pref_outbound.roundtrip_cost"] == "512.40"
    assert aligned["selected_fare"] == "512.40"


def test_portal_review_state_mirrors_single_fare_inputs_in_answers() -> None:
    """Review state must reuse aligned fares so policy checks and UI answers agree."""
    from decimal import Decimal

    from travel_plan_permission.http_service import (
        _PORTAL_REQUIRED_FIELDS,
        _canonical_payload_from_answers,
    )

    answers = _portal_form_payload()
    answers.pop("selected_fare", None)
    answers.pop("lowest_fare", None)
    state = portal_review.portal_review_state(
        "mirror-fares",
        answers,
        required_fields=_PORTAL_REQUIRED_FIELDS,
        canonical_payload_builder=_canonical_payload_from_answers,
        generate_artifacts=False,
    )

    assert state.trip_plan is not None
    assert state.answers["selected_fare"] == answers["flight_pref_outbound.roundtrip_cost"]
    assert state.answers["lowest_fare"] == answers["lowest_cost_roundtrip"]
    assert state.trip_plan.selected_fare == Decimal(state.answers["selected_fare"])
    assert state.trip_plan.lowest_fare == Decimal(state.answers["lowest_fare"])


def test_portal_review_field_values_match_policy_check_context() -> None:
    """Workbook field extraction and policy checks must share aligned portal fares."""
    from travel_plan_permission.http_service import (
        _PORTAL_REQUIRED_FIELDS,
        _canonical_payload_from_answers,
    )
    from travel_plan_permission.policy_api import _context_from_plan, _plan_field_values

    answers = _portal_form_payload()
    answers.pop("selected_fare", None)
    answers.pop("lowest_fare", None)
    state = portal_review.portal_review_state(
        "policy-fare-sync",
        answers,
        required_fields=_PORTAL_REQUIRED_FIELDS,
        canonical_payload_builder=_canonical_payload_from_answers,
        generate_artifacts=False,
    )
    assert state.trip_plan is not None
    assert state.canonical_plan is not None

    policy_context = _context_from_plan(state.trip_plan)
    workbook_fields = _plan_field_values(state.trip_plan, canonical_plan=state.canonical_plan)

    assert policy_context.selected_fare == workbook_fields["flight_pref_outbound.roundtrip_cost"]
    assert policy_context.lowest_fare == workbook_fields["lowest_cost_roundtrip"]


def test_align_portal_fare_answers_mirrors_single_lowest_fare() -> None:
    aligned = portal_review._align_portal_fare_answers({"lowest_cost_roundtrip": "389.90"})
    assert aligned["lowest_cost_roundtrip"] == "389.90"
    assert aligned["lowest_fare"] == "389.90"


def test_reconcile_portal_fare_posted_fields_drops_stale_policy_fare() -> None:
    reconciled = portal_review._reconcile_portal_fare_posted_fields(
        {
            "flight_pref_outbound.roundtrip_cost": "900.00",
            "selected_fare": "512.40",
        },
        {"flight_pref_outbound.roundtrip_cost"},
    )
    assert reconciled["flight_pref_outbound.roundtrip_cost"] == "900.00"
    assert "selected_fare" not in reconciled


def test_portal_fare_field_conflicts_reports_both_pairs() -> None:
    errors = portal_review._portal_fare_field_conflicts(
        {
            "flight_pref_outbound.roundtrip_cost": "900.00",
            "selected_fare": "512.40",
            "lowest_cost_roundtrip": "389.90",
            "lowest_fare": "800.00",
        }
    )
    assert len(errors) == 2
    assert all("Conflicting fare fields" in message for message in errors)


def test_portal_validation_state_rejects_conflicting_fare_pairs() -> None:
    """Conflicting itinerary vs policy fares must block canonical payload construction."""
    from travel_plan_permission.http_service import (
        _PORTAL_REQUIRED_FIELDS,
        _canonical_payload_from_answers,
    )

    answers = {
        **_portal_form_payload(),
        "flight_pref_outbound.roundtrip_cost": "900.00",
        "selected_fare": "512.40",
        "lowest_cost_roundtrip": "389.90",
        "lowest_fare": "800.00",
    }
    state = portal_review.portal_validation_state(
        answers,
        required_fields=_PORTAL_REQUIRED_FIELDS,
        canonical_payload_builder=_canonical_payload_from_answers,
    )

    assert state.canonical_plan is None
    assert state.canonical_payload is None
    assert any("Conflicting fare fields" in message for message in state.validation_errors)


def test_workbook_is_not_generated_for_a_blocking_verdict(monkeypatch: pytest.MonkeyPatch) -> None:
    _set_runtime_env(monkeypatch)
    monkeypatch.setattr(
        portal_review,
        "check_trip_plan",
        lambda _plan: _blocking_policy_result(),
    )
    client = TestClient(create_app(PlannerProposalStore()))
    draft_id, _location = _create_portal_draft(client)
    response = _get_portal_review(client, draft_id)

    assert response.status_code == 200
    assert "Generated artifacts" not in response.text
    assert "blocking_rule" in response.text


def test_workbook_download_refuses_a_blocking_verdict(monkeypatch: pytest.MonkeyPatch) -> None:
    _set_runtime_env(monkeypatch)
    store = PlannerProposalStore()
    client = TestClient(create_app(store))
    draft_id, _location = _create_portal_draft(client)
    store.cache_portal_artifacts(
        draft_id,
        {
            "itinerary": PortalArtifact(
                filename="itinerary.xlsx",
                content=b"legacy",
                media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            )
        },
    )
    monkeypatch.setattr(
        portal_review,
        "check_trip_plan",
        lambda _plan: _blocking_policy_result(),
    )

    response = client.get(
        f"/portal/review/{draft_id}/artifacts/itinerary",
        headers=AUTH_HEADER,
    )

    assert response.status_code == 403
    detail = response.json()["detail"]
    assert detail["blocking_codes"] == ["blocking_rule"]


def test_advisory_findings_do_not_block_the_workbook(monkeypatch: pytest.MonkeyPatch) -> None:
    _set_runtime_env(monkeypatch)
    monkeypatch.setattr(
        portal_review,
        "check_trip_plan",
        lambda _plan: _advisory_policy_result(),
    )
    client = TestClient(create_app(PlannerProposalStore()))
    draft_id, _location = _create_portal_draft(client)
    response = _get_portal_review(client, draft_id)

    assert response.status_code == 200
    assert "Generated artifacts" in response.text

    itinerary = client.get(
        f"/portal/review/{draft_id}/artifacts/itinerary",
        headers=AUTH_HEADER,
    )
    assert itinerary.status_code == 200


@pytest.mark.parametrize("final_action", [ReviewAction.APPROVE, ReviewAction.REJECT])
@pytest.mark.parametrize("action", list(ReviewAction))
def test_finalized_review_rejects_all_actions(
    final_action: ReviewAction, action: ReviewAction
) -> None:
    review = _seed_manager_review(
        PlannerProposalStore(), status=ReviewStatus.PENDING_MANAGER_REVIEW
    )
    finalized = apply_review_action(
        review, action=final_action, actor_id="first-manager", rationale="Final decision."
    )
    before = deepcopy(finalized)

    with pytest.raises(ValueError, match="finalized reviews cannot be changed"):
        apply_review_action(
            finalized, action=action, actor_id="second-manager", rationale="Repeated decision."
        )

    assert finalized == before
    assert len(finalized.history) == 1
    assert finalized.trip_plan.approval_history[-1].approver_id == "first-manager"


@pytest.mark.parametrize("action", list(ReviewAction))
def test_changes_requested_review_can_still_receive_actions(action: ReviewAction) -> None:
    review = _seed_manager_review(
        PlannerProposalStore(), status=ReviewStatus.PENDING_MANAGER_REVIEW
    )
    changed = apply_review_action(
        review, action=ReviewAction.REQUEST_CHANGES, actor_id="manager", rationale="Revise costs."
    )
    updated = apply_review_action(
        changed, action=action, actor_id="manager", rationale="Reviewed revised costs."
    )

    assert updated.history[-1].event_type == action.value
    assert len(updated.history) == 2
    assert len(updated.trip_plan.approval_history) == len(changed.trip_plan.approval_history) + 1
