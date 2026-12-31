"""Unit tests for expense draft linkage against manager reviews and exceptions."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from travel_plan_permission.expense_linkage import resolve_expense_linkage, validate_expense_linkage
from travel_plan_permission.http_contract_models import PortalDraftOwner
from travel_plan_permission.http_service import (
    _PORTAL_MAX_DRAFTS,
    ExceptionRequest,
    ExceptionType,
    PlannerProposalStore,
    ReviewAction,
    ReviewRequest,
    ReviewStatus,
)
from travel_plan_permission.models import ExceptionStatus, TripPlan
from travel_plan_permission.planner_auth import PlannerAuthContext, PlannerAuthMode
from travel_plan_permission.policy_api import (
    PlannerCorrelationId,
    PlannerProposalOperationResponse,
    check_trip_plan,
    get_policy_snapshot,
)
from travel_plan_permission.security import Permission

_FIXTURE_ROOT = Path(__file__).resolve().parents[1] / "fixtures" / "planner_integration"


def _load_fixture(name: str) -> dict[str, object]:
    return json.loads((_FIXTURE_ROOT / name).read_text(encoding="utf-8"))


def _seed_manager_review(
    store: PlannerProposalStore,
    *,
    review_id: str,
    draft_id: str,
    traveler_name: str = "Alex Rivera",
    trip_id: str = "TRIP-410",
    status: ReviewStatus = ReviewStatus.APPROVED,
) -> ReviewRequest:
    fixture = _load_fixture("proposal_submission.json")
    trip_plan = TripPlan.model_validate(fixture)
    trip_plan = trip_plan.model_copy(update={"trip_id": trip_id, "traveler_name": traveler_name})
    snapshot = get_policy_snapshot(trip_plan)
    result = check_trip_plan(trip_plan)
    timestamp = datetime.now(UTC)
    review = ReviewRequest(
        review_id=review_id,
        draft_id=draft_id,
        trip_plan=trip_plan,
        policy_snapshot=snapshot,
        policy_result=result,
        status=status,
        submitted_at=timestamp,
        updated_at=timestamp,
        history=(),
    )
    store.manager_reviews.reviews_by_id[review_id] = review
    store.manager_reviews.review_ids_by_draft_id[draft_id] = review_id
    store._persist_state()
    return review


def _record_submission_response(
    store: PlannerProposalStore,
    draft_id: str,
    *,
    request_id: str,
    trip_id: str | None = "TRIP-410",
) -> None:
    result_payload: dict[str, object] = {}
    if trip_id is not None:
        result_payload["trip_id"] = trip_id
    response = PlannerProposalOperationResponse(
        operation="submit_proposal",
        submission_status="pending",
        request_id=request_id,
        correlation_id=PlannerCorrelationId(value=f"corr-{request_id}"),
        transport_pattern="async",
        result_payload=result_payload,
        received_at=datetime.now(UTC),
    )
    store.record_portal_submission(draft_id, response)


def _seed_approved_exception(store: PlannerProposalStore, draft_id: str) -> None:
    store.create_exception_request(
        draft_id,
        ExceptionRequest(
            type=ExceptionType.ADVANCE_BOOKING,
            justification="Approved exception for linkage identity fallback regression coverage.",
            requestor="alex.rivera",
            amount="100",
        ),
    )
    store.exception_requests_by_draft_id[draft_id][0].status = ExceptionStatus.APPROVED


def test_resolve_expense_linkage_accepts_manager_review_id() -> None:
    store = PlannerProposalStore()
    review = _seed_manager_review(store, review_id="rev-link-1", draft_id="draft-link-1")

    resolution = resolve_expense_linkage(store, review.review_id)

    assert resolution is not None
    assert resolution.kind == "manager_review"
    assert resolution.is_approved is True
    assert resolution.traveler_name == "Alex Rivera"
    assert resolution.trip_id == "TRIP-410"


def test_resolve_expense_linkage_accepts_portal_draft_id() -> None:
    store = PlannerProposalStore()
    draft = store.save_portal_draft({"traveler_name": "Alex Rivera", "trip_id": "TRIP-410"})
    _seed_manager_review(store, review_id="rev-link-draft", draft_id=draft.draft_id)

    resolution = resolve_expense_linkage(store, draft.draft_id)

    assert resolution is not None
    assert resolution.kind == "manager_review"
    assert resolution.is_approved is True
    assert resolution.traveler_name == "Alex Rivera"
    assert resolution.trip_id == "TRIP-410"


def test_resolve_expense_linkage_accepts_submission_request_id() -> None:
    store = PlannerProposalStore()
    draft = store.save_portal_draft({"traveler_name": "Alex Rivera", "trip_id": "TRIP-410"})
    _seed_manager_review(store, review_id="rev-link-2", draft_id=draft.draft_id)
    request_id = "req-linkage-unit-test"
    response = PlannerProposalOperationResponse(
        operation="submit_proposal",
        submission_status="pending",
        request_id=request_id,
        correlation_id=PlannerCorrelationId(value="corr-expense-link"),
        transport_pattern="async",
        result_payload={"trip_id": "TRIP-410"},
        received_at=datetime.now(UTC),
    )
    store.record_portal_submission(draft.draft_id, response)

    resolution = resolve_expense_linkage(store, request_id)

    assert resolution is not None
    assert resolution.kind == "manager_review"
    assert resolution.is_approved is True


def test_resolve_expense_linkage_accepts_approved_exception_via_submission_request_id() -> None:
    store = PlannerProposalStore()
    draft = store.save_portal_draft({"traveler_name": "Alex Rivera", "trip_id": "TRIP-410"})
    store.create_exception_request(
        draft.draft_id,
        ExceptionRequest(
            type=ExceptionType.ADVANCE_BOOKING,
            justification="Approved exception unlocks reimbursement when keyed by submission request id.",
            requestor="alex.rivera",
            amount="100",
        ),
    )
    raw = store.exception_requests_by_draft_id[draft.draft_id][0]
    raw.status = ExceptionStatus.APPROVED
    request_id = "req-exception-linkage-unit"
    response = PlannerProposalOperationResponse(
        operation="submit_proposal",
        submission_status="pending",
        request_id=request_id,
        correlation_id=PlannerCorrelationId(value="corr-expense-exception"),
        transport_pattern="async",
        result_payload={"trip_id": "TRIP-410"},
        received_at=datetime.now(UTC),
    )
    store.record_portal_submission(draft.draft_id, response)

    resolution = resolve_expense_linkage(store, request_id)

    assert resolution is not None
    assert resolution.kind == "exception_request"
    assert resolution.is_approved is True
    assert resolution.traveler_name == "Alex Rivera"
    assert resolution.trip_id == "TRIP-410"


def test_resolve_expense_linkage_uses_approved_manager_over_pending_exception() -> None:
    store = PlannerProposalStore()
    draft = store.save_portal_draft({"traveler_name": "Alex Rivera", "trip_id": "TRIP-410"})
    review = _seed_manager_review(
        store,
        review_id="rev-approved-coexist",
        draft_id=draft.draft_id,
        status=ReviewStatus.APPROVED,
    )
    store.create_exception_request(
        draft.draft_id,
        ExceptionRequest(
            type=ExceptionType.ADVANCE_BOOKING,
            justification="Pending exception must not block approved manager review.",
            requestor="alex.rivera",
            amount="100",
        ),
    )
    request_id = "req-pending-exception-coexist"
    response = PlannerProposalOperationResponse(
        operation="submit_proposal",
        submission_status="pending",
        request_id=request_id,
        correlation_id=PlannerCorrelationId(value="corr-pending-exception"),
        transport_pattern="async",
        result_payload={"trip_id": "TRIP-410"},
        received_at=datetime.now(UTC),
    )
    store.record_portal_submission(draft.draft_id, response)

    expected = resolve_expense_linkage(store, review.review_id)
    assert expected is not None
    assert expected.kind == "manager_review"
    assert expected.is_approved is True

    by_draft = resolve_expense_linkage(store, draft.draft_id)
    assert by_draft == expected

    by_request = resolve_expense_linkage(store, request_id)
    assert by_request == expected


def test_validate_expense_linkage_enforces_trip_mismatch_when_exception_wins_via_submission_id() -> (
    None
):
    """Regression for #1900: trip checks must not skip when portal answers omit trip_id."""
    store = PlannerProposalStore()
    draft = store.save_portal_draft({"traveler_name": "Alex Rivera"})
    review = _seed_manager_review(
        store,
        review_id="rev-both-approved-trip-guard",
        draft_id=draft.draft_id,
        trip_id="TRIP-410",
    )
    store.create_exception_request(
        draft.draft_id,
        ExceptionRequest(
            type=ExceptionType.ADVANCE_BOOKING,
            justification="Approved exception coexists with approved manager review.",
            requestor="alex.rivera",
            amount="100",
        ),
    )
    store.exception_requests_by_draft_id[draft.draft_id][0].status = ExceptionStatus.APPROVED
    request_id = "req-both-approved-trip-guard"
    _record_submission_response(store, draft.draft_id, request_id=request_id, trip_id="TRIP-410")

    mismatched_answers = {
        "traveler_name": "Alex Rivera",
        "trip_id": "TRIP-UNRELATED",
    }
    by_review = validate_expense_linkage(
        store,
        {"approved_request_id": review.review_id, **mismatched_answers},
    )
    by_submission = validate_expense_linkage(
        store,
        {"approved_request_id": request_id, **mismatched_answers},
    )

    expected_error = (
        f"Approved request id '{review.review_id}' is for trip 'TRIP-410', but the expense draft "
        "lists trip 'TRIP-UNRELATED'."
    )
    assert by_review.blocks_export is True
    assert by_review.errors == (expected_error,)

    submission_error = (
        f"Approved request id '{request_id}' is for trip 'TRIP-410', but the expense draft lists "
        "trip 'TRIP-UNRELATED'."
    )
    assert by_submission.blocks_export is True
    assert by_submission.errors == (submission_error,)


