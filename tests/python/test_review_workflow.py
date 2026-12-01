from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from travel_plan_permission.http_service import PlannerProposalStore, TripPlan
from travel_plan_permission.policy_api import check_trip_plan, get_policy_snapshot
from travel_plan_permission.review_workflow import (
    InvalidReviewTransition,
    ReviewAction,
    ReviewRequest,
    ReviewStatus,
    apply_review_action,
    resubmit_review_after_changes_requested,
)

_FIXTURE_ROOT = Path(__file__).resolve().parents[1] / "fixtures" / "planner_integration"


def _load_fixture(name: str) -> dict[str, object]:
    return json.loads((_FIXTURE_ROOT / name).read_text(encoding="utf-8"))


def _seed_manager_review(
    store: PlannerProposalStore,
    *,
    review_id: str = "REQ-410",
    draft_id: str = "draft-410",
    traveler_name: str = "Alex Rivera",
    trip_id: str = "TRIP-410",
    status: ReviewStatus = ReviewStatus.PENDING_MANAGER_REVIEW,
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
    return review


def test_resubmit_review_preserves_identity_rationale_and_approval_history() -> None:
    store = PlannerProposalStore()
    review = _seed_manager_review(store, status=ReviewStatus.PENDING_MANAGER_REVIEW)
    changes_requested = apply_review_action(
        review,
        action=ReviewAction.REQUEST_CHANGES,
        actor_id="manager-1",
        rationale="Correct the traveler name.",
    )
    store.manager_reviews.reviews_by_id[review.review_id] = changes_requested

    corrected_plan = changes_requested.trip_plan.model_copy(
        update={"traveler_name": "CHANGED-TRAVELER", "approval_history": ()}
    )
    snapshot = get_policy_snapshot(corrected_plan)
    result = check_trip_plan(corrected_plan)
    resubmitted = resubmit_review_after_changes_requested(
        changes_requested,
        draft_id=review.draft_id,
        trip_plan=corrected_plan,
        policy_snapshot=snapshot,
        policy_result=result,
    )

    assert resubmitted.review_id == review.review_id
    assert resubmitted.submitted_at == review.submitted_at
    assert resubmitted.status is ReviewStatus.PENDING_MANAGER_REVIEW
    assert resubmitted.trip_plan.traveler_name == "CHANGED-TRAVELER"
    assert resubmitted.trip_plan.approval_history == changes_requested.trip_plan.approval_history
    assert resubmitted.trip_plan.approval_history[-1].justification == "Correct the traveler name."
    assert [event.event_type for event in resubmitted.history].count("resubmitted") == 1
    assert resubmitted.history[:-1] == changes_requested.history
    assert resubmitted.history[-1].event_type == "resubmitted"
    assert resubmitted.history[-1].status is ReviewStatus.PENDING_MANAGER_REVIEW
    assert resubmitted.policy_snapshot == snapshot
    assert resubmitted.policy_result == result
    assert resubmitted.updated_at > changes_requested.updated_at


def test_resubmit_review_rejects_non_changes_requested_status() -> None:
    store = PlannerProposalStore()
    review = _seed_manager_review(store, status=ReviewStatus.PENDING_MANAGER_REVIEW)
    fixture = _load_fixture("proposal_submission.json")
    trip_plan = TripPlan.model_validate(fixture)
    snapshot = get_policy_snapshot(trip_plan)
    result = check_trip_plan(trip_plan)

    with pytest.raises(InvalidReviewTransition):
        resubmit_review_after_changes_requested(
            review,
            draft_id=review.draft_id,
            trip_plan=trip_plan,
            policy_snapshot=snapshot,
            policy_result=result,
        )


def test_resubmit_review_updated_at_advances(monkeypatch: pytest.MonkeyPatch) -> None:
    store = PlannerProposalStore()
    frozen = datetime(2025, 10, 9, 12, 0, tzinfo=UTC)

    class FrozenDateTime(datetime):
        @classmethod
        def now(cls, _tz=None):
            return frozen

    monkeypatch.setattr("travel_plan_permission.review_workflow.datetime", FrozenDateTime)

    review = _seed_manager_review(store, status=ReviewStatus.PENDING_MANAGER_REVIEW)
    changes_requested = apply_review_action(
        review,
        action=ReviewAction.REQUEST_CHANGES,
        actor_id="manager-1",
        rationale="Update details.",
    )
    assert changes_requested.updated_at == frozen

    monkeypatch.setattr(
        "travel_plan_permission.review_workflow.datetime",
        type(
            "LaterDateTime",
            (datetime,),
            {"now": classmethod(lambda _cls, _tz=None: frozen.replace(hour=13))},
        ),
    )

    corrected = changes_requested.trip_plan.model_copy(update={"traveler_name": "Resubmitted"})
    resubmitted = resubmit_review_after_changes_requested(
        changes_requested,
        draft_id=review.draft_id,
        trip_plan=corrected,
        policy_snapshot=get_policy_snapshot(corrected),
        policy_result=check_trip_plan(corrected),
    )
    assert resubmitted.updated_at == frozen.replace(hour=13)
