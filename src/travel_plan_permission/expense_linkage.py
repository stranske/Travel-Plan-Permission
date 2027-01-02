"""Resolve and validate expense drafts against manager reviews and exception requests."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from .http_contract_models import PortalDraft, PortalExecutionBinding
from .models import ExceptionRequest, ExceptionStatus
from .planner_auth import PlannerAuthContext
from .portal_receipts import (
    expense_binding_visible,
    expense_draft_visible,
    expense_review_visible,
)
from .review_workflow import ReviewRequest, ReviewStatus


@dataclass(frozen=True)
class ExpenseLinkageResolution:
    """Resolved linkage metadata for an expense draft's `approved_request_id`."""

    kind: str
    status_value: str
    is_approved: bool
    traveler_name: str | None
    trip_id: str | None


@dataclass(frozen=True)
class ExpenseLinkageValidation:
    """Validation result that also declares whether exports must be suppressed."""

    errors: tuple[str, ...] = ()
    blocks_export: bool = False
    not_found: bool = False


class ExpenseLinkageStore(Protocol):
    exception_requests_by_draft_id: dict[str, list[ExceptionRequest]]

    def lookup_manager_review(self, review_id: str) -> ReviewRequest | None: ...

    def lookup_portal_draft(self, draft_id: str) -> PortalDraft | None: ...

    def lookup_portal_draft_by_submission_request_id(
        self, request_id: str
    ) -> PortalDraft | None: ...

    def lookup_evicted_submission_draft_id(self, request_id: str) -> str | None: ...

    def lookup_manager_review_for_draft(self, draft_id: str) -> ReviewRequest | None: ...

    def lookup_expense_draft(self, draft_id: str) -> PortalDraft | None: ...

    def lookup_portal_binding_for_draft(self, draft_id: str) -> PortalExecutionBinding | None: ...


def _expense_linkage_owner_gate(
    proposal_store: ExpenseLinkageStore,
    approved_request_id: str,
    context: PlannerAuthContext,
) -> bool:
    """Hide foreign owned requests the same way as unknown IDs for expense linkage."""

    manager_review = proposal_store.lookup_manager_review(approved_request_id)
    if manager_review is not None:
        return expense_review_visible(proposal_store, manager_review, context)

    linked_draft_id, portal_draft = _lookup_linked_portal_draft(proposal_store, approved_request_id)
    manager_review = proposal_store.lookup_manager_review_for_draft(linked_draft_id)
    if manager_review is not None:
        return expense_review_visible(proposal_store, manager_review, context)

    # Check the same draft records that exception linkage reads identity from.
    if portal_draft is None:
        portal_draft = proposal_store.lookup_portal_draft(linked_draft_id)
    if portal_draft is None:
        portal_draft = proposal_store.lookup_expense_draft(linked_draft_id)
    if portal_draft is not None:
        return expense_draft_visible(portal_draft, context)

    # An evicted draft keeps its owner only in the execution binding. Records without
    # a retained owner are legacy and stay shared.
    binding = proposal_store.lookup_portal_binding_for_draft(linked_draft_id)
    return binding is None or expense_binding_visible(binding, context)


def _lookup_linked_portal_draft(
    proposal_store: ExpenseLinkageStore,
    approved_request_id: str,
) -> tuple[str, PortalDraft | None]:
    portal_draft = proposal_store.lookup_portal_draft(approved_request_id)
    if portal_draft is None:
        portal_draft = proposal_store.lookup_portal_draft_by_submission_request_id(
            approved_request_id
        )
    if portal_draft is not None:
        return portal_draft.draft_id, portal_draft

    evicted_draft_id = proposal_store.lookup_evicted_submission_draft_id(approved_request_id)
    return evicted_draft_id if evicted_draft_id is not None else approved_request_id, None


def _manager_review_linkage_resolution(
    manager_review: ReviewRequest,
) -> ExpenseLinkageResolution:
    return ExpenseLinkageResolution(
        kind="manager_review",
        status_value=manager_review.status.value,
        is_approved=manager_review.status == ReviewStatus.APPROVED,
        traveler_name=manager_review.trip_plan.traveler_name,
        trip_id=manager_review.trip_plan.trip_id,
    )