def test_exception_linkage_trip_id_falls_back_to_submission_response_without_manager_review() -> (
    None
):
    """Trip id must come from submission payload when answers omit it and there is no manager review."""
    store = PlannerProposalStore()
    draft = store.save_portal_draft({"traveler_name": "Alex Rivera"})
    request_id = "req-exception-submission-trip-fallback"
    _seed_approved_exception(store, draft.draft_id)
    _record_submission_response(store, draft.draft_id, request_id=request_id, trip_id="TRIP-410")

    resolution = resolve_expense_linkage(store, request_id)
    assert resolution is not None
    assert resolution.kind == "exception_request"
    assert resolution.is_approved is True
    assert resolution.traveler_name == "Alex Rivera"
    assert resolution.trip_id == "TRIP-410"

    validation = validate_expense_linkage(
        store,
        {
            "approved_request_id": request_id,
            "traveler_name": "Alex Rivera",
            "trip_id": "TRIP-OTHER",
        },
    )
    assert validation.blocks_export is True
    assert validation.errors == (
        f"Approved request id '{request_id}' is for trip 'TRIP-410', but the expense draft lists "
        "trip 'TRIP-OTHER'.",
    )


def test_exception_linkage_identity_falls_back_to_manager_review_when_portal_omits_trip() -> None:
    """Traveler and trip must fall back to manager review when answers and submission omit them."""
    store = PlannerProposalStore()
    draft = store.save_portal_draft({})
    review = _seed_manager_review(
        store,
        review_id="rev-exception-manager-identity-fallback",
        draft_id=draft.draft_id,
    )
    request_id = "req-exception-manager-identity-fallback"
    _seed_approved_exception(store, draft.draft_id)
    _record_submission_response(store, draft.draft_id, request_id=request_id, trip_id=None)

    resolution = resolve_expense_linkage(store, request_id)
    assert resolution is not None
    assert resolution.kind == "exception_request"
    assert resolution.is_approved is True
    assert resolution.traveler_name == review.trip_plan.traveler_name
    assert resolution.trip_id == review.trip_plan.trip_id

    validation = validate_expense_linkage(
        store,
        {
            "approved_request_id": request_id,
            "traveler_name": "Alex Rivera",
            "trip_id": "TRIP-UNRELATED",
        },
    )
    assert validation.blocks_export is True
    assert validation.errors == (
        f"Approved request id '{request_id}' is for trip 'TRIP-410', but the expense draft lists "
        "trip 'TRIP-UNRELATED'.",
    )


