"""Owner-scoped, immutable handoff receipts over the real portal review workflow."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Annotated, Any, Literal
from urllib.parse import parse_qs, urlencode

from fastapi import FastAPI, Header, HTTPException, Query, Request, Response, status
from fastapi.responses import HTMLResponse, RedirectResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator

from .http_contract_models import (
    PortalDraft,
    PortalDraftOwner,
    PortalExecutionBinding,
    PortalReceiptBinding,
)
from .planner_auth import (
    PlannerAuthConfig,
    PlannerAuthContext,
    PlannerAuthMode,
    _oidc_provider_settings,
)
from .policy_api import PlannerProposalSubmissionRequest
from .portal_handoff import issue_handoff_token, verify_handoff_token
from .portal_review import (
    portal_validation_state,
)
from .review_workflow import ReviewRequest, ReviewStatus
from .security import Permission

if TYPE_CHECKING:
    from .http_service import PlannerProposalStore

Identifier = Annotated[str, Field(pattern=r"^[A-Za-z0-9_.:-]{1,80}$")]
_SNAPSHOT_VERSION_QUERY = Query()


class PortalHandoffRequest(BaseModel):
    """A caller's retry key and complete immutable portal-form snapshot."""

    model_config = ConfigDict(extra="forbid")
    handoff_id: Identifier
    snapshot_version: Identifier
    answers: dict[str, str]

    @field_validator("answers")
    @classmethod
    def bound_answers(cls, value: dict[str, str]) -> dict[str, str]:
        if len(value) > 80 or any(len(k) > 100 or len(v) > 4096 for k, v in value.items()):
            raise ValueError("Portal answers exceed the bounded handoff contract.")
        if len(json.dumps(value).encode()) > 65536:
            raise ValueError("Portal answers exceed the bounded handoff contract.")
        return value


class PortalReceipt(BaseModel):
    """Truthful persisted submission and manager-review evidence, without form data."""

    contract_version: Literal["portal-receipt/v1"] = "portal-receipt/v1"
    handoff_id: str
    snapshot_version: str
    snapshot_sha256: str
    draft_id: str
    state: Literal["prepared", "submitted", "pending_review", "decision_recorded"]
    prepared_at: datetime
    observed_at: datetime
    request_id: str | None = None
    execution_id: str | None = None
    review_id: str | None = None
    submitted_at: datetime | None = None
    decision: str | None = None
    decision_at: datetime | None = None


def identity_namespace(context: PlannerAuthContext) -> str:
    """Bind OIDC subjects to their verified issuer and configured audience."""

    if context.auth_mode == PlannerAuthMode.OIDC:
        config = PlannerAuthConfig.from_env()
        return json.dumps([_oidc_provider_settings(config)["issuer"], config.oidc_audience])
    return context.provider


def owner_matches(
    owner: PortalReceiptBinding | PortalDraftOwner, context: PlannerAuthContext
) -> bool:
    """Never derive request ownership from a display name or a correlation ID."""

    return (
        owner.owner_mode,
        owner.owner_provider,
        owner.owner_subject,
        owner.owner_namespace,
    ) == (
        context.auth_mode.value,
        context.provider,
        context.subject,
        identity_namespace(context),
    )


def _same_owner_namespace(
    owner: PortalReceiptBinding | PortalDraftOwner, context: PlannerAuthContext
) -> bool:
    return (
        owner.owner_mode,
        owner.owner_provider,
        owner.owner_namespace,
    ) == (context.auth_mode.value, context.provider, identity_namespace(context))


def _is_finance_exporter(context: PlannerAuthContext) -> bool:
    """Identify finance callers, whose role also holds ``APPROVE`` in ``DEFAULT_ROLES``."""

    return context.can(Permission.EXPORT) and not context.can(Permission.CREATE)


def _namespace_finance_export_visible(
    owner: PortalReceiptBinding | PortalDraftOwner | None,
    context: PlannerAuthContext,
) -> bool:
    """Allow cross-traveler expense access for same-namespace finance exporters."""

    return (
        owner is not None
        and _same_owner_namespace(owner, context)
        and _is_finance_exporter(context)
    )


def draft_owner_for(context: PlannerAuthContext) -> PortalDraftOwner:
    """Capture verified individual traveler identity for an ordinary portal draft."""

    if context.auth_mode == PlannerAuthMode.STATIC_TOKEN:
        raise HTTPException(status_code=403, detail="An individual traveler identity is required.")
    return PortalDraftOwner(
        owner_mode=context.auth_mode.value,
        owner_provider=context.provider,
        owner_subject=context.subject,
        owner_namespace=identity_namespace(context),
    )


