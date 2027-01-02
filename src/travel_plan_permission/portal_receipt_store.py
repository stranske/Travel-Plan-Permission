"""Persist owner-bound portal receipts under the existing store operation coordinator."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING, cast

from fastapi import HTTPException

from .http_contract_models import (
    PortalDraft,
    PortalExecutionBinding,
    PortalReceiptBinding,
    StoredProposal,
)
from .models import TripPlan
from .persistence.operations import (
    serialized_store_operation as _serialized_store_operation,
)
from .planner_auth import PlannerAuthContext, PlannerAuthMode
from .planner_execution_lookup import (
    planner_submission_content_matches,
    replay_stored_submission_response,
)
from .policy_api import (
    PlannerProposalOperationResponse,
    PlannerProposalSubmissionRequest,
    acceptable_proposal_execution_ids,
)
from .portal_receipts import PortalReceipt, authorize_draft_owner, owner_matches, receipt_for
from .portal_review import PortalArtifact, PortalReviewState
from .review_workflow import ReviewRequest, ReviewStatus
from .security import AuditEventType, Permission

if TYPE_CHECKING:
    from .http_service import PlannerProposalStore


class PortalReceiptStoreMixin:
    """Receipt-specific behavior without growing the legacy HTTP/store module."""

    @_serialized_store_operation
    def lookup_execution_draft(self, execution_id: str) -> PortalDraft | None:
        """Resolve linkage from persisted portal state, never a caller's payload."""

        store = cast("PlannerProposalStore", self)
        matches = [
            draft
            for draft in store.portal_drafts_by_id.values()
            if draft.submission_response is not None
            and draft.submission_response.result_payload.get("execution_id") == execution_id
        ]
        if len(matches) > 1:
            raise HTTPException(status_code=409, detail="Submitted portal snapshot conflict.")
        if matches:
            return matches[0]
        stored = store.lookup_submission(execution_id)
        # Receipt-bound submissions use a reserved version prefix. Free-form
        # caller payload keys do not establish portal linkage.
        if stored is not None and stored.request.proposal_version.startswith("portal-v1:"):
            raise HTTPException(status_code=404, detail="Portal receipt not found.")
        return None

    @_serialized_store_operation
    def portal_proposal_version_for_draft(
        self, draft_id: str, *, trip_id: str, proposal_id: str
    ) -> str:
        """Resolve proposal_version for a portal draft submission.

        Receipt-bound drafts always use ``portal-v1:{draft_id}``. New ordinary
        drafts use ``portal-draft-v1:{draft_id}`` so same-trip drafts keep
        distinct execution identities. A pre-upgrade ordinary draft keeps its
        bare ``portal-v1`` identity on resubmission only when the stored request
        belongs to that draft and no other live draft shares the execution.
        """

        store = cast("PlannerProposalStore", self)
        draft_version = f"portal-draft-v1:{draft_id}"
        draft = store.portal_drafts_by_id.get(draft_id)
        if draft is None:
            return draft_version
        if draft.receipt_binding is not None:
            return f"portal-v1:{draft_id}"
        prior_execution_id = (
            draft.submission_response.result_payload.get("execution_id")
            if draft.submission_response is not None
            else None
        )
        if isinstance(prior_execution_id, str):
            prior = store.lookup_submission(prior_execution_id)
            if (
                prior is not None
                and prior.request.proposal_version == "portal-v1"
                and prior.request.trip_id == trip_id
                and prior.request.proposal_id == proposal_id
            ):
                # A retry after a lost draft response must replay the execution
                # already committed for this draft, not fall back to portal-v1.
                if any(
                    stored.portal_binding is not None
                    and stored.portal_binding.draft_id == draft_id
                    and stored.request.proposal_version == draft_version
                    for stored in store.proposals_by_execution_id.values()
                ):
                    return draft_version
                # The old portal wrote draft_id into the request. A cached
                # response may outlive the sibling that actually submitted it.
                prior_draft_id = (
                    prior.portal_binding.draft_id
                    if prior.portal_binding is not None
                    else prior.request.payload.get("draft_id")
                )
                if prior_draft_id != draft_id:
                    return draft_version
                shared_with_other_draft = any(
                    other.draft_id != draft_id
                    and other.submission_response is not None
                    and other.submission_response.result_payload.get("execution_id")
                    == prior_execution_id
                    for other in store.portal_drafts_by_id.values()
                )
                if not shared_with_other_draft:
                    return "portal-v1"
        return draft_version

    @_serialized_store_operation
    def lookup_portal_binding_for_draft(self, draft_id: str) -> PortalExecutionBinding | None:
        """Return the server-written execution binding for an ordinary draft after eviction."""

        store = cast("PlannerProposalStore", self)
        for stored in store.proposals_by_execution_id.values():
            if stored.portal_binding is not None and stored.portal_binding.draft_id == draft_id:
                return stored.portal_binding
        return None

    def preserve_bound_submission(
        self,
        execution_id: str,
        trip_plan: TripPlan,
        request: PlannerProposalSubmissionRequest,
        *,
        portal_binding: PortalExecutionBinding | None = None,
        auth_context: PlannerAuthContext | None = None,
    ) -> bool:
        """Keep bound snapshots immutable inside record_submission's lock."""

        store = cast("PlannerProposalStore", self)
        draft = store.lookup_execution_draft(execution_id)
        if draft is not None:
            if draft.receipt_binding is not None or draft.owner is not None:
                if auth_context is None:
                    raise HTTPException(
                        status_code=404,
                        detail=(
                            "Portal receipt not found."
                            if draft.receipt_binding is not None
                            else "Portal draft not found."
                        ),
                    )
                authorize_draft_owner(draft, auth_context)
            if (
                portal_binding is not None
                and portal_binding.draft_id == draft.draft_id
                and draft.receipt_binding is None
            ):
                return False
            prior = store.lookup_submission(execution_id)
            if (
                prior is None
                or prior.trip_plan != trip_plan
                or not planner_submission_content_matches(prior.request, request)
            ):
                raise HTTPException(status_code=409, detail="Submitted portal snapshot conflict.")
            return True
        prior = store.lookup_submission(execution_id)
        if prior is not None and prior.portal_binding is not None:
            binding = prior.portal_binding
            if binding.owner is not None and (
                auth_context is None or not owner_matches(binding.owner, auth_context)
            ):
                raise HTTPException(status_code=404, detail="Portal draft not found.")
            # The portal loads and authorizes the live draft before supplying
            # this binding, even if its latest response failed to persist.
            if portal_binding == binding:
                return False
            if prior.trip_plan != trip_plan or not planner_submission_content_matches(
                prior.request, request
            ):
                raise HTTPException(status_code=409, detail="Submitted portal snapshot conflict.")
            return True
        return False

    def _replay_or_bind_submission(
        self,
        execution_id: str,
        prior_submission: StoredProposal,
        trip_plan: TripPlan,
        request: PlannerProposalSubmissionRequest,
        portal_binding: PortalExecutionBinding | None,
    ) -> PlannerProposalOperationResponse | None:
        """Replay a matching submission, attaching a server-verified portal binding if absent."""

        replayed = replay_stored_submission_response(
            prior_submission, trip_plan=trip_plan, request=request
        )
        if replayed is None:
            return None
        if portal_binding is None or prior_submission.portal_binding == portal_binding:
            return replayed
        if prior_submission.portal_binding is not None:
            raise HTTPException(status_code=409, detail="Submitted portal snapshot conflict.")
        store = cast("PlannerProposalStore", self)
        store.proposals_by_execution_id[execution_id] = replace(
            prior_submission, portal_binding=portal_binding
        )
        try:
            store._persist_state(refresh=False)
        except Exception:
            store.proposals_by_execution_id[execution_id] = prior_submission
            raise
        return replayed

    def lookup_legacy_submission_for_retry(
        self,
        execution_id: str,
        trip_plan: TripPlan,
        request: PlannerProposalSubmissionRequest,
        auth_context: PlannerAuthContext | None,
    ) -> tuple[str, StoredProposal] | None:
        """Find a pre-upgrade submission and verify its owner and content."""

        store = cast("PlannerProposalStore", self)
        identity = (request.trip_id, request.proposal_id, request.proposal_version)
        legacy_ids = acceptable_proposal_execution_ids(
            trip_id=request.trip_id,
            proposal_id=request.proposal_id,
            proposal_version=request.proposal_version,
        ) - {execution_id}
        for legacy_id in legacy_ids:
            prior = store.proposals_by_execution_id.get(legacy_id)
            if prior is None:
                continue
            saved = prior.request
            if (saved.trip_id, saved.proposal_id, saved.proposal_version) != identity:
                continue
            self.preserve_bound_submission(legacy_id, trip_plan, request, auth_context=auth_context)
            if prior.trip_plan != trip_plan or not planner_submission_content_matches(
                saved, request
            ):
                raise HTTPException(status_code=409, detail="Stored proposal submission conflict.")
            return legacy_id, prior
        return None

    @_serialized_store_operation
    def lookup_execution_projection(
        self,
        execution_id: str,
        *,
        auth_context: PlannerAuthContext,
        proposal_id: str | None = None,
    ) -> tuple[StoredProposal, PortalDraft | None] | None:
        """Return a submission with the authoritative manager decision applied.

        The submitted snapshot stays immutable; only the decision state
        (``status`` and attributed ``approval_history``) is read from the manager
        review, and the draft's exception requests from the draft-keyed policy
        store, for the draft bound to this execution.  Draft, submission
        and review are read under one store operation so a concurrent decision
        cannot be observed half-applied.
        """

        store = cast("PlannerProposalStore", self)
        stored = store.lookup_submission(execution_id, proposal_id=proposal_id)
        if stored is None:
            return None
        stored_execution_id = stored.response.result_payload.get("execution_id")
        if not isinstance(stored_execution_id, str):
            return None
        draft = store.lookup_execution_draft(stored_execution_id)
        if draft is None:
            return self._project_evicted_ordinary_execution(stored, auth_context), None
        authorize_draft_owner(draft, auth_context)
        latest = draft.submission_response
        bound_execution = latest.result_payload.get("execution_id") if latest is not None else None
        if bound_execution != stored_execution_id:
            return stored, draft
        projected = stored.trip_plan.model_copy(deep=True)
        # Exception requests are keyed by draft, not carried by the snapshot.
        projected.exception_requests = store.list_exception_requests(draft.draft_id)
        self._apply_review_decision(stored, projected, draft.draft_id)
        return replace(stored, trip_plan=projected), draft

    def _apply_review_decision(
        self,
        stored: StoredProposal,
        projected: TripPlan,
        draft_id: str,
    ) -> TripPlan:
        """Apply the persisted manager decision after verifying snapshot integrity."""

        store = cast("PlannerProposalStore", self)
        review = store.lookup_manager_review_for_draft(draft_id)
        if review is not None:
            # Only workflow-owned fields may differ from the reviewed snapshot.
            mutable = {"status", "approval_history", "exception_requests"}
            if review.trip_plan.model_dump(exclude=mutable) != stored.trip_plan.model_dump(
                exclude=mutable
            ):
                raise HTTPException(status_code=409, detail="Submitted portal snapshot conflict.")
            projected.status = review.trip_plan.status
            projected.approval_history = tuple(
                event.model_copy(deep=True) for event in review.trip_plan.approval_history
            )
        return projected

    def _project_evicted_ordinary_execution(
        self, stored: StoredProposal, auth_context: PlannerAuthContext
    ) -> StoredProposal:
        """Read the manager outcome from durable review state once the draft cache is gone.

        Projection needs the server-written binding stored with the submission
        (draft id and optional owner scope). Records without a binding are
        returned unprojected. A binding with an owner keeps the same owner
        restriction as the live draft.
        """

        binding = stored.portal_binding
        if binding is None:
            return stored
        if binding.owner is not None and not owner_matches(binding.owner, auth_context):
            raise HTTPException(status_code=404, detail="Portal draft not found.")
        projected = stored.trip_plan.model_copy(deep=True)
        self._apply_review_decision(stored, projected, binding.draft_id)
        return replace(stored, trip_plan=projected)

    @_serialized_store_operation
    def prepare_portal_receipt(
        self, answers: dict[str, object], binding: PortalReceiptBinding
    ) -> PortalDraft:
        """Atomically deduplicate one immutable owner-scoped handoff snapshot."""

        store = cast("PlannerProposalStore", self)

        existing = store.lookup_portal_receipt(binding)
        if existing is not None:
            prior = existing.receipt_binding
            if prior is None or (
                prior.snapshot_version != binding.snapshot_version
                or prior.snapshot_sha256 != binding.snapshot_sha256
            ):
                raise HTTPException(status_code=409, detail="Handoff snapshot conflict.")
            return existing
        return store.save_portal_draft(answers, receipt_binding=binding)

    @_serialized_store_operation
    def lookup_portal_receipt(self, binding: PortalReceiptBinding) -> PortalDraft | None:
        """Find a receipt only within the authenticated caller's identity scope."""

        store = cast("PlannerProposalStore", self)

        for draft in store.portal_drafts_by_id.values():
            prior = draft.receipt_binding
            if prior is not None and (
                prior.owner_mode,
                prior.owner_provider,
                prior.owner_subject,
                prior.owner_namespace,
                prior.handoff_id,
            ) == (
                binding.owner_mode,
                binding.owner_provider,
                binding.owner_subject,
                binding.owner_namespace,
                binding.handoff_id,
            ):
                return store.lookup_portal_draft(draft.draft_id)
        return None

    @_serialized_store_operation
    def read_portal_receipt(
        self, binding: PortalReceiptBinding, snapshot_version: str
    ) -> PortalReceipt:
        """Read draft and manager state under one cross-instance operation lock."""

        store = cast("PlannerProposalStore", self)

        draft = store.lookup_portal_receipt(binding)
        if draft is None:
            raise HTTPException(status_code=404, detail="Portal receipt not found.")
        if (
            draft.receipt_binding is None
            or draft.receipt_binding.snapshot_version != snapshot_version
        ):
            raise HTTPException(status_code=409, detail="Handoff snapshot conflict.")
        return receipt_for(draft, store.lookup_manager_review_for_draft(draft.draft_id))

    @_serialized_store_operation
    def cache_draft_artifacts(
        self, source: PortalDraft, artifacts: dict[str, PortalArtifact]
    ) -> PortalDraft | None:
        """Cache artifacts rendered from ``source`` only if its answers are still stored.

        A correction that commits while artifacts render clears the cache; the
        stale render must not repopulate it.
        """

        store = cast("PlannerProposalStore", self)
        current = store.portal_drafts_by_id.get(source.draft_id)
        if current is None or current.answers != source.answers:
            return None
        return store.cache_portal_artifacts(source.draft_id, artifacts)

    @_serialized_store_operation
    def record_portal_submission(
        self,
        draft_id: str,
        response: PlannerProposalOperationResponse,
    ) -> PortalDraft | None:
        """Persist the latest submission result for a saved portal draft."""

        store = cast("PlannerProposalStore", self)
        draft = store.portal_drafts_by_id.get(draft_id)
        if draft is None:
            return None
        updated = replace(
            draft,
            updated_at=datetime.now(UTC),
            submission_response=response.model_copy(deep=True),
        )
        store.portal_drafts_by_id[draft_id] = updated
        try:
            store._persist_state(refresh=False)
        except Exception:
            store.portal_drafts_by_id[draft_id] = draft
            raise
        return updated

    @_serialized_store_operation
    def complete_portal_submission(
        self,
        review: PortalReviewState,
        submission_request: PlannerProposalSubmissionRequest,
        *,
        auth_context: PlannerAuthContext | None = None,
    ) -> tuple[PlannerProposalOperationResponse, ReviewRequest]:
        """Coordinate submission retries with manager decisions across app instances."""

        from . import http_service as service

        store = cast("PlannerProposalStore", self)

        draft = store.lookup_portal_draft(review.draft_id)
        if draft is None or review.trip_plan is None:
            raise ValueError("A persisted valid portal draft is required.")
        if draft.receipt_binding is not None or draft.owner is not None:
            if auth_context is None:
                raise HTTPException(
                    status_code=404,
                    detail=(
                        "Portal receipt not found."
                        if draft.receipt_binding is not None
                        else "Portal draft not found."
                    ),
                )
            authorize_draft_owner(draft, auth_context)
        manager_review = store.lookup_manager_review_for_draft(review.draft_id)
        if draft.receipt_binding and draft.submission_response and manager_review:
            return draft.submission_response, manager_review
        resubmitting_changes = (
            manager_review is not None and manager_review.status is ReviewStatus.CHANGES_REQUESTED
        )
        if (
            manager_review is not None
            and not resubmitting_changes
            and draft.submission_response is not None
        ):
            return draft.submission_response, manager_review
        if draft.answers != review.answers:
            # A correction committed after the caller built ``review``; submitting
            # it would send the manager a plan the stored draft no longer holds.
            raise HTTPException(
                status_code=409,
                detail="Portal draft changed while submitting; review the draft and resubmit.",
            )
        if resubmitting_changes and draft.cached_artifacts:
            draft = replace(
                draft,
                cached_artifacts={},
                updated_at=datetime.now(UTC),
            )
            store.portal_drafts_by_id[review.draft_id] = draft
        response = service.submit_proposal(review.trip_plan, submission_request)
        if draft.receipt_binding and response.submission_status in {
            "failed",
            "unavailable",
        }:
            raise HTTPException(
                status_code=503 if response.submission_status == "unavailable" else 409,
                detail="Portal proposal submission was not accepted.",
            )
        recorded_response = store.record_submission(
            # Exception requests are keyed by draft and projected on readback.
            review.trip_plan.model_copy(update={"exception_requests": []}),
            submission_request,
            response,
            portal_resubmission=True,
            auth_context=auth_context,
            portal_binding=(
                PortalExecutionBinding(draft_id=draft.draft_id, owner=draft.owner)
                if draft.receipt_binding is None
                else None
            ),
        )
        store.record_portal_submission(draft.draft_id, recorded_response)
        return recorded_response, store.create_manager_review(review)

    def _require_editable_portal_draft(
        self,
        draft_id: str,
        *,
        auth_context: PlannerAuthContext,
    ) -> tuple[PortalDraft, ReviewRequest]:
        """Validate identity, ownership, receipt exclusion, and CHANGES_REQUESTED under lock."""

        store = cast("PlannerProposalStore", self)
        if auth_context.auth_mode == PlannerAuthMode.STATIC_TOKEN:
            raise HTTPException(
                status_code=403,
                detail="An individual traveler identity is required.",
            )
        if not auth_context.can(Permission.CREATE):
            raise HTTPException(
                status_code=403,
                detail="Missing required permission 'create'.",
            )
        draft = store.lookup_portal_draft(draft_id)
        if draft is None:
            raise HTTPException(status_code=404, detail="Portal draft not found.")
        if draft.receipt_binding is not None:
            if not owner_matches(draft.receipt_binding, auth_context):
                raise HTTPException(status_code=404, detail="Portal receipt not found.")
            raise HTTPException(
                status_code=409,
                detail=(
                    "Receipt-bound drafts are immutable; prepare a new handoff snapshot "
                    "to apply changes."
                ),
            )
        if draft.owner is None:
            raise HTTPException(
                status_code=403,
                detail=(
                    "Draft ownership could not be verified; create a new draft to apply changes."
                ),
            )
        if not owner_matches(draft.owner, auth_context):
            raise HTTPException(status_code=404, detail="Portal draft not found.")
        manager_review = store.lookup_manager_review_for_draft(draft_id)
        if manager_review is None or manager_review.status is not ReviewStatus.CHANGES_REQUESTED:
            raise HTTPException(
                status_code=409,
                detail=(
                    "Draft corrections are only allowed while a manager review is in "
                    "changes_requested state."
                ),
            )
        return draft, manager_review

    @_serialized_store_operation
    def authorize_editable_portal_draft(
        self,
        draft_id: str,
        *,
        auth_context: PlannerAuthContext,
    ) -> tuple[PortalDraft, ReviewRequest]:
        """Read and authorize an editable ordinary draft under the serialized lock."""

        return self._require_editable_portal_draft(draft_id, auth_context=auth_context)

    @_serialized_store_operation
    def update_portal_draft_for_changes_requested(
        self,
        draft_id: str,
        answers: dict[str, object],
        *,
        auth_context: PlannerAuthContext,
        base_answers: dict[str, object] | None = None,
    ) -> tuple[PortalDraft, ReviewRequest]:
        """Atomically validate state and persist corrected answers, invalidating cached artifacts.

        ``answers`` is the complete corrected answer set. When ``base_answers``
        is given it must equal the stored answers the caller validated against,
        so a concurrent correction cannot be overwritten with a stale merge.
        """

        store = cast("PlannerProposalStore", self)
        draft, manager_review = self._require_editable_portal_draft(
            draft_id, auth_context=auth_context
        )
        if base_answers is not None and draft.answers != base_answers:
            raise HTTPException(
                status_code=409,
                detail="Portal draft changed while editing; reload the draft and retry.",
            )
        prior_draft = store.portal_drafts_by_id[draft_id]
        prior_audit_count = len(store.security.audit_log.events)
        updated = replace(
            draft,
            answers=dict(answers),
            updated_at=datetime.now(UTC),
            cached_artifacts={},
        )
        store.portal_drafts_by_id[draft_id] = updated
        store.security.audit_log.record(
            event_type=AuditEventType.REQUEST,
            actor=auth_context.subject,
            subject=draft_id,
            outcome="draft_corrected",
            metadata={
                "surface": "workflow-portal",
                "review_id": manager_review.review_id,
            },
        )
        try:
            store._persist_state(refresh=False)
        except Exception:
            store.portal_drafts_by_id[draft_id] = prior_draft
            del store.security.audit_log.events[prior_audit_count:]
            raise
        return updated, manager_review