@pytest.mark.parametrize(
    "manager_status",
    [ReviewStatus.REJECTED, ReviewStatus.CHANGES_REQUESTED],
)
def test_validate_expense_linkage_blocks_export_when_manager_denies_despite_approved_exception(
    manager_status: ReviewStatus,
) -> None:
    store = PlannerProposalStore()
    draft = store.save_portal_draft({"traveler_name": "Alex Rivera", "trip_id": "TRIP-410"})
    review = _seed_manager_review(
        store,
        review_id="rev-exception-bypass-guard",
        draft_id=draft.draft_id,
        status=manager_status,
    )
    _seed_approved_exception(store, draft.draft_id)
    request_id = "req-exception-bypass-guard"
    _record_submission_response(store, draft.draft_id, request_id=request_id)

    answers = {"traveler_name": "Alex Rivera", "trip_id": "TRIP-410"}
    by_review = validate_expense_linkage(
        store, {"approved_request_id": review.review_id, **answers}
    )
    by_draft = validate_expense_linkage(store, {"approved_request_id": draft.draft_id, **answers})
    by_submission = validate_expense_linkage(store, {"approved_request_id": request_id, **answers})

    status_label = manager_status.value
    expected_fragment = (
        f"Approved request id '{{linkage_id}}' was found in the manager_review store but "
        f"its status is '{status_label}', not approved."
    )
    assert by_review.blocks_export is True
    assert by_review.errors == (expected_fragment.format(linkage_id=review.review_id),)
    assert by_draft.blocks_export is True
    assert by_draft.errors == (expected_fragment.format(linkage_id=draft.draft_id),)
    assert by_submission.blocks_export is True
    assert by_submission.errors == (expected_fragment.format(linkage_id=request_id),)