def can_edit_portal_draft(
    draft: PortalDraft,
    manager_review: ReviewRequest | None,
    auth_context: PlannerAuthContext | None,
) -> bool:
    """Return whether the caller may open or submit an in-place correction."""

    return (
        auth_context is not None
        and auth_context.auth_mode != PlannerAuthMode.STATIC_TOKEN
        and auth_context.can(Permission.CREATE)
        and draft.receipt_binding is None
        and draft.owner is not None
        and owner_matches(draft.owner, auth_context)
        and manager_review is not None
        and manager_review.status is ReviewStatus.CHANGES_REQUESTED
    )


def authorize_draft_owner(draft: PortalDraft, context: PlannerAuthContext) -> None:
    """Preserve legacy portal behavior while protecting bound and owned drafts."""

    if draft.receipt_binding is not None and not owner_matches(draft.receipt_binding, context):
        raise HTTPException(status_code=404, detail="Portal receipt not found.")
    if draft.owner is not None and not owner_matches(draft.owner, context):
        raise HTTPException(status_code=404, detail="Portal draft not found.")


def _review_owner(
    store: Any, review: ReviewRequest
) -> PortalReceiptBinding | PortalDraftOwner | None:
    draft: PortalDraft | None = store.lookup_portal_draft(review.draft_id)
    if draft is not None:
        return draft.receipt_binding or draft.owner
    if hasattr(store, "lookup_evicted_draft_owner"):
        owner: PortalDraftOwner | None = store.lookup_evicted_draft_owner(review.draft_id)
        if owner is not None:
            return owner
    if hasattr(store, "lookup_portal_binding_for_draft"):
        binding: PortalExecutionBinding | None = store.lookup_portal_binding_for_draft(
            review.draft_id
        )
        if binding is not None:
            return binding.owner
    return None


def _owner_or_approver_visible(
    owner: PortalReceiptBinding | PortalDraftOwner | None,
    context: PlannerAuthContext,
) -> bool:
    """Finance approval authority does not extend to another traveler's requests."""

    return (
        owner is None
        or owner_matches(owner, context)
        or (
            _same_owner_namespace(owner, context)
            and context.can(Permission.APPROVE)
            and not _is_finance_exporter(context)
        )
    )


def review_visible(store: Any, review: ReviewRequest, context: PlannerAuthContext) -> bool:
    """Apply the owner and approver rules to manager review pages."""

    return _owner_or_approver_visible(_review_owner(store, review), context)


def expense_review_visible(store: Any, review: ReviewRequest, context: PlannerAuthContext) -> bool:
    """Apply expense visibility to the approval linked to an expense."""

    owner = _review_owner(store, review)
    return _owner_or_approver_visible(owner, context) or _namespace_finance_export_visible(
        owner, context
    )


def expense_binding_visible(binding: PortalExecutionBinding, context: PlannerAuthContext) -> bool:
    """Apply expense visibility to the persisted owner of an evicted draft."""

    return _owner_or_approver_visible(binding.owner, context) or _namespace_finance_export_visible(
        binding.owner, context
    )


def receipt_for(draft: PortalDraft, review: ReviewRequest | None) -> PortalReceipt:
    """Read only actual persisted submission/review state; preparation is not sent."""

    binding = draft.receipt_binding
    if binding is None:
        raise HTTPException(status_code=404, detail="Portal receipt not found.")
    submission = draft.submission_response
    state: Literal["prepared", "submitted", "pending_review", "decision_recorded"] = "prepared"
    decision = None
    decision_at = None
    if submission is not None:
        state = "submitted"
    if review is not None:
        state = "pending_review"
        if review.status != ReviewStatus.PENDING_MANAGER_REVIEW:
            state = "decision_recorded"
            decision = review.status.value
            decision_at = review.updated_at
    return PortalReceipt(
        handoff_id=binding.handoff_id,
        snapshot_version=binding.snapshot_version,
        snapshot_sha256=binding.snapshot_sha256,
        draft_id=draft.draft_id,
        state=state,
        prepared_at=binding.prepared_at,
        observed_at=datetime.now(UTC),
        request_id=submission.request_id if submission else None,
        execution_id=(str(submission.result_payload["execution_id"]) if submission else None),
        review_id=review.review_id if review else None,
        submitted_at=review.submitted_at if review else None,
        decision=decision,
        decision_at=decision_at,
    )


