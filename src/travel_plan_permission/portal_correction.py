"""Owner-checked correction and resubmission for changes-requested portal drafts."""

from __future__ import annotations

from typing import TYPE_CHECKING

from fastapi import FastAPI, Header, HTTPException, Request, Response, status
from fastapi.responses import HTMLResponse, RedirectResponse

from .http_contract_models import PortalDraft
from .planner_auth import PlannerAuthContext
from .portal_receipts import owner_matches
from .portal_review import portal_validation_state
from .review_workflow import ReviewStatus
from .security import Permission

if TYPE_CHECKING:
    from .http_service import PlannerProposalStore


def correction_url_for(
    request: Request,
    store: PlannerProposalStore,
    draft: PortalDraft,
    auth_context: PlannerAuthContext,
) -> str | None:
    """Return the correction link for an eligible owner, else ``None``."""

    manager_review = store.lookup_manager_review_for_draft(draft.draft_id)
    # Display hint only; the correction routes re-check everything under the store lock.
    if (
        draft.receipt_binding is None
        and draft.owner is not None
        and auth_context.can(Permission.CREATE)
        and owner_matches(draft.owner, auth_context)
        and manager_review is not None
        and manager_review.status is ReviewStatus.CHANGES_REQUESTED
    ):
        return str(request.url_for("portal_correct_draft_form", draft_id=draft.draft_id))
    return None


def register_portal_correction_routes(app: FastAPI, store: PlannerProposalStore) -> None:
    """Register the owner-scoped GET/POST correction routes for an existing draft."""

    from . import http_service as service

    def authorize(request: Request, authorization: str | None) -> PlannerAuthContext:
        # A bearer identity is required; the view-only handoff cookie never authorizes edits.
        return service._authorize_request(
            authorization,
            required_permission=Permission.CREATE,
            route=service._route_identifier(request),
        )

    @app.get(
        "/portal/review/{draft_id}/edit",
        response_class=HTMLResponse,
        name="portal_correct_draft_form",
    )
    def portal_correct_draft_form(
        request: Request,
        draft_id: str,
        authorization: str | None = Header(default=None),
    ) -> HTMLResponse:
        auth_context = authorize(request, authorization)
        draft = store.authorize_portal_correction(draft_id, auth_context=auth_context)
        review = portal_validation_state(
            draft.answers,
            required_fields=service._PORTAL_REQUIRED_FIELDS,
            canonical_payload_builder=service._canonical_payload_from_answers,
        )
        response = service._TEMPLATES.TemplateResponse(
            request=request,
            name="draft_entry.html",
            context=service._portal_template_context(
                request,
                review,
                auth_context=auth_context,
                form_action=f"/portal/review/{draft_id}/edit",
            ),
        )
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.post("/portal/review/{draft_id}/edit")
    async def portal_correct_draft(
        request: Request,
        draft_id: str,
        authorization: str | None = Header(default=None),
    ) -> Response:
        auth_context = authorize(request, authorization)
        # Fail closed before revealing validation output to a non-owner.
        store.authorize_portal_correction(draft_id, auth_context=auth_context)
        try:
            answers = service._portal_answers_from_encoded_body(await request.body())
        except UnicodeDecodeError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Portal correction body must be valid UTF-8 form data.",
            ) from exc
        review = portal_validation_state(
            answers,
            required_fields=service._PORTAL_REQUIRED_FIELDS,
            canonical_payload_builder=service._canonical_payload_from_answers,
        )
        if review.missing_fields or review.validation_errors:
            return service._TEMPLATES.TemplateResponse(
                request=request,
                name="validation_feedback.html",
                context=service._portal_template_context(
                    request,
                    review,
                    auth_context=auth_context,
                    form_action=f"/portal/review/{draft_id}/edit",
                ),
                status_code=status.HTTP_400_BAD_REQUEST,
            )
        store.correct_portal_draft(draft_id, answers, review.artifacts, auth_context=auth_context)
        return RedirectResponse(
            url=request.url_for("portal_review_detail", draft_id=draft_id),
            status_code=status.HTTP_303_SEE_OTHER,
        )