def test_validate_expense_linkage_blocks_export_for_evicted_submission_when_manager_denies_despite_approved_exception() -> (
    None
):
    store = PlannerProposalStore()
    draft = store.save_portal_draft({"traveler_name": "Alex Rivera", "trip_id": "TRIP-410"})
    request_id = "req-evicted-manager-denial"
    _record_submission_response(store, draft.draft_id, request_id=request_id)
    _seed_manager_review(
        store,
        review_id="rev-evicted-manager-denial",
        draft_id=draft.draft_id,
        status=ReviewStatus.REJECTED,
    )
    _seed_approved_exception(store, draft.draft_id)

    for index in range(_PORTAL_MAX_DRAFTS):
        store.save_portal_draft({"traveler_name": f"Newer Traveler {index}"})

    assert store.lookup_portal_draft(draft.draft_id) is None
    assert store.lookup_evicted_submission_draft_id(request_id) == draft.draft_id

    validation = validate_expense_linkage(
        store,
        {
            "approved_request_id": request_id,
            "traveler_name": "Alex Rivera",
            "trip_id": "TRIP-410",
        },
    )

    assert validation.blocks_export is True
    assert validation.errors == (
        f"Approved request id '{request_id}' was found in the manager_review store but "
        "its status is 'rejected', not approved.",
    )


def test_validate_expense_linkage_blocks_export_for_evicted_draft_id_when_manager_denies_despite_approved_exception() -> (
    None
):
    """Rejected manager review must win when the portal draft was evicted but the draft id is supplied."""
    store = PlannerProposalStore()
    draft = store.save_portal_draft({"traveler_name": "Alex Rivera", "trip_id": "TRIP-410"})
    _seed_manager_review(
        store,
        review_id="rev-evicted-draft-id-denial",
        draft_id=draft.draft_id,
        status=ReviewStatus.REJECTED,
    )
    _seed_approved_exception(store, draft.draft_id)

    for index in range(_PORTAL_MAX_DRAFTS):
        store.save_portal_draft({"traveler_name": f"Newer Traveler {index}"})

    assert store.lookup_portal_draft(draft.draft_id) is None
    assert store.lookup_evicted_submission_draft_id(draft.draft_id) is None

    validation = validate_expense_linkage(
        store,
        {
            "approved_request_id": draft.draft_id,
            "traveler_name": "Alex Rivera",
            "trip_id": "TRIP-410",
        },
    )

    assert validation.blocks_export is True
    assert validation.errors == (
        f"Approved request id '{draft.draft_id}' was found in the manager_review store but "
        "its status is 'rejected', not approved.",
    )


def test_resolve_expense_linkage_prefers_approved_exception_over_pending_manager_review() -> None:
    store = PlannerProposalStore()
    draft = store.save_portal_draft({"traveler_name": "Alex Rivera", "trip_id": "TRIP-410"})
    _seed_manager_review(
        store,
        review_id="rev-pending-coexist",
        draft_id=draft.draft_id,
        status=ReviewStatus.PENDING_MANAGER_REVIEW,
    )
    store.create_exception_request(
        draft.draft_id,
        ExceptionRequest(
            type=ExceptionType.ADVANCE_BOOKING,
            justification="Approved exception should authorize export despite pending review.",
            requestor="alex.rivera",
            amount="100",
        ),
    )
    store.exception_requests_by_draft_id[draft.draft_id][0].status = ExceptionStatus.APPROVED

    resolution = resolve_expense_linkage(store, draft.draft_id)

    assert resolution is not None
    assert resolution.kind == "exception_request"
    assert resolution.is_approved is True