def register_portal_receipt_routes(app: FastAPI, store: PlannerProposalStore) -> None:
    """Register bounded identity-authenticated handoff creation and status lookup."""

    from . import http_service as service

    def context_for(
        request: Request, authorization: str | None, permission: Permission
    ) -> PlannerAuthContext:
        context = service._authorize_request(
            authorization,
            required_permission=permission,
            route=service._route_identifier(request),
        )
        if context.auth_mode == PlannerAuthMode.STATIC_TOKEN:
            raise HTTPException(
                status_code=403, detail="An individual traveler identity is required."
            )
        return context

    def binding_for(
        context: PlannerAuthContext,
        handoff_id: str,
        version: str = "",
        digest: str = "",
    ) -> PortalReceiptBinding:
        return PortalReceiptBinding(
            owner_mode=context.auth_mode.value,
            owner_provider=context.provider,
            owner_subject=context.subject,
            owner_namespace=identity_namespace(context),
            handoff_id=handoff_id,
            snapshot_version=version,
            snapshot_sha256=digest,
            prepared_at=datetime.now(UTC),
        )

    @app.post("/api/planner/portal-handoffs", response_model=PortalReceipt)
    def prepare_handoff(
        request: Request,
        response: Response,
        payload: PortalHandoffRequest,
        authorization: str | None = Header(default=None),
    ) -> PortalReceipt:
        context = context_for(request, authorization, Permission.CREATE)
        if set(payload.answers) - set(service._PORTAL_FIELDS):
            raise HTTPException(status_code=422, detail="Unknown portal answer field.")
        answers = service._portal_answers_from_encoded_body(urlencode(payload.answers).encode())
        review = portal_validation_state(
            answers,
            required_fields=service._PORTAL_REQUIRED_FIELDS,
            canonical_payload_builder=service._canonical_payload_from_answers,
        )
        if review.missing_fields or review.validation_errors:
            raise HTTPException(
                status_code=422, detail="Complete valid portal answers are required."
            )
        aligned_answers = review.answers
        digest = hashlib.sha256(
            json.dumps(aligned_answers, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        draft = store.prepare_portal_receipt(
            aligned_answers,
            binding_for(context, payload.handoff_id, payload.snapshot_version, digest),
        )
        response.headers["Cache-Control"] = "no-store"
        return receipt_for(draft, store.lookup_manager_review_for_draft(draft.draft_id))

    @app.get("/api/planner/portal-handoffs/{handoff_id}", response_model=PortalReceipt)
    def get_receipt(
        request: Request,
        response: Response,
        handoff_id: Identifier,
        snapshot_version: Identifier = _SNAPSHOT_VERSION_QUERY,
        authorization: str | None = Header(default=None),
    ) -> PortalReceipt:
        context = context_for(request, authorization, Permission.VIEW)
        response.headers["Cache-Control"] = "no-store"
        return store.read_portal_receipt(binding_for(context, handoff_id), snapshot_version)

    @app.post("/api/planner/portal-handoffs/{handoff_id}/browser-session")
    def browser_session(
        request: Request,
        response: Response,
        handoff_id: Identifier,
        snapshot_version: Identifier = _SNAPSHOT_VERSION_QUERY,
        authorization: str | None = Header(default=None),
    ) -> dict[str, str]:
        context = context_for(request, authorization, Permission.VIEW)
        draft = store.lookup_portal_receipt(binding_for(context, handoff_id))
        if draft is None:
            raise HTTPException(status_code=404, detail="Portal receipt not found.")
        if (
            draft.receipt_binding is None
            or draft.receipt_binding.snapshot_version != snapshot_version
        ):
            raise HTTPException(status_code=409, detail="Handoff snapshot conflict.")
        response.headers["Cache-Control"] = "no-store"
        # The short-lived capability is view-only. Never put a service bearer in the browser/URL.
        return {
            "draft_id": draft.draft_id,
            "handoff_token": issue_handoff_token(
                draft.draft_id, secret=service._resolve_handoff_secret_or_503()
            ),
        }

    @app.post("/portal/handoff/receipt")
    async def open_receipt(request: Request) -> Response:
        # POST body keeps this view-only capability out of browser history and referrers.
        body = await request.body()
        if len(body) > 4096:
            raise HTTPException(status_code=413, detail="Handoff capability is too large.")
        values = parse_qs(body.decode(), keep_blank_values=True)
        token = values.get("handoff_token", [""])[-1]
        secret = service._resolve_handoff_secret_or_503()
        draft_id = verify_handoff_token(token, secret=secret)
        if draft_id is None or store.lookup_portal_draft(draft_id) is None:
            raise HTTPException(status_code=401, detail="Handoff session is invalid or expired.")
        response = RedirectResponse(
            url=request.url_for("portal_review_detail", draft_id=draft_id),
            status_code=303,
        )
        response.headers["Cache-Control"] = "no-store"
        service._set_handoff_cookie(response, request, token)
        return response


def register_portal_submission_route(app: FastAPI, proposal_store: PlannerProposalStore) -> None:
    """Keep the existing authenticated browser submission on the receipt-aware store."""

    from . import http_service as service

    @app.post("/portal/review/{draft_id}/submit", response_class=HTMLResponse)
    def portal_submit_request(
        request: Request,
        draft_id: str,
        authorization: str | None = Header(default=None),
    ) -> HTMLResponse:
        auth_context = service._authorize_request(
            authorization,
            required_permission=Permission.CREATE,
            route=service._route_identifier(request),
        )
        draft = proposal_store.lookup_portal_draft(draft_id)
        if draft is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"No portal draft found for '{draft_id}'.",
            )
        authorize_draft_owner(draft, auth_context)
        review = service.portal_review_state_for_persisted_draft(
            draft,
            proposal_store,
            required_fields=service._PORTAL_REQUIRED_FIELDS,
            canonical_payload_builder=service._canonical_payload_from_answers,
        )
        if review.trip_plan is None or review.missing_fields or review.validation_errors:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="; ".join(review.validation_errors)
                or "Complete the request review before submitting the portal draft.",
            )
        if review.policy_blocking_codes:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "message": "Portal proposal submission blocked by policy verdict.",
                    "blocking_codes": review.policy_blocking_codes,
                },
            )
        proposal_id = f"{review.trip_plan.trip_id.lower()}-portal-request"
        submission_request = PlannerProposalSubmissionRequest(
            trip_id=review.trip_plan.trip_id,
            proposal_id=proposal_id,
            # Embed the durable draft id so same-trip drafts keep independent
            # execution identities; only "portal-v1:" marks receipt-bound drafts,
            # while a pre-upgrade sole bare "portal-v1" draft keeps its prior ID.
            proposal_version=proposal_store.portal_proposal_version_for_draft(
                draft_id,
                trip_id=review.trip_plan.trip_id,
                proposal_id=proposal_id,
            ),
            payload={
                "channel": "workflow-portal",
                "draft_id": draft_id,
                "review_surface": "browser",
            },
        )
        submission_response, manager_review = proposal_store.complete_portal_submission(
            review, submission_request, auth_context=auth_context
        )
        review = service.portal_review_state_for_persisted_draft(
            draft,
            proposal_store,
            required_fields=service._PORTAL_REQUIRED_FIELDS,
            canonical_payload_builder=service._canonical_payload_from_answers,
            submission_response=submission_response,
            manager_review=manager_review,
        )
        return service._TEMPLATES.TemplateResponse(
            request=request,
            name="review_summary.html",
            context=service._portal_template_context(
                request,
                review,
                auth_context=auth_context,
                exceptions=proposal_store.list_exception_requests(draft_id),
                can_edit_draft=can_edit_portal_draft(draft, manager_review, auth_context),
            ),
        )


