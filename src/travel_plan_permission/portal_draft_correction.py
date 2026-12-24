"""HTTP routes for owner-scoped portal draft correction in CHANGES_REQUESTED."""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING
from urllib.parse import parse_qs

from fastapi import FastAPI, Header, HTTPException, Request, Response, status
from fastapi.responses import HTMLResponse, RedirectResponse
from pydantic import ValidationError

from .canonical import canonical_trip_plan_to_model
from .planner_auth import PlannerAuthMode
from .portal_review import (
    _apply_policy_answers,
    _reconcile_portal_fare_posted_fields,
    _review_validation_errors,
    portal_validation_state,
)
from .security import Permission

if TYPE_CHECKING:
    from .http_service import PlannerProposalStore


def register_portal_draft_edit_routes(app: FastAPI, proposal_store: PlannerProposalStore) -> None:
    """Register prefilled GET and validated POST correction routes for portal drafts."""

    from . import http_service as service

    @app.get(
        "/portal/draft/{draft_id}/edit",
        response_class=HTMLResponse,
        name="portal_draft_edit_form",
    )
    def portal_draft_edit_form(
        request: Request,
        draft_id: str,
        authorization: str | None = Header(default=None),
    ) -> HTMLResponse:
        auth_context = service._authorize_request(
            authorization,
            required_permission=Permission.CREATE,
            route=service._route_identifier(request),
        )
        if auth_context.auth_mode == PlannerAuthMode.STATIC_TOKEN:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="An individual traveler identity is required.",
            )
        draft, manager_review = proposal_store.authorize_editable_portal_draft(
            draft_id,
            auth_context=auth_context,
        )
        review = service.portal_review_state_for_persisted_draft(
            draft,
            proposal_store,
            required_fields=service._PORTAL_REQUIRED_FIELDS,
            canonical_payload_builder=service._canonical_payload_from_answers,
            generate_artifacts=False,
            manager_review=manager_review,
        )
        response = service._TEMPLATES.TemplateResponse(
            request=request,
            name="draft_entry.html",
            context=service._portal_template_context(
                request,
                review,
                auth_context=auth_context,
                form_action=f"/portal/draft/{draft_id}/edit",
                editing_draft=True,
            ),
        )
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.post("/portal/draft/{draft_id}/edit")
    async def portal_draft_edit_submit(
        request: Request,
        draft_id: str,
        authorization: str | None = Header(default=None),
    ) -> Response:
        auth_context = service._authorize_request(
            authorization,
            required_permission=Permission.CREATE,
            route=service._route_identifier(request),
        )
        if auth_context.auth_mode == PlannerAuthMode.STATIC_TOKEN:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="An individual traveler identity is required.",
            )
        draft, _ = proposal_store.authorize_editable_portal_draft(
            draft_id,
            auth_context=auth_context,
        )
        body = await request.body()
        # Fields the form did not post keep their stored values; posted fields,
        # including ones cleared to blank, replace them.
        posted_fields = set(parse_qs(body.decode("utf-8"), keep_blank_values=True))
        answers = _reconcile_portal_fare_posted_fields(
            {
                **{
                    name: value
                    for name, value in draft.answers.items()
                    if name not in posted_fields
                },
                **service._portal_answers_from_encoded_body(body),
            },
            posted_fields,
        )
        review = portal_validation_state(
            answers,
            required_fields=service._PORTAL_REQUIRED_FIELDS,
            canonical_payload_builder=service._canonical_payload_from_answers,
        )
        if (
            not review.missing_fields
            and not review.validation_errors
            and review.canonical_plan is not None
        ):
            try:
                _apply_policy_answers(
                    canonical_trip_plan_to_model(review.canonical_plan),
                    review.answers,
                )
            except ValidationError as exc:
                review = replace(review, validation_errors=_review_validation_errors(exc))
        if review.missing_fields or review.validation_errors:
            response = service._TEMPLATES.TemplateResponse(
                request=request,
                name="validation_feedback.html",
                context=service._portal_template_context(
                    request,
                    review,
                    auth_context=auth_context,
                    exceptions=[],
                    form_action=f"/portal/draft/{draft_id}/edit",
                    editing_draft=True,
                ),
                status_code=status.HTTP_400_BAD_REQUEST,
            )
            response.headers["Cache-Control"] = "no-store"
            return response
        proposal_store.update_portal_draft_for_changes_requested(
            draft_id,
            review.answers,
            auth_context=auth_context,
            base_answers=draft.answers,
        )
        redirect = RedirectResponse(
            url=request.url_for("portal_review_detail", draft_id=draft_id),
            status_code=status.HTTP_303_SEE_OTHER,
        )
        redirect.headers["Cache-Control"] = "no-store"
        return redirect