def test_resolve_expense_linkage_rejects_unknown_ids() -> None:
    store = PlannerProposalStore()

    assert resolve_expense_linkage(store, "REQ-999") is None
    assert resolve_expense_linkage(store, "REQ-410") is None


@pytest.mark.parametrize("unknown_id", ["REQ-410", "REQ-999"])
def test_validate_expense_linkage_marks_unknown_request_id_as_export_blocking(
    unknown_id: str,
) -> None:
    store = PlannerProposalStore()

    validation = validate_expense_linkage(store, {"approved_request_id": unknown_id})

    assert validation.blocks_export is True
    assert validation.errors == (
        f"Approved request id '{unknown_id}' was not found in the manager-review or "
        "exception-request stores.",
    )


def test_resolve_expense_linkage_finds_submission_request_id_after_newer_drafts() -> None:
    store = PlannerProposalStore()
    draft = store.save_portal_draft({"traveler_name": "Alex Rivera", "trip_id": "TRIP-410"})
    request_id = "req-evicted-approved"
    _record_submission_response(store, draft.draft_id, request_id=request_id)
    _seed_manager_review(store, review_id="rev-evicted-approved", draft_id=draft.draft_id)

    for index in range(_PORTAL_MAX_DRAFTS):
        store.save_portal_draft({"traveler_name": f"Newer Traveler {index}"})

    assert store.lookup_portal_draft(draft.draft_id) is None

    resolution = resolve_expense_linkage(store, request_id)

    assert resolution is not None
    assert resolution.kind == "manager_review"
    assert resolution.is_approved is True
    assert resolution.traveler_name == "Alex Rivera"
    assert resolution.trip_id == "TRIP-410"


def test_resolve_expense_linkage_keeps_all_64_approved_request_ids_when_65th_draft_saves() -> None:
    store = PlannerProposalStore()
    expected_trips_by_request_id: dict[str, str] = {}

    for index in range(_PORTAL_MAX_DRAFTS):
        trip_id = f"TRIP-FULL-{index}"
        request_id = f"req-full-{index}"
        draft = store.save_portal_draft({"traveler_name": f"Traveler {index}", "trip_id": trip_id})
        _record_submission_response(store, draft.draft_id, request_id=request_id, trip_id=trip_id)
        _seed_manager_review(
            store,
            review_id=f"rev-full-{index}",
            draft_id=draft.draft_id,
            traveler_name=f"Traveler {index}",
            trip_id=trip_id,
        )
        expected_trips_by_request_id[request_id] = trip_id

    extra_draft = store.save_portal_draft({"traveler_name": "Overflow Traveler"})

    assert store.lookup_portal_draft(extra_draft.draft_id) is not None
    assert len(store.portal_drafts_by_id) == _PORTAL_MAX_DRAFTS
    assert len(store.evicted_submission_draft_ids_by_request_id) == 1
    assert len(store.evicted_submission_draft_ids_by_request_id) <= len(
        store.manager_reviews.reviews_by_id
    )

    for request_id, expected_trip_id in expected_trips_by_request_id.items():
        resolution = resolve_expense_linkage(store, request_id)
        assert resolution is not None
        assert resolution.kind == "manager_review"
        assert resolution.is_approved is True
        assert resolution.trip_id == expected_trip_id