def _exception_linkage_resolution(
    proposal_store: ExpenseLinkageStore,
    linked_draft_id: str,
    portal_draft: PortalDraft | None,
) -> ExpenseLinkageResolution | None:
    exception_requests = proposal_store.exception_requests_by_draft_id.get(linked_draft_id)
    if not exception_requests:
        return None
    approved = next(
        (request for request in exception_requests if request.status == ExceptionStatus.APPROVED),
        None,
    )
    chosen = approved or exception_requests[-1]
    traveler_name: str | None = None
    trip_id: str | None = None
    if portal_draft is None:
        portal_draft = proposal_store.lookup_portal_draft(linked_draft_id)
    if portal_draft is None:
        portal_draft = proposal_store.lookup_expense_draft(linked_draft_id)
    if portal_draft is not None:
        traveler_value = portal_draft.answers.get("traveler_name")
        trip_value = portal_draft.answers.get("trip_id")
        traveler_name = str(traveler_value) if traveler_value else None
        trip_id = str(trip_value) if trip_value else None
        if trip_id is None and portal_draft.submission_response is not None:
            payload_trip_id = portal_draft.submission_response.result_payload.get("trip_id")
            if isinstance(payload_trip_id, str) and payload_trip_id:
                trip_id = payload_trip_id
    if traveler_name is None or trip_id is None:
        manager_review = proposal_store.lookup_manager_review_for_draft(linked_draft_id)
        if manager_review is not None:
            if traveler_name is None:
                traveler_name = manager_review.trip_plan.traveler_name
            if trip_id is None:
                trip_id = manager_review.trip_plan.trip_id
    return ExpenseLinkageResolution(
        kind="exception_request",
        status_value=chosen.status.value,
        is_approved=chosen.status == ExceptionStatus.APPROVED,
        traveler_name=traveler_name,
        trip_id=trip_id,
    )


def resolve_expense_linkage(
    proposal_store: ExpenseLinkageStore | None,
    approved_request_id: str,
    *,
    auth_context: PlannerAuthContext | None = None,
) -> ExpenseLinkageResolution | None:
    if proposal_store is None:
        return None
    if auth_context is not None and not _expense_linkage_owner_gate(
        proposal_store, approved_request_id, auth_context
    ):
        return None
    manager_review = proposal_store.lookup_manager_review(approved_request_id)
    if manager_review is not None:
        return _manager_review_linkage_resolution(manager_review)

    linked_draft_id, portal_draft = _lookup_linked_portal_draft(proposal_store, approved_request_id)

    exception_resolution = _exception_linkage_resolution(
        proposal_store, linked_draft_id, portal_draft
    )
    draft_manager_review = proposal_store.lookup_manager_review_for_draft(linked_draft_id)

    if draft_manager_review is not None and draft_manager_review.status in (
        ReviewStatus.REJECTED,
        ReviewStatus.CHANGES_REQUESTED,
    ):
        return _manager_review_linkage_resolution(draft_manager_review)

    if exception_resolution is not None and exception_resolution.is_approved:
        return exception_resolution

    if draft_manager_review is not None:
        return _manager_review_linkage_resolution(draft_manager_review)

    if exception_resolution is not None:
        return exception_resolution

    return None


def validate_expense_linkage(
    proposal_store: ExpenseLinkageStore | None,
    answers: dict[str, object],
    *,
    auth_context: PlannerAuthContext | None = None,
) -> ExpenseLinkageValidation:
    raw = answers.get("approved_request_id")
    if not isinstance(raw, str) or not raw.strip():
        return ExpenseLinkageValidation()
    if proposal_store is None:
        return ExpenseLinkageValidation()
    approved_request_id = raw.strip()
    resolution = resolve_expense_linkage(
        proposal_store,
        approved_request_id,
        auth_context=auth_context,
    )
    if resolution is None:
        missing_linkage_errors = (
            f"Approved request id '{approved_request_id}' was not found in the "
            "manager-review or exception-request stores.",
        )
        return ExpenseLinkageValidation(
            errors=missing_linkage_errors, blocks_export=True, not_found=True
        )
    errors: list[str] = []
    if not resolution.is_approved:
        errors.append(
            f"Approved request id '{approved_request_id}' was found in the "
            f"{resolution.kind} store but its status is '{resolution.status_value}', "
            "not approved."
        )
    traveler_value = answers.get("traveler_name")
    if (
        resolution.traveler_name is not None
        and isinstance(traveler_value, str)
        and traveler_value
        and resolution.traveler_name != traveler_value
    ):
        errors.append(
            f"Approved request id '{approved_request_id}' is for traveler "
            f"'{resolution.traveler_name}', but the expense draft lists traveler "
            f"'{traveler_value}'."
        )
    trip_value = answers.get("trip_id")
    if (
        resolution.trip_id is not None
        and isinstance(trip_value, str)
        and trip_value
        and resolution.trip_id != trip_value
    ):
        errors.append(
            f"Approved request id '{approved_request_id}' is for trip "
            f"'{resolution.trip_id}', but the expense draft lists trip "
            f"'{trip_value}'."
        )
    return ExpenseLinkageValidation(
        errors=tuple(errors),
        blocks_export=bool(errors),
    )
