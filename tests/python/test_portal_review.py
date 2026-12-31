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


@pytest.mark.parametrize(
    ("fare_overrides", "fields_to_remove", "expected_lowest"),
    [
        pytest.param(
            {
                "flight_pref_outbound.roundtrip_cost": "589.904",
                "selected_fare": "589.90",
                "lowest_cost_roundtrip": "389.90",
                "lowest_fare": "389.90",
            },
            (),
            "389.90",
            id="itinerary-selected-sub-cent",
        ),
        pytest.param(
            {
                "flight_pref_outbound.roundtrip_cost": "589.90",
                "selected_fare": "589.904",
                "lowest_cost_roundtrip": "389.90",
                "lowest_fare": "389.90",
            },
            (),
            "389.90",
            id="policy-selected-sub-cent",
        ),
        pytest.param(
            {"flight_pref_outbound.roundtrip_cost": "589.904"},
            ("selected_fare",),
            "430.00",
            id="itinerary-only-sub-cent",
        ),
        pytest.param(
            {
                "flight_pref_outbound.roundtrip_cost": "589.90",
                "selected_fare": "589.90",
                "lowest_cost_roundtrip": "389.904",
                "lowest_fare": "389.90",
            },
            (),
            "389.90",
            id="itinerary-lowest-sub-cent",
        ),
        pytest.param(
            {
                "flight_pref_outbound.roundtrip_cost": "589.90",
                "selected_fare": "589.90",
                "lowest_cost_roundtrip": "389.90",
                "lowest_fare": "389.904",
            },
            (),
            "389.90",
            id="policy-lowest-sub-cent",
        ),
    ],
)
def test_portal_review_sub_cent_fares_normalize_before_policy_and_workbook(
    fare_overrides: dict[str, str],
    fields_to_remove: tuple[str, ...],
    expected_lowest: str,
) -> None:
    """Sub-cent fare fields must normalize to cents for policy, canonical payload, and workbook."""
    from decimal import Decimal

    from travel_plan_permission.http_service import (
        _PORTAL_REQUIRED_FIELDS,
        _canonical_payload_from_answers,
    )
    from travel_plan_permission.policy_api import _context_from_plan, _plan_field_values

    answers = _portal_form_payload()
    for field in fields_to_remove:
        answers.pop(field, None)
    answers.update(fare_overrides)

    state = portal_review.portal_review_state(
        "sub-cent-fares",
        answers,
        required_fields=_PORTAL_REQUIRED_FIELDS,
        canonical_payload_builder=_canonical_payload_from_answers,
        generate_artifacts=False,
    )
    assert state.validation_errors == []
    assert state.trip_plan is not None
    assert state.canonical_plan is not None
    assert state.answers["flight_pref_outbound.roundtrip_cost"] == "589.90"
    assert state.answers["selected_fare"] == "589.90"
    assert state.answers["lowest_cost_roundtrip"] == expected_lowest
    assert state.answers["lowest_fare"] == expected_lowest

    policy_context = _context_from_plan(state.trip_plan)
    workbook_fields = _plan_field_values(state.trip_plan, canonical_plan=state.canonical_plan)
    expected_lowest_decimal = Decimal(expected_lowest)
    assert policy_context.selected_fare == Decimal("589.90")
    assert policy_context.lowest_fare == expected_lowest_decimal
    assert workbook_fields["flight_pref_outbound.roundtrip_cost"] == Decimal("589.90")
    assert workbook_fields["lowest_cost_roundtrip"] == expected_lowest_decimal
    assert policy_context.selected_fare == workbook_fields["flight_pref_outbound.roundtrip_cost"]


def test_portal_review_state_rejects_negative_sub_cent_lowest_fare() -> None:
    """Negative sub-cent fares must not normalize to zero and bypass ge=0 validation."""
    from travel_plan_permission.http_service import (
        _PORTAL_REQUIRED_FIELDS,
        _canonical_payload_from_answers,
    )

    answers = _portal_form_payload()
    answers["lowest_cost_roundtrip"] = "-0.004"
    answers["lowest_fare"] = "-0.004"

    state = portal_review.portal_review_state(
        "negative-sub-cent-fare",
        answers,
        required_fields=_PORTAL_REQUIRED_FIELDS,
        canonical_payload_builder=_canonical_payload_from_answers,
        generate_artifacts=False,
    )

    assert state.validation_errors
    assert state.canonical_plan is None
    assert state.answers["lowest_cost_roundtrip"] == "-0.004"


