"""HTTP boundary for authorized portal exception decisions."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING

from fastapi import HTTPException, Request, status

from .exception_authority import entitled_exception_level
from .models import ExceptionRequest, ExceptionStatus, InvalidExceptionTransition
from .persistence.operations import serialized_store_operation
from .planner_auth import PlannerAuthContext, PlannerAuthMode
from .portal_receipts import (
    _is_finance_exporter,
    _same_owner_namespace,
    portal_draft_visible,
    review_visible,
)
from .security import (
    AuditEventType,
    ExceptionTierEntitlementError,
    ExceptionTierEntitlements,
    Permission,
)

if TYPE_CHECKING:
    from .http_service import PlannerProposalStore


class EscalationPersistenceError(OSError):
    """Escalation could not be saved; requests and audit events were restored."""


def apply_overdue_escalations(
    proposal_store: PlannerProposalStore,
    draft_id: str,
    stored: list[ExceptionRequest],
    *,
    now: datetime | None = None,
) -> bool:
    """Mutate stored exception requests in place and record routing audit events."""

    reference_time = now or datetime.now(UTC)
    changed = False
    for index, request in enumerate(stored):
        previous_level = request.approval_level
        if not request.escalate_if_overdue(reference_time=reference_time):
            continue
        changed = True
        if request.approval_level == previous_level:
            continue
        proposal_store.security.audit_log.record(
            event_type=AuditEventType.EXCEPTION,
            actor="sla-escalation",
            subject=draft_id,
            outcome="escalated",
            metadata={
                "exception_index": index,
                "previous_level": (previous_level.value if previous_level is not None else None),
                "approval_level": (
                    request.approval_level.value if request.approval_level is not None else None
                ),
            },
        )
    return changed


def escalate_draft_exceptions(
    proposal_store: PlannerProposalStore,
    draft_id: str,
    *,
    persist: bool = True,
) -> bool:
    """Apply the existing SLA to every draft request and persist changed routing."""

    stored = proposal_store.exception_requests_by_draft_id.get(draft_id)
    if not stored:
        return False
    snapshot = [request.model_copy(deep=True) for request in stored]
    audit_count = len(proposal_store.security.audit_log.events)
    if not apply_overdue_escalations(proposal_store, draft_id, stored):
        return False
    if not persist:
        return True
    try:
        proposal_store._persist_state()
    except Exception as exc:
        stored[:] = snapshot
        del proposal_store.security.audit_log.events[audit_count:]
        raise EscalationPersistenceError(str(exc)) from exc
    return True


def escalate_all_draft_exceptions(proposal_store: PlannerProposalStore) -> None:
    """Apply all overdue routing changes atomically with one snapshot write."""

    snapshots: dict[str, list[ExceptionRequest]] = {}
    audit_count = len(proposal_store.security.audit_log.events)
    now = datetime.now(UTC)
    any_changed = False
    for draft_id, stored in proposal_store.exception_requests_by_draft_id.items():
        if not stored:
            continue
        snapshot = [request.model_copy(deep=True) for request in stored]
        if apply_overdue_escalations(proposal_store, draft_id, stored, now=now):
            snapshots[draft_id] = snapshot
            any_changed = True
    if not any_changed:
        return
    try:
        proposal_store._persist_state()
    except Exception as exc:
        for draft_id, snapshot in snapshots.items():
            proposal_store.exception_requests_by_draft_id[draft_id][:] = snapshot
        del proposal_store.security.audit_log.events[audit_count:]
        raise EscalationPersistenceError(str(exc)) from exc


def validated_portal_exception_decision(parsed: dict[str, list[str]]) -> bool:
    """Require exactly one explicit approve or reject decision value."""

    raw_values = parsed.get("decision")
    if not raw_values:
        raise HTTPException(
            status_code=422,
            detail="Exception decision must be approve or reject.",
        )
    stripped = [value.strip() for value in raw_values]
    if any(not value for value in stripped):
        raise HTTPException(
            status_code=422,
            detail="Exception decision must be approve or reject.",
        )
    unique = set(stripped)
    if len(unique) != 1:
        raise HTTPException(
            status_code=422,
            detail="Exception decision must include a single approve or reject value.",
        )
    decision = unique.pop()
    if decision not in {"approve", "reject"}:
        raise HTTPException(
            status_code=422,
            detail="Exception decision must be approve or reject.",
        )
    return decision == "approve"


def authorize_exception_namespace(
    proposal_store: PlannerProposalStore,
    draft_id: str,
    auth_context: PlannerAuthContext,
) -> None:
    """Reject callers outside the draft's bound or owned identity namespace."""

    draft = proposal_store.lookup_portal_draft(draft_id)
    owner_record = (draft.receipt_binding or draft.owner) if draft is not None else None
    if owner_record is not None and not _same_owner_namespace(owner_record, auth_context):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Exception request not found.",
        )