def authorize_portal_view(
    request: Request,
    authorization: str | None,
    *,
    draft_id: str,
) -> PlannerAuthContext:
    from . import http_service as service

    if authorization is None:
        handoff_context = service._handoff_view_context(request, draft_id)
        if handoff_context is not None:
            return handoff_context
    context = service._authorize_request(
        authorization,
        required_permission=Permission.VIEW,
        route=service._route_identifier(request),
    )
    draft = request.app.state.proposal_store.lookup_portal_draft(draft_id)
    if draft is not None:
        if draft.receipt_binding is not None:
            authorize_draft_owner(draft, context)
        elif not portal_draft_visible(draft, context):
            raise HTTPException(status_code=404, detail="Portal draft not found.")
    return context


def portal_draft_visible(draft: PortalDraft, context: PlannerAuthContext) -> bool:
    """Mirror ``authorize_portal_view`` for an authenticated caller without raising."""

    if draft.receipt_binding is not None:
        return owner_matches(draft.receipt_binding, context) and (
            draft.owner is None or owner_matches(draft.owner, context)
        )
    return _owner_or_approver_visible(draft.owner, context)


def expense_draft_visible(draft: PortalDraft, context: PlannerAuthContext) -> bool:
    """Apply expense visibility to a saved draft."""

    return portal_draft_visible(draft, context) or (
        draft.receipt_binding is None and _namespace_finance_export_visible(draft.owner, context)
    )