def test_normalize_portal_fare_answers_rounds_positive_sub_cent_to_cents() -> None:
    normalized = portal_review._normalize_portal_fare_answers({"lowest_cost_roundtrip": "0.004"})
    assert normalized["lowest_cost_roundtrip"] == "0.00"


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


@pytest.mark.parametrize("bad_amount", ["Infinity", "-Infinity", "NaN", "1e30", "invalid", True])
def test_portal_decimal_answer_rejects_non_finite_and_unquantizable(bad_amount: object) -> None:
    assert portal_review._portal_decimal_answer(bad_amount) is None


def test_portal_decimal_answer_accepts_ordinary_fare() -> None:
    from decimal import Decimal

    assert portal_review._portal_decimal_answer("430.5") == Decimal("430.50")
    assert portal_review._portal_decimal_answer(430) == Decimal("430.00")


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (None, False),
        ("", False),
        ("   ", False),
        ("invalid", True),
        ("Infinity", True),
        ("1e30", True),
        ("430.00", True),
        (False, True),
    ],
)
def test_is_provided_portal_fare(value: object, expected: bool) -> None:
    assert portal_review._is_provided_portal_fare(value) is expected


@pytest.mark.parametrize(
    ("invalid_field", "valid_field", "valid_value"),
    [
        ("lowest_cost_roundtrip", "lowest_fare", "430.00"),
        ("lowest_fare", "lowest_cost_roundtrip", "430.00"),
        ("flight_pref_outbound.roundtrip_cost", "selected_fare", "455.25"),
        ("selected_fare", "flight_pref_outbound.roundtrip_cost", "455.25"),
    ],
)
def test_align_portal_fare_answers_never_overwrites_invalid_provided_fare(
    invalid_field: str, valid_field: str, valid_value: str
) -> None:
    aligned = portal_review._align_portal_fare_answers(
        {invalid_field: "invalid", valid_field: valid_value}
    )
    assert aligned[invalid_field] == "invalid"
    assert aligned[valid_field] == valid_value


@pytest.mark.parametrize("bad_amount", ["invalid", "Infinity", "1e30"])
@pytest.mark.parametrize(
    "fare_field",
    [
        "flight_pref_outbound.roundtrip_cost",
        "selected_fare",
        "lowest_cost_roundtrip",
        "lowest_fare",
    ],
)
def test_portal_fare_field_conflicts_flags_invalid_provided_fares(
    fare_field: str, bad_amount: str
) -> None:
    errors = portal_review._portal_fare_field_conflicts({fare_field: bad_amount})
    assert errors == [f"Invalid fare value for {fare_field}."]


def test_portal_fare_field_conflicts_ignores_blank_fares() -> None:
    assert (
        portal_review._portal_fare_field_conflicts({"selected_fare": "  ", "lowest_fare": ""}) == []
    )


@pytest.mark.parametrize("bad_amount", ["Infinity", "1e30", "invalid"])
def test_portal_validation_state_rejects_invalid_fare_without_raising(bad_amount: str) -> None:
    from travel_plan_permission.http_service import (
        _PORTAL_REQUIRED_FIELDS,
        _canonical_payload_from_answers,
    )

    state = portal_review.portal_validation_state(
        {**_portal_form_payload(), "lowest_cost_roundtrip": bad_amount},
        required_fields=_PORTAL_REQUIRED_FIELDS,
        canonical_payload_builder=_canonical_payload_from_answers,
    )
    assert state.canonical_plan is None
    assert "Invalid fare value for lowest_cost_roundtrip." in state.validation_errors


@pytest.mark.parametrize(
    ("itinerary_value", "policy_value"),
    [("invalid", "430.00"), ("430.00", "invalid")],
)
def test_portal_validation_state_flags_mixed_invalid_and_valid_fare_pair(
    itinerary_value: str, policy_value: str
) -> None:
    from travel_plan_permission.http_service import (
        _PORTAL_REQUIRED_FIELDS,
        _canonical_payload_from_answers,
    )

    state = portal_review.portal_validation_state(
        {
            **_portal_form_payload(),
            "lowest_cost_roundtrip": itinerary_value,
            "lowest_fare": policy_value,
        },
        required_fields=_PORTAL_REQUIRED_FIELDS,
        canonical_payload_builder=_canonical_payload_from_answers,
    )
    assert state.canonical_plan is None
    assert any(message.startswith("Invalid fare value for") for message in state.validation_errors)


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