@serialized_store_operation
def pending_finance_exceptions(
    proposal_store: PlannerProposalStore,
    auth_context: PlannerAuthContext,
) -> list[dict[str, object]] | None:
    """Project actionable finance exceptions, or return None for invalid entitlements."""

    if not (
        auth_context.auth_mode is PlannerAuthMode.OIDC
        and _is_finance_exporter(auth_context)
        and auth_context.can(Permission.APPROVE)
    ):
        return []
    try:
        entitlements = ExceptionTierEntitlements.from_env()
    except ExceptionTierEntitlementError:
        return None

    entries: list[dict[str, object]] = []
    now = datetime.now(UTC)
    for draft_id, requests in proposal_store.exception_requests_by_draft_id.items():
        draft = proposal_store.portal_drafts_by_id.get(draft_id)
        owner = (draft.receipt_binding or draft.owner) if draft is not None else None
        if owner is None or not _same_owner_namespace(owner, auth_context):
            continue
        for index, exception in enumerate(requests):
            if exception.status not in (ExceptionStatus.PENDING, ExceptionStatus.ESCALATED):
                continue
            # The POST will apply any due escalation again under its operation lock.
            routed = exception.model_copy()
            routed.escalate_if_overdue(reference_time=now)
            level = entitled_exception_level(auth_context, routed, entitlements)
            if level is not None:
                entries.append(
                    {
                        "draft_id": draft_id,
                        "index": index,
                        "type": exception.type.value,
                        "level": level.value,
                        "amount": exception.amount,
                        "justification": exception.justification,
                    }
                )
    return entries


def decide_portal_exception(
    proposal_store: PlannerProposalStore,
    draft_id: str,
    *,
    exception_index: int,
    auth_context: PlannerAuthContext,
    approved: bool,
    notes: str | None,
) -> None:
    """Delegate namespace authorization, tier authorization, and the decision atomically."""

    # Conceal foreign requests before accessing exceptions; the store rechecks
    # the binding after acquiring its serialized operation lock.
    authorize_exception_namespace(proposal_store, draft_id, auth_context)
    try:
        proposal_store.decide_exception_request(
            draft_id,
            exception_index=exception_index,
            auth_context=auth_context,
            approved=approved,
            notes=notes,
        )
    except KeyError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Exception request not found.",
        ) from exc
    except InvalidExceptionTransition as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(exc),
        ) from exc


def exception_decision_redirect_url(
    request: Request,
    proposal_store: PlannerProposalStore,
    draft_id: str,
    auth_context: PlannerAuthContext,
    *,
    actor_role: str,
) -> str:
    """Send the decider to a page their own permissions can open after the decision.

    Before submission there is no manager review, and the admin console needs
    ``CONFIGURE``, which approvers and finance admins do not hold. Finance admins
    may decide exceptions but cannot open another traveler's review or draft.
    """

    review = proposal_store.lookup_manager_review_for_draft(draft_id)
    if review is not None and review_visible(proposal_store, review, auth_context):
        url = request.url_for("portal_manager_review_detail", review_id=review.review_id)
        return f"{url}?actor_role={actor_role}"
    if auth_context.can(Permission.CONFIGURE):
        return f"{request.url_for('portal_admin_dashboard')}?actor_role={actor_role}"
    draft = proposal_store.lookup_portal_draft(draft_id)
    if (
        draft is not None
        and auth_context.can(Permission.VIEW)
        and portal_draft_visible(draft, auth_context)
    ):
        return str(request.url_for("portal_review_detail", draft_id=draft_id))
    return str(request.url_for("portal_manager_review_queue"))
