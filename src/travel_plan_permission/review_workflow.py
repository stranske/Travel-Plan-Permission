"""Persisted in-runtime review workflow state for manager approval UI."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from enum import StrEnum
from uuid import uuid4

from .models import ApprovalOutcome, TripPlan, TripStatus
from .policy_api import PlannerPolicySnapshot, PolicyCheckResult


class ReviewAction(StrEnum):
    """Supported manager review actions."""

    APPROVE = "approve"
    REJECT = "reject"
    REQUEST_CHANGES = "request_changes"


class ReviewStatus(StrEnum):
    """Lifecycle states for a persisted manager review."""

    PENDING_MANAGER_REVIEW = "pending_manager_review"
    CHANGES_REQUESTED = "changes_requested"
    APPROVED = "approved"
    REJECTED = "rejected"


class InvalidReviewTransition(ValueError):
    """A manager action attempted to change a finalized review."""


class StaleReviewRevision(InvalidReviewTransition):
    """A manager decision was made against a review revision that has since changed."""


_STALE_REVIEW_REVISION_MESSAGE = (
    "This review changed after you opened it. "
    "Review the current version before recording a decision."
)


def require_review_revision(submitted_revision: str) -> None:
    """Reject manager decisions that omit the revision token from the detail form."""

    if not submitted_revision.strip():
        raise StaleReviewRevision(_STALE_REVIEW_REVISION_MESSAGE)


def review_action_error_status_code(exc: ValueError) -> int:
    """Map review action validation failures to HTTP status codes."""

    from fastapi import status

    if isinstance(exc, InvalidReviewTransition):
        return status.HTTP_409_CONFLICT
    return status.HTTP_400_BAD_REQUEST


@dataclass(frozen=True)
class ReviewHistoryEvent:
    """Immutable review workflow event."""

    event_type: str
    actor_id: str
    timestamp: datetime
    status: ReviewStatus
    rationale: str | None = None


def review_revision(review: ReviewRequest) -> str:
    """Identify the review state a manager viewed (changes on every resubmission or decision)."""

    return f"{len(review.history)}:{review.updated_at.isoformat()}"


@dataclass(frozen=True)
class ReviewRequest:
    """Persisted review request and its current decision state."""

    review_id: str
    draft_id: str
    trip_plan: TripPlan
    policy_snapshot: PlannerPolicySnapshot
    policy_result: PolicyCheckResult
    status: ReviewStatus
    submitted_at: datetime
    updated_at: datetime
    history: tuple[ReviewHistoryEvent, ...] = ()


def _now() -> datetime:
    return datetime.now(UTC)


def create_review_request(
    *,
    draft_id: str,
    trip_plan: TripPlan,
    policy_snapshot: PlannerPolicySnapshot,
    policy_result: PolicyCheckResult,
) -> ReviewRequest:
    """Create a persisted manager review request from a submitted trip."""

    submitted_at = _now()
    plan = trip_plan.model_copy(deep=True)
    plan.status = TripStatus.SUBMITTED
    history = (
        ReviewHistoryEvent(
            event_type="submitted",
            actor_id="workflow-portal",
            timestamp=submitted_at,
            status=ReviewStatus.PENDING_MANAGER_REVIEW,
            rationale="Submitted from the browser portal review screen.",
        ),
    )
    return ReviewRequest(
        review_id=uuid4().hex[:12],
        draft_id=draft_id,
        trip_plan=plan,
        policy_snapshot=policy_snapshot.model_copy(deep=True),
        policy_result=policy_result.model_copy(deep=True),
        status=ReviewStatus.PENDING_MANAGER_REVIEW,
        submitted_at=submitted_at,
        updated_at=submitted_at,
        history=history,
    )


def refresh_changes_requested_review(
    review: ReviewRequest,
    *,
    draft_id: str,
    trip_plan: TripPlan,
    policy_snapshot: PlannerPolicySnapshot,
    policy_result: PolicyCheckResult,
) -> ReviewRequest:
    """Resubmit corrected answers on the same review record.

    Keeps ``review_id``, the original ``submitted_at``, manager decision
    rationale in ``trip_plan.approval_history``, and prior workflow history.
    Recomputes the submitted trip plan and policy bundle from the corrected
    draft and appends one ``resubmitted`` queue event.
    """

    refreshed = create_review_request(
        draft_id=draft_id,
        trip_plan=trip_plan,
        policy_snapshot=policy_snapshot,
        policy_result=policy_result,
    )
    refreshed.trip_plan.approval_history = tuple(
        event.model_copy(deep=True) for event in review.trip_plan.approval_history
    )
    return replace(
        refreshed,
        review_id=review.review_id,
        submitted_at=review.submitted_at,
        history=review.history + (replace(refreshed.history[0], event_type="resubmitted"),),
    )


def apply_review_action(
    review: ReviewRequest,
    *,
    action: ReviewAction,
    actor_id: str,
    rationale: str,
) -> ReviewRequest:
    """Apply a manager decision and return the updated review request."""

    rationale_text = rationale.strip()
    if not rationale_text:
        raise ValueError("Manager review decisions require rationale text.")

    if review.status in {ReviewStatus.APPROVED, ReviewStatus.REJECTED}:
        raise InvalidReviewTransition(
            f"Manager review is already {review.status.value}; finalized reviews cannot be changed."
        )

    updated_plan = review.trip_plan.model_copy(deep=True)
    if action == ReviewAction.APPROVE:
        outcome = ApprovalOutcome.APPROVED
        next_status = ReviewStatus.APPROVED
    elif action == ReviewAction.REJECT:
        outcome = ApprovalOutcome.REJECTED
        next_status = ReviewStatus.REJECTED
    else:
        outcome = ApprovalOutcome.FLAGGED
        next_status = ReviewStatus.CHANGES_REQUESTED

    updated_plan.record_approval_decision(
        approver_id=actor_id,
        level="manager",
        outcome=outcome,
        justification=rationale_text,
    )
    event_time = _now()
    updated_history = review.history + (
        ReviewHistoryEvent(
            event_type=action.value,
            actor_id=actor_id,
            timestamp=event_time,
            status=next_status,
            rationale=rationale_text,
        ),
    )
    return ReviewRequest(
        review_id=review.review_id,
        draft_id=review.draft_id,
        trip_plan=updated_plan,
        policy_snapshot=review.policy_snapshot.model_copy(deep=True),
        policy_result=review.policy_result.model_copy(deep=True),
        status=next_status,
        submitted_at=review.submitted_at,
        updated_at=event_time,
        history=updated_history,
    )


@dataclass
class ReviewWorkflowStore:
    """In-memory persistence for manager review queue and decision history."""

    reviews_by_id: dict[str, ReviewRequest] = field(default_factory=dict)
    review_ids_by_draft_id: dict[str, str] = field(default_factory=dict)

    @staticmethod
    def _copy_review(review: ReviewRequest) -> ReviewRequest:
        return ReviewRequest(
            review_id=review.review_id,
            draft_id=review.draft_id,
            trip_plan=review.trip_plan.model_copy(deep=True),
            policy_snapshot=review.policy_snapshot.model_copy(deep=True),
            policy_result=review.policy_result.model_copy(deep=True),
            status=review.status,
            submitted_at=review.submitted_at,
            updated_at=review.updated_at,
            history=tuple(review.history),
        )

    def create_or_get(
        self,
        *,
        draft_id: str,
        trip_plan: TripPlan,
        policy_snapshot: PlannerPolicySnapshot,
        policy_result: PolicyCheckResult,
    ) -> ReviewRequest:
        review_id = self.review_ids_by_draft_id.get(draft_id)
        if review_id is not None:
            review = self.reviews_by_id.get(review_id)
            if review is not None:
                if review.status is ReviewStatus.CHANGES_REQUESTED:
                    review = refresh_changes_requested_review(
                        review,
                        draft_id=draft_id,
                        trip_plan=trip_plan,
                        policy_snapshot=policy_snapshot,
                        policy_result=policy_result,
                    )
                    self.reviews_by_id[review_id] = review
                return self._copy_review(review)
        review = create_review_request(
            draft_id=draft_id,
            trip_plan=trip_plan,
            policy_snapshot=policy_snapshot,
            policy_result=policy_result,
        )
        self.reviews_by_id[review.review_id] = review
        self.review_ids_by_draft_id[draft_id] = review.review_id
        return self._copy_review(review)

    def list_reviews(self) -> list[ReviewRequest]:
        return sorted(
            (self._copy_review(review) for review in self.reviews_by_id.values()),
            key=lambda review: (review.updated_at, review.submitted_at),
            reverse=True,
        )

    def lookup(self, review_id: str) -> ReviewRequest | None:
        review = self.reviews_by_id.get(review_id)
        if review is None:
            return None
        return self._copy_review(review)

    def lookup_by_draft(self, draft_id: str) -> ReviewRequest | None:
        review_id = self.review_ids_by_draft_id.get(draft_id)
        if review_id is None:
            return None
        return self.lookup(review_id)

    def apply_action(
        self,
        review_id: str,
        *,
        action: ReviewAction,
        actor_id: str,
        rationale: str,
        expected_revision: str | None = None,
    ) -> ReviewRequest:
        review = self.reviews_by_id.get(review_id)
        if review is None:
            raise KeyError(f"No manager review found for '{review_id}'.")
        if expected_revision is not None and expected_revision != review_revision(review):
            raise StaleReviewRevision(_STALE_REVIEW_REVISION_MESSAGE)
        updated = apply_review_action(
            review,
            action=action,
            actor_id=actor_id,
            rationale=rationale,
        )
        self.reviews_by_id[review_id] = updated
        return self._copy_review(updated)