def test_resolve_expense_linkage_finds_evicted_submission_request_id_after_state_reload(
    tmp_path: Path,
) -> None:
    state_path = tmp_path / "portal-state.sqlite3"
    request_id = "req-evicted-persisted"
    store = PlannerProposalStore(state_path=state_path)
    try:
        draft = store.save_portal_draft({"traveler_name": "Alex Rivera", "trip_id": "TRIP-410"})
        _record_submission_response(store, draft.draft_id, request_id=request_id)
        _seed_manager_review(store, review_id="rev-evicted-persisted", draft_id=draft.draft_id)

        for index in range(_PORTAL_MAX_DRAFTS):
            store.save_portal_draft({"traveler_name": f"Newer Traveler {index}"})

        assert store.lookup_portal_draft(draft.draft_id) is None
    finally:
        store.close()

    reloaded = PlannerProposalStore(state_path=state_path)
    try:
        assert reloaded.lookup_portal_draft(draft.draft_id) is None

        resolution = resolve_expense_linkage(reloaded, request_id)

        assert resolution is not None
        assert resolution.kind == "manager_review"
        assert resolution.is_approved is True
        assert resolution.traveler_name == "Alex Rivera"
        assert resolution.trip_id == "TRIP-410"

        validation = validate_expense_linkage(
            reloaded,
            {
                "approved_request_id": request_id,
                "traveler_name": "Alex Rivera",
                "trip_id": "TRIP-410",
            },
        )
        assert validation.blocks_export is False
        assert validation.errors == ()
    finally:
        reloaded.close()


def test_resolve_expense_linkage_ignores_evicted_draft_without_manager_review() -> None:
    store = PlannerProposalStore()
    draft = store.save_portal_draft({"traveler_name": "Alex Rivera", "trip_id": "TRIP-410"})
    request_id = "req-evicted-unreviewed"
    _record_submission_response(store, draft.draft_id, request_id=request_id)

    for index in range(_PORTAL_MAX_DRAFTS):
        store.save_portal_draft({"traveler_name": f"Newer Traveler {index}"})

    assert store.lookup_portal_draft(draft.draft_id) is None
    assert resolve_expense_linkage(store, request_id) is None
    assert request_id not in store.evicted_submission_draft_ids_by_request_id
    assert store.evicted_submission_draft_ids_by_request_id == {}


def test_validate_expense_linkage_enforces_traveler_and_status_for_evicted_request_id() -> None:
    store = PlannerProposalStore()
    approved_draft = store.save_portal_draft(
        {"traveler_name": "Alex Rivera", "trip_id": "TRIP-410"}
    )
    approved_request_id = "req-evicted-approved-validate"
    _record_submission_response(store, approved_draft.draft_id, request_id=approved_request_id)
    _seed_manager_review(
        store,
        review_id="rev-evicted-approved-validate",
        draft_id=approved_draft.draft_id,
        status=ReviewStatus.APPROVED,
    )

    pending_draft = store.save_portal_draft({"traveler_name": "Sam Patel", "trip_id": "TRIP-411"})
    pending_request_id = "req-evicted-pending-validate"
    _record_submission_response(
        store, pending_draft.draft_id, request_id=pending_request_id, trip_id="TRIP-411"
    )
    _seed_manager_review(
        store,
        review_id="rev-evicted-pending-validate",
        draft_id=pending_draft.draft_id,
        traveler_name="Sam Patel",
        trip_id="TRIP-411",
        status=ReviewStatus.PENDING_MANAGER_REVIEW,
    )

    for index in range(_PORTAL_MAX_DRAFTS):
        store.save_portal_draft({"traveler_name": f"Newer Traveler {index}"})

    assert store.lookup_portal_draft(approved_draft.draft_id) is None
    assert store.lookup_portal_draft(pending_draft.draft_id) is None

    mismatch = validate_expense_linkage(
        store,
        {
            "approved_request_id": approved_request_id,
            "traveler_name": "Jordan Lee",
            "trip_id": "TRIP-410",
        },
    )
    assert mismatch.blocks_export is True
    assert mismatch.errors == (
        f"Approved request id '{approved_request_id}' is for traveler 'Alex Rivera', "
        "but the expense draft lists traveler 'Jordan Lee'.",
    )

    pending_validation = validate_expense_linkage(
        store,
        {
            "approved_request_id": pending_request_id,
            "traveler_name": "Sam Patel",
            "trip_id": "TRIP-411",
        },
    )
    assert pending_validation.blocks_export is True
    assert pending_validation.errors == (
        f"Approved request id '{pending_request_id}' was found in the manager_review store "
        "but its status is 'pending_manager_review', not approved.",
    )


def test_resolve_expense_linkage_tracks_post_eviction_manager_approval() -> None:
    store = PlannerProposalStore()
    draft = store.save_portal_draft({"traveler_name": "Alex Rivera", "trip_id": "TRIP-410"})
    request_id = "req-evicted-approved-later"
    _record_submission_response(store, draft.draft_id, request_id=request_id)
    review = _seed_manager_review(
        store,
        review_id="rev-evicted-approved-later",
        draft_id=draft.draft_id,
        status=ReviewStatus.PENDING_MANAGER_REVIEW,
    )

    for index in range(_PORTAL_MAX_DRAFTS):
        store.save_portal_draft({"traveler_name": f"Newer Traveler {index}"})

    assert store.lookup_portal_draft(draft.draft_id) is None

    before_approval = resolve_expense_linkage(store, request_id)
    assert before_approval is not None
    assert before_approval.kind == "manager_review"
    assert before_approval.status_value == "pending_manager_review"
    assert before_approval.is_approved is False

    store.apply_manager_review_action(
        review.review_id,
        action=ReviewAction.APPROVE,
        actor_id="manager-1",
        rationale="Approved after draft eviction.",
    )

    after_approval = resolve_expense_linkage(store, request_id)
    assert after_approval is not None
    assert after_approval.kind == "manager_review"
    assert after_approval.status_value == "approved"
    assert after_approval.is_approved is True
    assert after_approval.traveler_name == "Alex Rivera"
    assert after_approval.trip_id == "TRIP-410"

    validation = validate_expense_linkage(
        store,
        {
            "approved_request_id": request_id,
            "traveler_name": "Alex Rivera",
            "trip_id": "TRIP-410",
        },
    )
    assert validation.blocks_export is False
    assert validation.errors == ()


def _bootstrap_auth_context(
    subject: str,
    *,
    permissions: tuple[Permission, ...] = (Permission.VIEW, Permission.CREATE, Permission.EXPORT),
) -> PlannerAuthContext:
    return PlannerAuthContext(
        subject=subject,
        permissions=permissions,
        provider="google",
        expires_at=None,
        auth_mode=PlannerAuthMode.BOOTSTRAP_TOKEN,
    )


def test_resolve_expense_linkage_hides_foreign_owned_review_from_peer_subject() -> None:
    store = PlannerProposalStore()
    portal_draft = store.save_portal_draft(
        {"traveler_name": "Owned Traveler", "trip_id": "TRIP-OWNED"},
        owner=PortalDraftOwner(
            owner_mode="bootstrap-token",
            owner_provider="google",
            owner_subject="traveler-a",
            owner_namespace="google",
        ),
    )
    review_id = "REQ-OWNED-LINKAGE-GATE"
    _seed_manager_review(
        store,
        review_id=review_id,
        draft_id=portal_draft.draft_id,
        traveler_name="Owned Traveler",
        trip_id="TRIP-OWNED",
    )

    as_owner = resolve_expense_linkage(
        store,
        review_id,
        auth_context=_bootstrap_auth_context("traveler-a"),
    )
    assert as_owner is not None
    assert as_owner.traveler_name == "Owned Traveler"
    assert as_owner.trip_id == "TRIP-OWNED"

    assert (
        resolve_expense_linkage(
            store,
            review_id,
            auth_context=_bootstrap_auth_context("traveler-b"),
        )
        is None
    )


def test_validate_expense_linkage_masks_foreign_owned_linkage_without_disclosure() -> None:
    store = PlannerProposalStore()
    portal_draft = store.save_portal_draft(
        {"traveler_name": "Owned Traveler", "trip_id": "TRIP-OWNED"},
        owner=PortalDraftOwner(
            owner_mode="bootstrap-token",
            owner_provider="google",
            owner_subject="traveler-a",
            owner_namespace="google",
        ),
    )
    review_id = "REQ-OWNED-VALIDATION-GATE"
    _seed_manager_review(
        store,
        review_id=review_id,
        draft_id=portal_draft.draft_id,
        traveler_name="Owned Traveler",
        trip_id="TRIP-OWNED",
    )
    answers = {
        "approved_request_id": review_id,
        "traveler_name": "Wrong traveler",
        "trip_id": "TRIP-WRONG",
    }

    validation = validate_expense_linkage(
        store,
        answers,
        auth_context=_bootstrap_auth_context("traveler-b"),
    )
    assert validation.blocks_export is True
    assert len(validation.errors) == 1
    assert (
        validation.errors[0] == f"Approved request id '{review_id}' was not found in the "
        "manager-review or exception-request stores."
    )
    assert "Owned Traveler" not in validation.errors[0]
    assert "TRIP-OWNED" not in validation.errors[0]
