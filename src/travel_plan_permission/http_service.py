"""Planner-facing HTTP service for local and preview integration testing."""

from __future__ import annotations

import argparse
import logging
import os
import sys
import tempfile
import threading
from contextlib import nullcontext, suppress
from copy import deepcopy
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from functools import partial
from pathlib import Path
from typing import Any, cast
from urllib.parse import parse_qs
from uuid import uuid4

import uvicorn
from fastapi import (
    FastAPI,
    Header,
    HTTPException,
    Query,
    Request,
    Response,
    status,
)
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from pydantic import ValidationError

from . import audit, demo_seed
from .canonical import canonical_trip_plan_to_model
from .exception_authority import authorize_exception_tier
from .exception_decisions import (
    EscalationPersistenceError,
    authorize_exception_namespace,
    decide_portal_exception,
    escalate_all_draft_exceptions,
    escalate_draft_exceptions,
)
from .expense_review import build_expense_review_state
from .export import ExportService
from .http_contract_models import (
    DraftExceptionEntry,
    ExpensePortalReviewState,
    PlannerReadinessResponse,
    PlannerRuntimeConfig,
    PlannerRuntimeConfigError,
    PortalDraft,
    PortalDraftOwner,
    PortalReceiptBinding,
    RoleView,
    StoredProposal,
)
from .models import (
    ExceptionRequest,
    ExceptionStatus,
    ExceptionType,
    ExpenseCategory,
    ExpenseReport,
    TripPlan,
)
from .persistence import PortalStateStore, resolve_portal_state_store
from .persistence.operations import portal_store_lifespan
from .persistence.operations import (
    serialized_store_operation as _serialized_store_operation,
)
from .persistence.resolver import PORTAL_DATABASE_URL_ENV
from .persistence.serialization import (
    portal_draft_from_state as _portal_draft_from_state,
)
from .persistence.serialization import (
    portal_draft_to_state as _portal_draft_to_state,
)
from .persistence.serialization import (
    serialize_planner_state,
)
from .planner_auth import (
    OIDCAuthenticationError,
    PlannerAuthConfig,
    PlannerAuthContext,
    PlannerAuthMode,
    authenticate_request,
)
from .planner_http_routes import register_planner_api_routes
from .policy_api import (
    PlannerPolicySnapshot,
    PlannerProposalEvaluationRequest,
    PlannerProposalOperationResponse,
    PlannerProposalStatusRequest,
    PlannerProposalSubmissionRequest,
    PolicyCheckResult,
    check_trip_plan,
    get_policy_snapshot,
)
from .policy_api import (
    submit_proposal as submit_proposal,
)
from .portal_handoff import (
    HANDOFF_COOKIE_MAX_AGE_SECONDS,
    HANDOFF_COOKIE_NAME,
    issue_handoff_token,
    issue_pending_handoff_token,
    portal_submission_ready,
    resolve_handoff_signing_secret,
    verify_handoff_token,
)
from .portal_receipt_store import PortalReceiptStoreMixin
from .portal_receipts import (
    authorize_draft_owner,
    can_edit_portal_draft,
    draft_owner_for,
    register_portal_receipt_routes,
    register_portal_submission_route,
    review_visible,
)
from .portal_receipts import (
    authorize_portal_view as _authorize_portal_view,
)
from .portal_review import (
    PortalArtifact,
    PortalReviewState,
    _apply_policy_answers,
    _review_validation_errors,
    portal_validation_state,
)
from .portal_review import (
    portal_review_state_for_persisted_draft as portal_review_state_for_persisted_draft,
)
from .receipt_delivery import ReceiptDelivery
from .review_workflow import (
    ReviewAction,
    ReviewHistoryEvent,
    ReviewRequest,
    ReviewStatus,
    ReviewWorkflowStore,
    review_action_error_status_code,
)
from .security import (
    DEFAULT_ROLES,
    AuditEventType,
    AuditLogEvent,
    Permission,
    RoleName,
    SecurityModel,
)

logger = logging.getLogger(__name__)

__all__ = [
    "PlannerProposalStore",
    "PortalDraft",
    "TripPlan",
    "check_trip_plan",
    "create_app",
    "get_policy_snapshot",
    "main",
]

_TEMPLATES = Jinja2Templates(directory=str(Path(__file__).resolve().parent / "templates"))
_PORTAL_CANONICAL_FIELDS: tuple[str, ...] = (
    "traveler_name",
    "business_purpose",
    "cost_center",
    "destination_zip",
    "city_state",
    "event_dates",
    "departure_city_airport",
    "return_city_airport",
    "depart_date",
    "return_date",
    "event_registration_cost",
    "flight_pref_outbound.carrier_flight",
    "flight_pref_outbound.depart_time",
    "flight_pref_outbound.arrive_time",
    "flight_pref_outbound.roundtrip_cost",
    "flight_pref_return.carrier_flight",
    "flight_pref_return.depart_time",
    "flight_pref_return.arrive_time",
    "lowest_cost_roundtrip",
    "parking_estimate",
    "hotel.name",
    "hotel.address",
    "hotel.city_state",
    "hotel.nightly_rate",
    "hotel.nights",
    "hotel.conference_hotel",
    "hotel.price_compare_notes",
    "comparable_hotels[0].name",
    "comparable_hotels[0].nightly_rate",
    "comparable_hotels[1].name",
    "comparable_hotels[1].nightly_rate",
    "ground_transport_pref",
    "ground_transport_estimate",
    "ground_transport.mosers_vehicle_planned",
    "ground_transport.mileage_planned",
    "ground_transport.mileage_miles",
    "ground_transport.mileage_cost",
    "ground_transport.rideshare_planned",
    "ground_transport.rideshare_cost",
    "ground_transport.shuttle_planned",
    "ground_transport.shuttle_cost",
    "ground_transport.rental_planned",
    "ground_transport.rental_cost",
    "ground_transport.rental_company",
    "ground_transport.rental_daily_rate",
    "ground_transport.rental_reason",
    "meal_counts.breakfast",
    "meal_counts.lunch",
    "meal_counts.dinner",
    "attestations.budget_ok",
    "notes",
)
_PORTAL_POLICY_FIELDS: tuple[str, ...] = (
    "booking_date",
    "selected_fare",
    "lowest_fare",
    "cabin_class",
    "flight_duration_hours",
    "fare_evidence_attached",
    "driving_cost",
    "flight_cost",
    "distance_from_office_miles",
    "overnight_stay",
    "meals_provided",
    "meal_per_diem_requested",
)
_PORTAL_FIELDS: tuple[str, ...] = _PORTAL_CANONICAL_FIELDS + _PORTAL_POLICY_FIELDS
_PORTAL_OPTIONAL_FIELDS = {
    "cost_center",
    "event_dates",
    "departure_city_airport",
    "return_city_airport",
    "event_registration_cost",
    "flight_pref_outbound.carrier_flight",
    "flight_pref_outbound.depart_time",
    "flight_pref_outbound.arrive_time",
    "flight_pref_outbound.roundtrip_cost",
    "flight_pref_return.carrier_flight",
    "flight_pref_return.depart_time",
    "flight_pref_return.arrive_time",
    "lowest_cost_roundtrip",
    "parking_estimate",
    "hotel.name",
    "hotel.address",
    "hotel.city_state",
    "hotel.nightly_rate",
    "hotel.nights",
    "hotel.conference_hotel",
    "hotel.price_compare_notes",
    "comparable_hotels[0].name",
    "comparable_hotels[0].nightly_rate",
    "comparable_hotels[1].name",
    "comparable_hotels[1].nightly_rate",
    "ground_transport_pref",
    "ground_transport_estimate",
    "ground_transport.mosers_vehicle_planned",
    "ground_transport.mileage_planned",
    "ground_transport.mileage_miles",
    "ground_transport.mileage_cost",
    "ground_transport.rideshare_planned",
    "ground_transport.rideshare_cost",
    "ground_transport.shuttle_planned",
    "ground_transport.shuttle_cost",
    "ground_transport.rental_planned",
    "ground_transport.rental_cost",
    "ground_transport.rental_company",
    "ground_transport.rental_daily_rate",
    "ground_transport.rental_reason",
    "meal_counts.breakfast",
    "meal_counts.lunch",
    "meal_counts.dinner",
    "attestations.budget_ok",
    "notes",
    "booking_date",
    "selected_fare",
    "lowest_fare",
    "cabin_class",
    "flight_duration_hours",
    "fare_evidence_attached",
    "driving_cost",
    "flight_cost",
    "distance_from_office_miles",
    "overnight_stay",
    "meals_provided",
    "meal_per_diem_requested",
}
_PORTAL_REQUIRED_FIELDS: tuple[str, ...] = tuple(
    field_name
    for field_name in _PORTAL_CANONICAL_FIELDS
    if field_name not in _PORTAL_OPTIONAL_FIELDS
)
_PORTAL_BOOLEAN_FIELDS = {
    "hotel.conference_hotel",
    "attestations.budget_ok",
    "ground_transport.mosers_vehicle_planned",
    "ground_transport.mileage_planned",
    "ground_transport.rideshare_planned",
    "ground_transport.shuttle_planned",
    "ground_transport.rental_planned",
    "fare_evidence_attached",
    "overnight_stay",
    "meals_provided",
    "meal_per_diem_requested",
}
_PORTAL_MAX_DRAFTS = 64
_PORTAL_STATE_ENV_VAR = "TPP_PORTAL_STATE_PATH"
_PORTAL_STATE_DEFAULT_PATH = Path("var") / "portal-runtime-state.sqlite3"
_EXPENSE_FIELDS: tuple[str, ...] = (
    "approved_request_id",
    "trip_id",
    "traveler_name",
    "cost_center",
    "expense_description",
    "expense_category",
    "expense_amount",
    "expense_date",
    "expense_vendor",
    "receipt_file_reference",
    "receipt_file_size_bytes",
    "receipt_total",
    "receipt_date",
    "receipt_vendor",
    "receipt_paid_by_third_party",
    "third_party_paid_explanation",
    "receipt_ocr_text",
    "manager_disposition",
    "accounting_disposition",
    "reimbursement_status",
)
_EXPENSE_REQUIRED_FIELDS: tuple[str, ...] = (
    "approved_request_id",
    "trip_id",
    "traveler_name",
    "expense_description",
    "expense_category",
    "expense_amount",
    "expense_date",
)
_EXPENSE_BOOLEAN_FIELDS = {"receipt_paid_by_third_party"}
_EXPENSE_STATUS_OPTIONS: tuple[str, ...] = (
    "draft",
    "manager_review",
    "accounting_review",
    "export_ready",
    "reimbursed",
)


def _route_identifier(request: Request) -> str:
    route = request.scope.get("route")
    route_path = getattr(route, "path", None)
    return f"{request.method} {route_path or request.url.path}"


def _authorize_request(
    authorization: str | None,
    *,
    required_permission: Permission,
    route: str | None = None,
) -> PlannerAuthContext:
    config = PlannerAuthConfig.from_env()
    if not config.is_ready:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Planner auth config is not ready.",
        )
    try:
        return authenticate_request(
            authorization,
            config=config,
            required_permission=required_permission,
            route=route,
        )
    except OIDCAuthenticationError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={"error_code": exc.error_code, "message": str(exc)},
            headers={"WWW-Authenticate": f'Bearer error="{exc.error_code}"'},
        ) from exc
    except PermissionError as exc:
        detail = str(exc)
        status_code = (
            status.HTTP_401_UNAUTHORIZED
            if detail == "Missing bearer token."
            else status.HTTP_403_FORBIDDEN
        )
        raise HTTPException(status_code=status_code, detail=detail) from exc
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc


def _set_handoff_cookie(response: Response, request: Request, token: str) -> None:
    response.set_cookie(
        HANDOFF_COOKIE_NAME,
        token,
        max_age=HANDOFF_COOKIE_MAX_AGE_SECONDS,
        httponly=True,
        secure=request.url.scheme == "https",
        samesite="lax",
        path="/portal",
    )


def _resolve_handoff_secret_or_503() -> str:
    try:
        return resolve_handoff_signing_secret()
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc


def _handoff_view_context(request: Request, draft_id: str) -> PlannerAuthContext | None:
    try:
        secret = resolve_handoff_signing_secret()
    except ValueError:
        return None
    subject = verify_handoff_token(
        request.cookies.get(HANDOFF_COOKIE_NAME),
        secret=secret,
    )
    if subject != draft_id:
        return None
    return PlannerAuthContext(
        subject=f"handoff:{draft_id}",
        permissions=(Permission.VIEW,),
        provider="trip-planner-handoff",
        expires_at=None,
        auth_mode=PlannerAuthMode.STATIC_TOKEN,
    )


def _copy_exception_request(request: ExceptionRequest) -> ExceptionRequest:
    """Return a deep copy of an exception request."""

    return ExceptionRequest.model_validate(request.model_dump(mode="python"))


def _resolve_role_view(role_name: str | None) -> RoleView:
    """Resolve a role name into a UI-ready role/permission view."""

    try:
        role = RoleName(role_name or RoleName.TRAVELER.value)
    except ValueError:
        role = RoleName.TRAVELER
    permissions = tuple(sorted(DEFAULT_ROLES[role].permissions, key=lambda item: item.value))
    return RoleView(role=role, permissions=permissions)


def _default_portal_state_path() -> Path:
    configured_path = os.getenv(_PORTAL_STATE_ENV_VAR)
    if configured_path:
        return Path(configured_path).expanduser()
    return Path.cwd() / _PORTAL_STATE_DEFAULT_PATH


def _path_is_under_tmp(path: Path) -> bool:
    """Return ``True`` when ``path`` lives inside a temp directory.

    State written under ``/tmp`` (the hosted synthetic-demo default in
    ``render.yaml``) does not survive the free service spinning down, so it is
    treated as ephemeral. Both the literal path and its resolved target are
    checked so aliases such as macOS ``/tmp`` -> ``/private/tmp`` and symlinked
    state paths are classified correctly.
    """

    candidate = path.expanduser()
    if not candidate.is_absolute():
        candidate = Path.cwd() / candidate
    tmp_roots = {Path("/tmp"), Path(tempfile.gettempdir())}
    tmp_roots |= {root.resolve(strict=False) for root in tmp_roots}

    def lineage(value: Path) -> set[Path]:
        return {value, *value.parents}

    paths_to_check = {candidate}
    with suppress(OSError):
        paths_to_check.add(candidate.resolve(strict=False))
    return any(root in lineage(value) for value in paths_to_check for root in tmp_roots)


def _portal_state_is_ephemeral() -> bool:
    """Return ``True`` when portal state will not survive restarts/redeploys.

    The hosted synthetic demo points ``TPP_PORTAL_STATE_PATH`` at ``/tmp``, so
    submissions silently vanish when the free Render service spins down. The
    portal home surfaces an in-UI notice in that case. State is treated as
    durable when a Postgres backend is configured (``TPP_PORTAL_DATABASE_URL``)
    or when the configured state path lives outside a temp directory.
    """

    if os.getenv(PORTAL_DATABASE_URL_ENV):
        return False
    return _path_is_under_tmp(_default_portal_state_path())


@dataclass
class PlannerProposalStore(PortalReceiptStoreMixin):
    """In-memory proposal store for local and preview live testing."""

    plans_by_trip_id: dict[str, TripPlan] = field(default_factory=dict)
    proposals_by_execution_id: dict[str, StoredProposal] = field(default_factory=dict)
    portal_drafts_by_id: dict[str, PortalDraft] = field(default_factory=dict)
    expense_drafts_by_id: dict[str, PortalDraft] = field(default_factory=dict)
    manager_reviews: ReviewWorkflowStore = field(default_factory=ReviewWorkflowStore)
    exception_requests_by_draft_id: dict[str, list[ExceptionRequest]] = field(default_factory=dict)
    security: SecurityModel = field(default_factory=SecurityModel)
    pending_audit_events: list[audit.AuditEvent] = field(default_factory=list)
    state_path: Path | None = None
    store: PortalStateStore | None = None
    _operation_lock: threading.RLock = field(
        default_factory=threading.RLock, init=False, repr=False
    )
    _operation_depth: int = field(default=0, init=False, repr=False)
    _database_snapshot: dict[str, object] | None = field(default=None, init=False, repr=False)

    def __post_init__(self) -> None:
        if self.state_path is not None:
            self.state_path = Path(self.state_path).expanduser()
        if self.store is None and self.state_path is not None:
            self.store = resolve_portal_state_store(self.state_path)
        if self.store is not None:
            coordinator = getattr(self.store, "service_operation", None)
            with coordinator() if coordinator is not None else nullcontext():
                self._load_state()
                self._flush_pending_audit_events()

    def close(self) -> None:
        """Release the persistence backend after request processing stops."""

        if self.store is not None:
            self.store.close()

    @_serialized_store_operation
    def remember_plan(self, trip_plan: TripPlan) -> None:
        """Store the latest planner trip payload by trip identifier."""

        self.plans_by_trip_id[trip_plan.trip_id] = trip_plan.model_copy(deep=True)
        self._persist_state()

    @_serialized_store_operation
    def lookup_trip_plan(self, trip_id: str) -> TripPlan | None:
        """Return a previously stored plan by trip identifier."""

        trip_plan = self.plans_by_trip_id.get(trip_id)
        if trip_plan is None:
            return None
        return trip_plan.model_copy(deep=True)

    @_serialized_store_operation
    def record_submission(
        self,
        trip_plan: TripPlan,
        request: PlannerProposalSubmissionRequest,
        response: PlannerProposalOperationResponse,
        *,
        portal_resubmission: bool = False,
        auth_context: PlannerAuthContext | None = None,
    ) -> None:
        """Store proposal context keyed by the stable execution identifier."""

        execution_id = response.result_payload.get("execution_id")
        if not isinstance(execution_id, str):
            raise ValueError("Planner proposal response missing required string execution_id")
        if self.preserve_bound_submission(
            execution_id,
            trip_plan,
            request,
            portal_resubmission=portal_resubmission,
            auth_context=auth_context,
        ):
            return
        prior_plan = self.plans_by_trip_id.get(trip_plan.trip_id)
        prior_submission = self.proposals_by_execution_id.get(execution_id)
        prior_pending_count = len(self.pending_audit_events)
        self.plans_by_trip_id[trip_plan.trip_id] = trip_plan.model_copy(deep=True)
        self.proposals_by_execution_id[execution_id] = StoredProposal(
            trip_plan=trip_plan.model_copy(deep=True),
            request=request.model_copy(deep=True),
            response=response.model_copy(deep=True),
        )
        submission_events = (
            audit.AuditEvent(
                audit.EVENT_PROPOSAL_CREATED,
                actor_subject="planner-service",
                outcome=audit.OUTCOME_SUCCESS,
                target_kind="proposal",
                target_id=request.proposal_id,
                metadata={
                    "trip_id": trip_plan.trip_id,
                    "execution_id": execution_id,
                },
            ),
            audit.AuditEvent(
                audit.EVENT_PROPOSAL_STATUS_CHANGE,
                actor_subject="planner-service",
                outcome="submitted",
                target_kind="proposal",
                target_id=request.proposal_id,
                metadata={
                    "trip_id": trip_plan.trip_id,
                    "execution_id": execution_id,
                    "from_status": None,
                    "to_status": "submitted",
                },
            ),
        )
        try:
            self._persist_state_with_audit(*submission_events)
        except Exception:
            if prior_plan is None:
                del self.plans_by_trip_id[trip_plan.trip_id]
            else:
                self.plans_by_trip_id[trip_plan.trip_id] = prior_plan
            if prior_submission is None:
                del self.proposals_by_execution_id[execution_id]
            else:
                self.proposals_by_execution_id[execution_id] = prior_submission
            del self.pending_audit_events[prior_pending_count:]
            raise

    @_serialized_store_operation
    def lookup_submission(self, execution_id: str) -> StoredProposal | None:
        """Return a previously stored proposal submission by execution identifier."""

        stored = self.proposals_by_execution_id.get(execution_id)
        if stored is None:
            return None
        return StoredProposal(
            trip_plan=stored.trip_plan.model_copy(deep=True),
            request=stored.request.model_copy(deep=True),
            response=stored.response.model_copy(deep=True),
        )

    @_serialized_store_operation
    def save_portal_draft(
        self,
        answers: dict[str, object],
        *,
        receipt_binding: PortalReceiptBinding | None = None,
        owner: PortalDraftOwner | None = None,
    ) -> PortalDraft:
        """Persist portal answers so a review route can be revisited."""

        if len(self.portal_drafts_by_id) >= _PORTAL_MAX_DRAFTS:
            evictable = {
                key: value
                for key, value in self.portal_drafts_by_id.items()
                if value.receipt_binding is None
            }
            if not evictable:
                raise HTTPException(status_code=503, detail="Portal draft capacity is unavailable.")
            oldest_draft_id = min(
                evictable.items(),
                key=lambda item: item[1].updated_at,
            )[0]
            del self.portal_drafts_by_id[oldest_draft_id]
            self.exception_requests_by_draft_id.pop(oldest_draft_id, None)
        draft = PortalDraft(
            draft_id=uuid4().hex[:12],
            answers=dict(answers),
            updated_at=datetime.now(UTC),
            receipt_binding=receipt_binding,
            owner=owner,
        )
        self.portal_drafts_by_id[draft.draft_id] = draft
        self.security.audit_log.record(
            event_type=AuditEventType.REQUEST,
            actor=(
                owner.owner_subject
                if owner is not None
                else str(answers.get("traveler_name") or "portal-traveler")
            ),
            subject=draft.draft_id,
            outcome="draft_saved",
            metadata={"surface": "workflow-portal"},
        )
        self._persist_state()
        return draft

    @_serialized_store_operation
    def cache_portal_artifacts(
        self,
        draft_id: str,
        artifacts: dict[str, PortalArtifact],
    ) -> PortalDraft | None:
        """Persist generated portal artifacts for repeated downloads."""

        draft = self.portal_drafts_by_id.get(draft_id)
        if draft is None:
            return None
        updated = replace(
            draft,
            updated_at=datetime.now(UTC),
            cached_artifacts=dict(artifacts),
        )
        self.portal_drafts_by_id[draft_id] = updated
        self._persist_state()
        return updated

    @_serialized_store_operation
    def record_portal_submission(
        self,
        draft_id: str,
        response: PlannerProposalOperationResponse,
    ) -> PortalDraft | None:
        """Persist the latest submission result for a saved portal draft."""

        draft = self.portal_drafts_by_id.get(draft_id)
        if draft is None:
            return None
        updated = replace(
            draft,
            updated_at=datetime.now(UTC),
            submission_response=response.model_copy(deep=True),
        )
        self.portal_drafts_by_id[draft_id] = updated
        self._persist_state()
        return updated

    @_serialized_store_operation
    def lookup_portal_draft(self, draft_id: str) -> PortalDraft | None:
        """Return a previously stored portal draft by identifier."""

        draft = self.portal_drafts_by_id.get(draft_id)
        if draft is None:
            return None
        return PortalDraft(
            draft_id=draft.draft_id,
            receipt_binding=draft.receipt_binding,
            owner=draft.owner,
            answers=dict(draft.answers),
            updated_at=draft.updated_at,
            cached_artifacts=dict(draft.cached_artifacts),
            submission_response=(
                draft.submission_response.model_copy(deep=True)
                if draft.submission_response is not None
                else None
            ),
        )

    @_serialized_store_operation
    def save_expense_draft(self, answers: dict[str, object]) -> PortalDraft:
        """Persist expense portal answers so review and export can be revisited."""

        if len(self.expense_drafts_by_id) >= _PORTAL_MAX_DRAFTS:
            oldest_draft_id = min(
                self.expense_drafts_by_id.items(),
                key=lambda item: item[1].updated_at,
            )[0]
            del self.expense_drafts_by_id[oldest_draft_id]
        draft = PortalDraft(
            draft_id=uuid4().hex[:12],
            answers=dict(answers),
            updated_at=datetime.now(UTC),
        )
        self.expense_drafts_by_id[draft.draft_id] = draft
        self.security.audit_log.record(
            event_type=AuditEventType.REQUEST,
            actor=str(answers.get("traveler_name") or "expense-portal-traveler"),
            subject=draft.draft_id,
            outcome="expense_draft_saved",
            metadata={"surface": "expense-portal"},
        )
        self._persist_state()
        return draft

    @_serialized_store_operation
    def cache_expense_artifacts(
        self,
        draft_id: str,
        artifacts: dict[str, PortalArtifact],
    ) -> PortalDraft | None:
        """Persist generated expense export artifacts for repeated downloads."""

        draft = self.expense_drafts_by_id.get(draft_id)
        if draft is None:
            return None
        updated = replace(
            draft,
            updated_at=datetime.now(UTC),
            cached_artifacts=dict(artifacts),
        )
        self.expense_drafts_by_id[draft_id] = updated
        self._persist_state()
        return updated

    @_serialized_store_operation
    def lookup_expense_draft(self, draft_id: str) -> PortalDraft | None:
        """Return a previously stored expense portal draft by identifier."""

        draft = self.expense_drafts_by_id.get(draft_id)
        if draft is None:
            return None
        return PortalDraft(
            draft_id=draft.draft_id,
            answers=dict(draft.answers),
            updated_at=draft.updated_at,
            cached_artifacts=dict(draft.cached_artifacts),
            submission_response=(
                draft.submission_response.model_copy(deep=True)
                if draft.submission_response is not None
                else None
            ),
        )

    @_serialized_store_operation
    def create_manager_review(self, review: PortalReviewState) -> ReviewRequest:
        """Persist a manager review request for a submitted portal draft."""

        if (
            review.trip_plan is None
            or review.policy_snapshot is None
            or review.policy_result is None
        ):
            raise ValueError("Manager review requires a completed portal review state.")
        trip_plan = review.trip_plan.model_copy(deep=True)
        trip_plan.exception_requests = self.list_exception_requests(review.draft_id)
        manager_review = self.manager_reviews.create_or_get(
            draft_id=review.draft_id,
            trip_plan=trip_plan,
            policy_snapshot=review.policy_snapshot,
            policy_result=review.policy_result,
        )
        self.security.audit_log.record(
            event_type=AuditEventType.REVIEW,
            actor="workflow-portal",
            subject=manager_review.review_id,
            outcome="submitted_for_manager_review",
            metadata={"draft_id": review.draft_id, "trip_id": trip_plan.trip_id},
        )
        self._persist_state()
        return manager_review

    @_serialized_store_operation
    def lookup_manager_review(self, review_id: str) -> ReviewRequest | None:
        """Return a persisted manager review by identifier."""

        return self.manager_reviews.lookup(review_id)

    @_serialized_store_operation
    def lookup_manager_review_for_draft(self, draft_id: str) -> ReviewRequest | None:
        """Return the persisted manager review for a portal draft, if any."""

        return self.manager_reviews.lookup_by_draft(draft_id)

    @_serialized_store_operation
    def list_manager_reviews(self) -> list[ReviewRequest]:
        """Return the manager review queue ordered by most recent activity."""

        return self.manager_reviews.list_reviews()

    @_serialized_store_operation
    def apply_manager_review_action(
        self,
        review_id: str,
        *,
        action: ReviewAction,
        actor_id: str,
        rationale: str,
    ) -> ReviewRequest:
        """Persist a manager decision against an existing review request."""

        prior = self.manager_reviews.lookup(review_id)
        if prior is None:
            raise KeyError(f"No manager review found for '{review_id}'.")
        from_status = prior.status.value
        prior_review = self.manager_reviews._copy_review(
            self.manager_reviews.reviews_by_id[review_id]
        )
        prior_audit_event_count = len(self.security.audit_log.events)
        prior_pending_audit_count = len(self.pending_audit_events)

        try:
            updated = self.manager_reviews.apply_action(
                review_id,
                action=action,
                actor_id=actor_id,
                rationale=rationale,
            )
            self.security.audit_log.record(
                event_type=AuditEventType.REVIEW,
                actor=actor_id,
                subject=review_id,
                outcome=action.value,
                metadata={"draft_id": updated.draft_id, "status": updated.status.value},
            )

            review_event = audit.AuditEvent(
                audit.EVENT_PROPOSAL_STATUS_CHANGE,
                actor_subject=actor_id,
                outcome=updated.status.value,
                target_kind="manager_review",
                target_id=review_id,
                metadata={
                    "draft_id": updated.draft_id,
                    "action": action.value,
                    "from_status": from_status,
                    "to_status": updated.status.value,
                },
            )

            self._persist_state_with_audit(review_event)
        except Exception:
            self.manager_reviews.reviews_by_id[review_id] = prior_review
            del self.security.audit_log.events[prior_audit_event_count:]
            del self.pending_audit_events[prior_pending_audit_count:]
            raise
        return updated

    @_serialized_store_operation
    def list_exception_requests(self, draft_id: str) -> list[ExceptionRequest]:
        """Return exception requests attached to a draft."""

        # Persistence failures restore requests and audit events before returning here.
        with suppress(EscalationPersistenceError):
            self.escalate_exception_requests(draft_id)
        return [
            _copy_exception_request(item)
            for item in self.exception_requests_by_draft_id.get(draft_id, [])
        ]

    @_serialized_store_operation
    def create_exception_request(
        self,
        draft_id: str,
        exception_request: ExceptionRequest,
    ) -> list[ExceptionRequest]:
        """Attach a new exception request to a draft."""

        stored = self.exception_requests_by_draft_id.setdefault(draft_id, [])
        stored.append(_copy_exception_request(exception_request))
        self.security.audit_log.record(
            event_type=AuditEventType.EXCEPTION,
            actor=exception_request.requestor,
            subject=draft_id,
            outcome="requested",
            metadata={
                "exception_type": exception_request.type.value,
                "approval_level": (
                    exception_request.approval_level.value
                    if exception_request.approval_level is not None
                    else None
                ),
            },
        )
        self._persist_state()
        return self.list_exception_requests(draft_id)

    @_serialized_store_operation
    def lookup_exception_request(
        self,
        draft_id: str,
        *,
        exception_index: int,
    ) -> ExceptionRequest:
        """Return a copy of one exception request without deciding it.

        Raises ``KeyError`` for an unknown draft or out-of-range index, matching
        :meth:`decide_exception_request` so callers can share error handling.
        """

        requests = self.exception_requests_by_draft_id.get(draft_id)
        if requests is None or exception_index < 0 or exception_index >= len(requests):
            raise KeyError(f"No exception request {exception_index} found for draft '{draft_id}'.")
        return _copy_exception_request(requests[exception_index])

    @_serialized_store_operation
    def escalate_exception_requests(self, draft_id: str) -> None:
        """Persist overdue exception routing before review or authorization."""
        escalate_draft_exceptions(self, draft_id)

    @_serialized_store_operation
    def escalate_all_exception_requests(self) -> None:
        """Apply overdue routing for every draft and persist one snapshot write."""

        escalate_all_draft_exceptions(self)

    @_serialized_store_operation
    def decide_exception_request(
        self,
        draft_id: str,
        *,
        exception_index: int,
        auth_context: PlannerAuthContext,
        approved: bool,
        notes: str | None = None,
    ) -> ExceptionRequest:
        """Authorize and decide against live routing under one serialized operation."""

        authorize_exception_namespace(self, draft_id, auth_context)
        requests = self.exception_requests_by_draft_id.get(draft_id, [])
        snapshot = [_copy_exception_request(item) for item in requests]
        audit_count = len(self.security.audit_log.events)
        denial: HTTPException | None = None
        try:
            escalate_draft_exceptions(self, draft_id, persist=False)
            if exception_index < 0 or exception_index >= len(requests):
                raise KeyError(
                    f"No exception request {exception_index} found for draft '{draft_id}'."
                )
            target = requests[exception_index]
            target.ensure_decidable()
            try:
                level = authorize_exception_tier(
                    auth_context,
                    target,
                    security=self.security,
                    # Save routing and denial audit together below, while still locked.
                    persist_audit=lambda: None,
                    draft_id=draft_id,
                    exception_index=exception_index,
                )
            except HTTPException as exc:
                if exc.status_code != status.HTTP_403_FORBIDDEN:
                    raise
                denial = exc
            if denial is None:
                if approved:
                    target.approve(approver_id=auth_context.subject, level=level, notes=notes)
                    outcome = "approved"
                else:
                    target.reject()
                    outcome = "rejected"
                metadata: dict[str, object] = {
                    "exception_type": target.type.value,
                    "exception_index": exception_index,
                    "status": target.status.value,
                }
                if notes is not None:
                    metadata["notes"] = notes
                self.security.audit_log.record(
                    event_type=AuditEventType.EXCEPTION,
                    actor=auth_context.subject,
                    subject=draft_id,
                    outcome=outcome,
                    metadata=metadata,
                )
            # Avoid a read failure after a successful snapshot commit.
            self._persist_state(refresh=False)
        except Exception:
            requests[:] = snapshot
            del self.security.audit_log.events[audit_count:]
            raise
        if denial is not None:
            raise denial
        return _copy_exception_request(target)

    @_serialized_store_operation
    def list_exception_entries(self) -> list[DraftExceptionEntry]:
        """Return flattened exception entries ordered by newest draft activity."""

        with suppress(EscalationPersistenceError):
            self.escalate_all_exception_requests()
        entries: list[DraftExceptionEntry] = []
        for draft_id in self.exception_requests_by_draft_id:
            requests = self.exception_requests_by_draft_id[draft_id]
            draft = self.portal_drafts_by_id.get(draft_id)
            review = self.lookup_manager_review_for_draft(draft_id)
            traveler_name = None
            destination = None
            if review is not None:
                traveler_name = review.trip_plan.traveler_name
                destination = review.trip_plan.destination
            elif draft is not None:
                traveler_name = str(draft.answers.get("traveler_name") or "") or None
                destination = str(draft.answers.get("city_state") or "") or None
            for index, request in enumerate(requests):
                entries.append(
                    DraftExceptionEntry(
                        draft_id=draft_id,
                        exception_index=index,
                        review_id=review.review_id if review is not None else None,
                        traveler_name=traveler_name,
                        destination=destination,
                        request=_copy_exception_request(request),
                    )
                )
        entries.sort(
            key=lambda item: (
                item.request.requested_at,
                item.request.requestor,
                item.request.type.value,
            ),
            reverse=True,
        )
        return entries

    @_serialized_store_operation
    def list_audit_events(self) -> list[AuditLogEvent]:
        """Return the current audit log ordered by most recent first."""

        return sorted(
            self.security.audit_log.events,
            key=lambda event: event.timestamp,
            reverse=True,
        )

    def _persist_state(self, *, refresh: bool = True) -> None:
        if self.store is None:
            return
        snapshot = self._serialize_state()
        self.store.save_snapshot(snapshot, replace=True)
        self._database_snapshot = deepcopy(self.store.load_snapshot() if refresh else snapshot)

    persist_audit_events = _persist_state

    @_serialized_store_operation
    def record_artifact_download(
        self, auth_context: PlannerAuthContext, draft_id: str, artifact_name: str
    ) -> None:
        """Persist the export event before the route releases artifact bytes."""

        prior_event_count = len(self.security.audit_log.events)
        self.security.audit_log.record(
            event_type=AuditEventType.EXPORT,
            actor=auth_context.subject,
            subject=draft_id,
            outcome="artifact_downloaded",
            metadata={
                "artifact": artifact_name,
                "provider": auth_context.provider,
                "permissions": [
                    permission.value
                    for permission in sorted(auth_context.permissions, key=lambda item: item.value)
                ],
            },
        )
        try:
            # replace=True committed this exact snapshot; a second read is unnecessary
            # and must not turn an already committed download into a failed attempt.
            self._persist_state(refresh=False)
        except Exception as exc:
            del self.security.audit_log.events[prior_event_count:]
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Artifact download audit could not be persisted. Retry the download.",
            ) from exc

    def _persist_state_with_audit(self, *events: audit.AuditEvent) -> None:
        """Commit state and its audit outbox before attempting delivery."""

        store = self.store
        if store is None:
            audit.persist_outbox_with_snapshot(
                self.pending_audit_events,
                events,
                lambda: None,
            )
            return
        audit.persist_outbox_with_snapshot(
            self.pending_audit_events,
            events,
            self._persist_state,
        )

    def _flush_pending_audit_events(self) -> None:
        """Deliver committed outbox events and retain failed deliveries."""

        store = self.store
        if store is None:
            audit.flush_pending_outbox(self.pending_audit_events)
            return
        audit.flush_pending_outbox(
            self.pending_audit_events,
            self._persist_state,
        )

    def _load_state(self) -> None:
        if self.store is None:
            return
        loaded = self.store.load_snapshot()
        if loaded == self._database_snapshot:
            return
        self._database_snapshot = deepcopy(loaded)
        payload = cast(dict[str, Any], loaded or {})
        self.plans_by_trip_id = {
            trip_id: TripPlan.model_validate(serialized)
            for trip_id, serialized in payload.get("plans_by_trip_id", {}).items()
        }
        self.proposals_by_execution_id = {
            execution_id: StoredProposal(
                trip_plan=TripPlan.model_validate(serialized["trip_plan"]),
                request=PlannerProposalSubmissionRequest.model_validate(serialized["request"]),
                response=PlannerProposalOperationResponse.model_validate(serialized["response"]),
            )
            for execution_id, serialized in payload.get("proposals_by_execution_id", {}).items()
        }
        self.portal_drafts_by_id = {
            draft_id: _portal_draft_from_state(draft_id, serialized)
            for draft_id, serialized in payload.get("portal_drafts_by_id", {}).items()
        }
        self.expense_drafts_by_id = {
            draft_id: _portal_draft_from_state(draft_id, serialized)
            for draft_id, serialized in payload.get("expense_drafts_by_id", {}).items()
        }
        self.manager_reviews = ReviewWorkflowStore(
            reviews_by_id={
                review_id: ReviewRequest(
                    review_id=review_id,
                    draft_id=serialized["draft_id"],
                    trip_plan=TripPlan.model_validate(serialized["trip_plan"]),
                    policy_snapshot=PlannerPolicySnapshot.model_validate(
                        serialized["policy_snapshot"]
                    ),
                    policy_result=PolicyCheckResult.model_validate(serialized["policy_result"]),
                    status=ReviewStatus(serialized["status"]),
                    submitted_at=datetime.fromisoformat(serialized["submitted_at"]),
                    updated_at=datetime.fromisoformat(serialized["updated_at"]),
                    history=tuple(
                        ReviewHistoryEvent(
                            event_type=event_payload["event_type"],
                            actor_id=event_payload["actor_id"],
                            timestamp=datetime.fromisoformat(event_payload["timestamp"]),
                            status=ReviewStatus(event_payload["status"]),
                            rationale=event_payload.get("rationale"),
                        )
                        for event_payload in serialized.get("history", [])
                    ),
                )
                for review_id, serialized in payload.get("manager_reviews", {}).items()
            },
            review_ids_by_draft_id=dict(payload.get("review_ids_by_draft_id", {})),
        )
        self.exception_requests_by_draft_id = {
            draft_id: [ExceptionRequest.model_validate(item) for item in serialized_requests]
            for draft_id, serialized_requests in payload.get(
                "exception_requests_by_draft_id", {}
            ).items()
        }
        self.security.audit_log.events = [
            _audit_log_event_from_state(serialized)
            for serialized in payload.get("audit_events", [])
        ]
        self.pending_audit_events = [
            audit.pending_event_from_state(serialized)
            for serialized in payload.get("pending_audit_events", [])
        ]

    def _serialize_state(self) -> dict[str, object]:
        return serialize_planner_state(self, _portal_draft_to_state, _audit_log_event_to_state)


def _audit_log_event_to_state(event: AuditLogEvent) -> dict[str, object]:
    return {
        "event_type": event.event_type.value,
        "actor": event.actor,
        "subject": event.subject,
        "outcome": event.outcome,
        "metadata": dict(event.metadata),
        "timestamp": event.timestamp.isoformat(),
    }


def _audit_log_event_from_state(serialized: dict[str, Any]) -> AuditLogEvent:
    return AuditLogEvent(
        event_type=AuditEventType(serialized["event_type"]),
        actor=serialized["actor"],
        subject=serialized.get("subject"),
        outcome=serialized["outcome"],
        metadata=dict(serialized.get("metadata", {})),
        timestamp=datetime.fromisoformat(serialized["timestamp"]),
    )


def _readiness_response() -> PlannerReadinessResponse:
    config = PlannerRuntimeConfig.from_env()
    return PlannerReadinessResponse(
        status="ready" if config.is_ready else "misconfigured",
        config=config,
    )


def _submission_status_request(
    stored: StoredProposal,
    *,
    proposal_id: str,
    execution_id: str,
) -> PlannerProposalStatusRequest:
    request = stored.request
    return PlannerProposalStatusRequest(
        trip_id=request.trip_id,
        proposal_id=proposal_id,
        proposal_version=request.proposal_version,
        execution_id=execution_id,
        transport_pattern=request.transport_pattern,
        correlation_id=request.correlation_id,
    )


def _evaluation_request(
    stored: StoredProposal,
    *,
    execution_id: str,
) -> PlannerProposalEvaluationRequest:
    request = stored.request
    return PlannerProposalEvaluationRequest(
        trip_id=request.trip_id,
        proposal_id=request.proposal_id,
        proposal_version=request.proposal_version,
        execution_id=execution_id,
        correlation_id=request.correlation_id,
    )


def _normalize_portal_value(field_name: str, raw_value: str) -> object | None:
    value = raw_value.strip()
    if not value:
        return None
    if field_name in _PORTAL_BOOLEAN_FIELDS or field_name in _EXPENSE_BOOLEAN_FIELDS:
        normalized = value.casefold()
        if normalized in {"true", "yes", "on", "1"}:
            return True
        if normalized in {"false", "no", "off", "0"}:
            return False
    return value


def _portal_answers_from_encoded_body(body: bytes) -> dict[str, object]:
    answers: dict[str, object] = {}
    parsed = parse_qs(body.decode("utf-8"), keep_blank_values=False)
    for field_name in _PORTAL_FIELDS:
        values = parsed.get(field_name)
        if not values:
            continue
        normalized = _normalize_portal_value(field_name, values[-1])
        if normalized is None:
            continue
        answers[field_name] = normalized
    return answers


def _expense_answers_from_encoded_body(body: bytes) -> dict[str, object]:
    answers: dict[str, object] = {}
    parsed = parse_qs(body.decode("utf-8"), keep_blank_values=False)
    for field_name in _EXPENSE_FIELDS:
        values = parsed.get(field_name)
        if not values:
            continue
        normalized = _normalize_portal_value(field_name, values[-1])
        if normalized is None:
            continue
        answers[field_name] = normalized
    return answers


def _canonical_payload_from_answers(answers: dict[str, object]) -> dict[str, object]:
    payload: dict[str, object] = {"type": "trip"}
    for field_name in _PORTAL_CANONICAL_FIELDS:
        value = answers.get(field_name)
        if value is None:
            continue
        segments = field_name.split(".")
        current: dict[str, object] = payload
        for index, segment in enumerate(segments):
            is_last = index == len(segments) - 1
            if "[" in segment and segment.endswith("]"):
                container_name, item_index_text = segment[:-1].split("[", 1)
                item_index = int(item_index_text)
                existing = current.get(container_name)
                if not isinstance(existing, list):
                    existing = []
                    current[container_name] = existing
                while len(existing) <= item_index:
                    existing.append({})
                if is_last:
                    existing[item_index] = value
                    continue
                next_value = existing[item_index]
                if not isinstance(next_value, dict):
                    next_value = {}
                    existing[item_index] = next_value
                current = next_value
                continue
            if is_last:
                current[segment] = value
            else:
                next_value = current.get(segment)
                if not isinstance(next_value, dict):
                    next_value = {}
                    current[segment] = next_value
                current = next_value
    return payload


def _expense_export_artifacts(
    *,
    draft_id: str,
    expense_report: ExpenseReport,
    service: ExportService | None = None,
) -> dict[str, PortalArtifact]:
    service = service or ExportService()
    csv_filename, csv_content = service.to_csv([expense_report], batch_id=draft_id)
    excel_filename, excel_content = service.to_excel([expense_report], batch_id=draft_id)
    return {
        "expense-csv": PortalArtifact(
            filename=csv_filename,
            content=csv_content.encode("utf-8"),
            media_type="text/csv; charset=utf-8",
        ),
        "expense-xlsx": PortalArtifact(
            filename=excel_filename,
            content=excel_content,
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        ),
    }


@dataclass(frozen=True)
class _ExpenseLinkageResolution:
    """Resolved linkage metadata for an expense draft's `approved_request_id`."""

    kind: str
    status_value: str
    is_approved: bool
    traveler_name: str | None
    trip_id: str | None


@dataclass(frozen=True)
class _ExpenseLinkageValidation:
    """Validation result that also declares whether exports must be suppressed."""

    errors: tuple[str, ...] = ()
    blocks_export: bool = False


def _resolve_expense_linkage(
    proposal_store: PlannerProposalStore | None,
    approved_request_id: str,
) -> _ExpenseLinkageResolution | None:
    if proposal_store is None:
        return None
    manager_review = proposal_store.lookup_manager_review(approved_request_id)
    if manager_review is not None:
        return _ExpenseLinkageResolution(
            kind="manager_review",
            status_value=manager_review.status.value,
            is_approved=manager_review.status == ReviewStatus.APPROVED,
            traveler_name=manager_review.trip_plan.traveler_name,
            trip_id=manager_review.trip_plan.trip_id,
        )
    exception_requests = proposal_store.exception_requests_by_draft_id.get(approved_request_id)
    if exception_requests:
        approved = next(
            (
                request
                for request in exception_requests
                if request.status == ExceptionStatus.APPROVED
            ),
            None,
        )
        chosen = approved or exception_requests[-1]
        traveler_name: str | None = None
        trip_id: str | None = None
        portal_draft = proposal_store.lookup_portal_draft(approved_request_id)
        if portal_draft is None:
            portal_draft = proposal_store.lookup_expense_draft(approved_request_id)
        if portal_draft is not None:
            traveler_value = portal_draft.answers.get("traveler_name")
            trip_value = portal_draft.answers.get("trip_id")
            traveler_name = str(traveler_value) if traveler_value else None
            trip_id = str(trip_value) if trip_value else None
        return _ExpenseLinkageResolution(
            kind="exception_request",
            status_value=chosen.status.value,
            is_approved=chosen.status == ExceptionStatus.APPROVED,
            traveler_name=traveler_name,
            trip_id=trip_id,
        )
    return None


def _validate_expense_linkage(
    proposal_store: PlannerProposalStore | None,
    answers: dict[str, object],
) -> _ExpenseLinkageValidation:
    raw = answers.get("approved_request_id")
    if not isinstance(raw, str) or not raw.strip():
        return _ExpenseLinkageValidation()
    if proposal_store is None:
        return _ExpenseLinkageValidation()
    approved_request_id = raw.strip()
    resolution = _resolve_expense_linkage(proposal_store, approved_request_id)
    if resolution is None:
        missing_linkage_errors = (
            f"Approved request id '{approved_request_id}' was not found in the "
            "manager-review or exception-request stores.",
        )
        return _ExpenseLinkageValidation(errors=missing_linkage_errors, blocks_export=True)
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
    return _ExpenseLinkageValidation(
        errors=tuple(errors),
        blocks_export=bool(errors),
    )


def _expense_review_state(
    draft_id: str,
    answers: dict[str, object],
    *,
    proposal_store: PlannerProposalStore | None = None,
    export_service: ExportService | None = None,
) -> ExpensePortalReviewState:
    return cast(
        ExpensePortalReviewState,
        build_expense_review_state(
            draft_id,
            answers,
            proposal_store=proposal_store,
            required_fields=_EXPENSE_REQUIRED_FIELDS,
            linkage_validator=_validate_expense_linkage,
            artifact_builder=partial(_expense_export_artifacts, service=export_service),
            state_factory=ExpensePortalReviewState,
        ),
    )


def _portal_template_context(
    request: Request,
    review: PortalReviewState | None = None,
    *,
    auth_context: PlannerAuthContext | None = None,
    exceptions: list[ExceptionRequest] | None = None,
    error_message: str | None = None,
    form_action: str = "/portal/draft",
    handoff_active: bool = False,
    can_edit_draft: bool = False,
    editing_draft: bool = False,
) -> dict[str, object]:
    answers = review.answers if review is not None else {}
    viewer_permissions = (
        tuple(
            permission.value
            for permission in sorted(
                auth_context.permissions, key=lambda permission: permission.value
            )
        )
        if auth_context is not None
        else ()
    )
    return {
        "request": request,
        "answers": answers,
        "review": review,
        "auth_context": auth_context,
        "actor_permissions": (
            tuple(sorted(auth_context.permissions, key=lambda item: item.value))
            if auth_context is not None
            else ()
        ),
        "exceptions": exceptions or [],
        "exception_types": tuple(ExceptionType),
        "ground_transport_options": (
            "rideshare/taxi",
            "rental car",
            "public transit",
            "personal vehicle",
        ),
        "error_message": error_message,
        "form_action": form_action,
        "handoff_active": handoff_active,
        "can_edit_draft": can_edit_draft,
        "editing_draft": editing_draft,
        "viewer": auth_context,
        "viewer_permissions": viewer_permissions,
        "viewer_can_view": (
            auth_context.can(Permission.VIEW) if auth_context is not None else False
        ),
        "viewer_can_create": (
            auth_context.can(Permission.CREATE) if auth_context is not None else False
        ),
        "viewer_can_approve": (
            auth_context.can(Permission.APPROVE) if auth_context is not None else False
        ),
    }


def _expense_template_context(
    request: Request,
    review: ExpensePortalReviewState | None = None,
) -> dict[str, object]:
    answers = review.answers if review is not None else {}
    return {
        "request": request,
        "answers": answers,
        "review": review,
        "expense_categories": tuple(category.value for category in ExpenseCategory),
        "reimbursement_status_options": _EXPENSE_STATUS_OPTIONS,
    }


def _manager_review_queue_context(
    request: Request,
    reviews: list[ReviewRequest],
) -> dict[str, object]:
    return {
        "request": request,
        "reviews": reviews,
    }


def _manager_review_detail_context(
    request: Request,
    review: ReviewRequest,
    *,
    role_view: RoleView,
    auth_context: PlannerAuthContext,
    exceptions: list[ExceptionRequest] | None = None,
    audit_events: list[AuditLogEvent] | None = None,
    error_message: str | None = None,
) -> dict[str, object]:
    return {
        "request": request,
        "review": review,
        "role_view": role_view,
        "role_can_approve": auth_context.can(Permission.APPROVE),
        "role_can_configure": auth_context.can(Permission.CONFIGURE),
        "exceptions": exceptions or [],
        "audit_events": audit_events or [],
        "error_message": error_message,
        "review_actions": tuple(ReviewAction),
    }


def _admin_dashboard_context(
    request: Request,
    *,
    role_view: RoleView,
    auth_context: PlannerAuthContext,
    reviews: list[ReviewRequest],
    exception_entries: list[DraftExceptionEntry],
    audit_events: list[AuditLogEvent],
    runtime_config: PlannerRuntimeConfig,
) -> dict[str, object]:
    return {
        "request": request,
        "role_view": role_view,
        "actor_permissions": tuple(sorted(auth_context.permissions, key=lambda item: item.value)),
        "role_can_approve": auth_context.can(Permission.APPROVE),
        "available_roles": tuple(RoleName),
        "reviews": reviews,
        "exception_entries": exception_entries,
        "audit_events": audit_events,
        "runtime_config": runtime_config,
    }


def register_portal_routes(
    app: FastAPI, proposal_store: PlannerProposalStore, *, demo_mode: bool
) -> None:
    """Register portal entry, draft, expense, demo, and health routes."""

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/portal/demo", response_class=HTMLResponse)
    def portal_demo(request: Request) -> HTMLResponse:
        """Surface the synthetic demo reviewer token (demo mode only).

        Auth-gated routes read the ``Authorization`` header, so a non-developer
        copies the displayed token into ``Authorization: Bearer <token>`` (e.g.
        via a browser extension) to open the populated manager review queue.
        """

        if not demo_mode:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Demo mode is not enabled.",
            )
        token = demo_seed.mint_demo_reviewer_token()
        return _TEMPLATES.TemplateResponse(
            request=request,
            name="portal_demo.html",
            context={
                "token": token,
                "queue_url": request.url_for("portal_manager_review_queue"),
            },
        )

    @app.get("/portal", response_class=HTMLResponse)
    def portal_home(request: Request) -> HTMLResponse:
        return _TEMPLATES.TemplateResponse(
            request=request,
            name="portal_home.html",
            context={
                "service_ready": portal_submission_ready(_readiness_response().status == "ready"),
                "runtime_config": PlannerRuntimeConfig.from_env(),
                "state_ephemeral": _portal_state_is_ephemeral(),
            },
        )

    @app.get("/portal/expenses/new", response_class=HTMLResponse)
    def portal_expense_form(request: Request) -> HTMLResponse:
        return _TEMPLATES.TemplateResponse(
            request=request,
            name="portal_expense.html",
            context=_expense_template_context(request, None),
        )

    @app.get("/portal/draft/new", response_class=HTMLResponse)
    def portal_draft_form(request: Request) -> HTMLResponse:
        return _TEMPLATES.TemplateResponse(
            request=request,
            name="draft_entry.html",
            context=_portal_template_context(request, None),
        )

    @app.post("/portal/handoff", response_class=HTMLResponse)
    async def portal_handoff(request: Request) -> HTMLResponse:
        answers = _portal_answers_from_encoded_body(await request.body())
        review = portal_validation_state(
            answers,
            required_fields=_PORTAL_REQUIRED_FIELDS,
            canonical_payload_builder=_canonical_payload_from_answers,
        )
        response = _TEMPLATES.TemplateResponse(
            request=request,
            name="draft_entry.html",
            context=_portal_template_context(
                request,
                review,
                form_action="/portal/handoff/draft",
                handoff_active=True,
            ),
        )
        token = issue_pending_handoff_token(secret=_resolve_handoff_secret_or_503())
        _set_handoff_cookie(response, request, token)
        return response

    @app.post("/portal/handoff/draft")
    async def portal_handoff_draft(request: Request) -> Response:
        secret = _resolve_handoff_secret_or_503()
        subject = verify_handoff_token(
            request.cookies.get(HANDOFF_COOKIE_NAME),
            secret=secret,
        )
        if subject is None or not subject.startswith("pending:"):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="The trip-planner handoff session is missing or expired.",
            )
        answers = _portal_answers_from_encoded_body(await request.body())
        review = portal_validation_state(
            answers,
            required_fields=_PORTAL_REQUIRED_FIELDS,
            canonical_payload_builder=_canonical_payload_from_answers,
        )
        if review.missing_fields or review.validation_errors:
            return _TEMPLATES.TemplateResponse(
                request=request,
                name="validation_feedback.html",
                context=_portal_template_context(
                    request,
                    review,
                    form_action="/portal/handoff/draft",
                    handoff_active=True,
                ),
                status_code=status.HTTP_400_BAD_REQUEST,
            )
        draft = proposal_store.save_portal_draft(answers)
        if review.artifacts:
            proposal_store.cache_portal_artifacts(draft.draft_id, review.artifacts)
        response = RedirectResponse(
            url=request.url_for("portal_review_detail", draft_id=draft.draft_id),
            status_code=status.HTTP_303_SEE_OTHER,
        )
        _set_handoff_cookie(
            response,
            request,
            issue_handoff_token(draft.draft_id, secret=secret),
        )
        return response

    @app.post("/portal/draft")
    async def portal_draft_review(
        request: Request,
        authorization: str | None = Header(default=None),
    ) -> Response:
        owner: PortalDraftOwner | None = None
        if authorization is not None:
            auth_context = _authorize_request(
                authorization,
                required_permission=Permission.CREATE,
                route=_route_identifier(request),
            )
            owner = draft_owner_for(auth_context)
        answers = _portal_answers_from_encoded_body(await request.body())
        review = portal_validation_state(
            answers,
            required_fields=_PORTAL_REQUIRED_FIELDS,
            canonical_payload_builder=_canonical_payload_from_answers,
        )
        if review.missing_fields or review.validation_errors:
            return _TEMPLATES.TemplateResponse(
                request=request,
                name="validation_feedback.html",
                context=_portal_template_context(request, review, exceptions=[]),
                status_code=status.HTTP_400_BAD_REQUEST,
            )
        # Resolve signing configuration before persistence for unauthenticated direct drafts
        # so their creator can still reach the review page through the view-only capability.
        secret: str | None = None
        try:
            secret = resolve_handoff_signing_secret()
        except ValueError:
            if owner is None:
                context = _portal_template_context(request, review)
                context["session_error"] = (
                    "Review sessions are temporarily unavailable. Your draft has not been saved. "
                    "Your details are still in this form; try saving again shortly."
                )
                return _TEMPLATES.TemplateResponse(
                    request=request,
                    name="draft_entry.html",
                    context=context,
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                )
        draft = proposal_store.save_portal_draft(answers, owner=owner)
        if review.artifacts:
            proposal_store.cache_portal_artifacts(draft.draft_id, review.artifacts)
        response = RedirectResponse(
            url=request.url_for("portal_review_detail", draft_id=draft.draft_id),
            status_code=status.HTTP_303_SEE_OTHER,
        )
        if secret is not None:
            _set_handoff_cookie(
                response,
                request,
                issue_handoff_token(draft.draft_id, secret=secret),
            )
        return response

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
        auth_context = _authorize_request(
            authorization,
            required_permission=Permission.CREATE,
            route=_route_identifier(request),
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
        review = portal_review_state_for_persisted_draft(
            draft,
            proposal_store,
            required_fields=_PORTAL_REQUIRED_FIELDS,
            canonical_payload_builder=_canonical_payload_from_answers,
            generate_artifacts=False,
            manager_review=manager_review,
        )
        response = _TEMPLATES.TemplateResponse(
            request=request,
            name="draft_entry.html",
            context=_portal_template_context(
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
        auth_context = _authorize_request(
            authorization,
            required_permission=Permission.CREATE,
            route=_route_identifier(request),
        )
        if auth_context.auth_mode == PlannerAuthMode.STATIC_TOKEN:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="An individual traveler identity is required.",
            )
        # Reject unauthorized, receipt-bound, ownerless, or non-CHANGES_REQUESTED callers
        # before form validation so denied callers cannot probe or bypass state guards.
        proposal_store.authorize_editable_portal_draft(
            draft_id,
            auth_context=auth_context,
        )
        answers = _portal_answers_from_encoded_body(await request.body())
        review = portal_validation_state(
            answers,
            required_fields=_PORTAL_REQUIRED_FIELDS,
            canonical_payload_builder=_canonical_payload_from_answers,
        )
        if (
            not review.missing_fields
            and not review.validation_errors
            and review.canonical_plan is not None
        ):
            try:
                _apply_policy_answers(
                    canonical_trip_plan_to_model(review.canonical_plan),
                    answers,
                )
            except ValidationError as exc:
                review = replace(review, validation_errors=_review_validation_errors(exc))
        if review.missing_fields or review.validation_errors:
            response = _TEMPLATES.TemplateResponse(
                request=request,
                name="validation_feedback.html",
                context=_portal_template_context(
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
            answers,
            auth_context=auth_context,
        )
        redirect = RedirectResponse(
            url=request.url_for("portal_review_detail", draft_id=draft_id),
            status_code=status.HTTP_303_SEE_OTHER,
        )
        redirect.headers["Cache-Control"] = "no-store"
        return redirect

    @app.post("/portal/expenses/review")
    async def portal_expense_review(
        request: Request,
        authorization: str | None = Header(default=None),
    ) -> Response:
        _authorize_request(
            authorization,
            required_permission=Permission.CREATE,
            route=_route_identifier(request),
        )
        answers = _expense_answers_from_encoded_body(await request.body())
        review = _expense_review_state(
            "preview",
            answers,
            proposal_store=proposal_store,
            export_service=request.app.state.expense_export_service,
        )
        if review.missing_fields or review.validation_errors:
            return _TEMPLATES.TemplateResponse(
                request=request,
                name="portal_expense.html",
                context=_expense_template_context(request, review),
                status_code=status.HTTP_400_BAD_REQUEST,
            )
        draft = proposal_store.save_expense_draft(answers)
        persisted_review = _expense_review_state(
            draft.draft_id,
            answers,
            proposal_store=proposal_store,
            export_service=request.app.state.expense_export_service,
        )
        if persisted_review.artifacts:
            proposal_store.cache_expense_artifacts(draft.draft_id, persisted_review.artifacts)
        return RedirectResponse(
            url=request.url_for("portal_expense_detail", draft_id=draft.draft_id),
            status_code=status.HTTP_303_SEE_OTHER,
        )


def register_review_routes(app: FastAPI, proposal_store: PlannerProposalStore) -> None:
    """Register reviewer-facing portal review, submit, and exception routes."""

    @app.get(
        "/portal/review/{draft_id}",
        response_class=HTMLResponse,
        name="portal_review_detail",
    )
    def portal_review_detail(
        request: Request,
        draft_id: str,
        authorization: str | None = Header(default=None),
    ) -> HTMLResponse:
        auth_context = _authorize_portal_view(
            request,
            authorization,
            draft_id=draft_id,
        )
        draft = proposal_store.lookup_portal_draft(draft_id)
        if draft is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"No portal draft found for '{draft_id}'.",
            )
        review = portal_review_state_for_persisted_draft(
            draft,
            proposal_store,
            required_fields=_PORTAL_REQUIRED_FIELDS,
            canonical_payload_builder=_canonical_payload_from_answers,
        )
        if review.artifacts and not draft.cached_artifacts:
            proposal_store.cache_portal_artifacts(draft.draft_id, review.artifacts)
        return _TEMPLATES.TemplateResponse(
            request=request,
            name="review_summary.html",
            context=_portal_template_context(
                request,
                review,
                auth_context=auth_context,
                exceptions=proposal_store.list_exception_requests(draft_id),
                can_edit_draft=can_edit_portal_draft(draft, review.manager_review, auth_context),
            ),
        )

    @app.get(
        "/portal/expenses/{draft_id}",
        response_class=HTMLResponse,
        name="portal_expense_detail",
    )
    def portal_expense_detail(
        request: Request,
        draft_id: str,
        authorization: str | None = Header(default=None),
    ) -> HTMLResponse:
        _authorize_request(
            authorization,
            required_permission=Permission.VIEW,
            route=_route_identifier(request),
        )
        draft = proposal_store.lookup_expense_draft(draft_id)
        if draft is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"No expense portal draft found for '{draft_id}'.",
            )
        review = _expense_review_state(
            draft.draft_id,
            draft.answers,
            proposal_store=proposal_store,
            export_service=request.app.state.expense_export_service,
        )
        if review.artifacts and not draft.cached_artifacts:
            proposal_store.cache_expense_artifacts(draft.draft_id, review.artifacts)
        return _TEMPLATES.TemplateResponse(
            request=request,
            name="portal_expense.html",
            context=_expense_template_context(request, review),
        )

    @app.post("/portal/review/{draft_id}/exceptions")
    async def portal_submit_exception_request(
        request: Request,
        draft_id: str,
    ) -> Response:
        auth_context = _authorize_request(
            request.headers.get("Authorization"),
            required_permission=Permission.CREATE,
            route=_route_identifier(request),
        )
        draft = proposal_store.lookup_portal_draft(draft_id)
        if draft is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"No portal draft found for '{draft_id}'.",
            )
        authorize_draft_owner(draft, auth_context)
        parsed = parse_qs(
            (await request.body()).decode("utf-8"),
            keep_blank_values=True,
        )
        try:
            exception_type = ExceptionType(parsed.get("exception_type", [""])[-1].strip())
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Select a valid exception type.",
            ) from exc

        supporting_doc = parsed.get("supporting_doc", [""])[-1].strip()
        amount_text = parsed.get("amount", [""])[-1].strip()
        review = portal_review_state_for_persisted_draft(
            draft,
            proposal_store,
            required_fields=_PORTAL_REQUIRED_FIELDS,
            canonical_payload_builder=_canonical_payload_from_answers,
        )
        if review.artifacts and not draft.cached_artifacts:
            proposal_store.cache_portal_artifacts(draft.draft_id, review.artifacts)
        try:
            parsed_amount = Decimal(amount_text) if amount_text else None
        except InvalidOperation:
            return _TEMPLATES.TemplateResponse(
                request=request,
                name="review_summary.html",
                context=_portal_template_context(
                    request,
                    review,
                    exceptions=proposal_store.list_exception_requests(draft_id),
                    error_message="Amount must be a valid non-negative decimal value.",
                ),
                status_code=status.HTTP_400_BAD_REQUEST,
            )
        try:
            exception_request = ExceptionRequest(
                type=exception_type,
                justification=parsed.get("justification", [""])[-1].strip(),
                requestor=auth_context.subject,
                amount=parsed_amount,
                supporting_docs=[supporting_doc] if supporting_doc else [],
            )
        except ValidationError as exc:
            messages = "; ".join(error["msg"] for error in exc.errors() if error.get("msg"))
            return _TEMPLATES.TemplateResponse(
                request=request,
                name="review_summary.html",
                context=_portal_template_context(
                    request,
                    review,
                    exceptions=proposal_store.list_exception_requests(draft_id),
                    error_message=messages or "Provide a valid exception request.",
                ),
                status_code=status.HTTP_400_BAD_REQUEST,
            )
        proposal_store.create_exception_request(draft_id, exception_request)
        return RedirectResponse(
            url=request.url_for("portal_review_detail", draft_id=draft_id),
            status_code=status.HTTP_303_SEE_OTHER,
        )


def register_manager_routes(app: FastAPI, proposal_store: PlannerProposalStore) -> None:
    """Register manager queue, review detail, and decision routes."""

    @app.get("/portal/manager/reviews", response_class=HTMLResponse)
    def portal_manager_review_queue(
        request: Request,
        authorization: str | None = Header(default=None),
    ) -> HTMLResponse:
        auth_context = _authorize_request(
            authorization,
            required_permission=Permission.VIEW,
            route=_route_identifier(request),
        )
        return _TEMPLATES.TemplateResponse(
            request=request,
            name="manager_review_queue.html",
            context=_manager_review_queue_context(
                request,
                [
                    review
                    for review in proposal_store.list_manager_reviews()
                    if review_visible(proposal_store, review, auth_context)
                ],
            ),
        )

    @app.get(
        "/portal/manager/reviews/{review_id}",
        response_class=HTMLResponse,
        name="portal_manager_review_detail",
    )
    def portal_manager_review_detail(
        request: Request,
        review_id: str,
        authorization: str | None = Header(default=None),
        actor_role: str | None = Query(default=RoleName.TRAVELER.value),
    ) -> HTMLResponse:
        auth_context = _authorize_request(
            authorization,
            required_permission=Permission.VIEW,
            route=_route_identifier(request),
        )
        role_view = _resolve_role_view(actor_role)
        review = proposal_store.lookup_manager_review(review_id)
        if review is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"No manager review found for '{review_id}'.",
            )
        if not review_visible(proposal_store, review, auth_context):
            raise HTTPException(status_code=404, detail="Portal receipt not found.")
        return _TEMPLATES.TemplateResponse(
            request=request,
            name="manager_review_detail.html",
            context=_manager_review_detail_context(
                request,
                review,
                role_view=role_view,
                auth_context=auth_context,
                exceptions=proposal_store.list_exception_requests(review.draft_id),
                audit_events=[
                    event
                    for event in proposal_store.list_audit_events()
                    if event.subject in {review.review_id, review.draft_id}
                ],
            ),
        )

    @app.post("/portal/manager/reviews/{review_id}/decision")
    async def portal_manager_review_decision(
        request: Request,
        review_id: str,
        authorization: str | None = Header(default=None),
        actor_role: str | None = Query(default=RoleName.TRAVELER.value),
    ) -> Response:
        auth_context = _authorize_request(
            authorization,
            required_permission=Permission.APPROVE,
            route=_route_identifier(request),
        )
        role_view = _resolve_role_view(actor_role)
        parsed = parse_qs((await request.body()).decode("utf-8"), keep_blank_values=True)
        action_name = parsed.get("action", [""])[-1].strip()
        actor_id = auth_context.subject
        rationale = parsed.get("rationale", [""])[-1].strip()

        review = proposal_store.lookup_manager_review(review_id)
        if review is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"No manager review found for '{review_id}'.",
            )
        if not review_visible(proposal_store, review, auth_context):
            raise HTTPException(status_code=404, detail="Portal receipt not found.")
        try:
            action = ReviewAction(action_name)
            proposal_store.apply_manager_review_action(
                review_id,
                action=action,
                actor_id=actor_id,
                rationale=rationale,
            )
        except ValueError as exc:
            refreshed = proposal_store.lookup_manager_review(review_id) or review
            return _TEMPLATES.TemplateResponse(
                request=request,
                name="manager_review_detail.html",
                context=_manager_review_detail_context(
                    request,
                    refreshed,
                    role_view=role_view,
                    auth_context=auth_context,
                    exceptions=proposal_store.list_exception_requests(refreshed.draft_id),
                    audit_events=[
                        event
                        for event in proposal_store.list_audit_events()
                        if event.subject in {refreshed.review_id, refreshed.draft_id}
                    ],
                    error_message=str(exc),
                ),
                status_code=review_action_error_status_code(exc),
            )
        return RedirectResponse(
            url=request.url_for("portal_manager_review_detail", review_id=review_id),
            status_code=status.HTTP_303_SEE_OTHER,
        )


def register_admin_routes(app: FastAPI, proposal_store: PlannerProposalStore) -> None:
    """Register admin exception decision and dashboard routes."""

    @app.post("/portal/admin/exceptions/{draft_id}/{exception_index}/decision")
    async def portal_exception_decision(
        request: Request,
        draft_id: str,
        exception_index: int,
        authorization: str | None = Header(default=None),
        actor_role: str | None = Query(default=RoleName.TRAVELER.value),
    ) -> RedirectResponse:
        auth_context = _authorize_request(
            authorization,
            required_permission=Permission.APPROVE,
            route=_route_identifier(request),
        )
        parsed = parse_qs(
            (await request.body()).decode("utf-8"),
            keep_blank_values=True,
        )
        decide_portal_exception(
            proposal_store,
            draft_id,
            exception_index=exception_index,
            auth_context=auth_context,
            approved=parsed.get("decision", ["reject"])[-1].strip() == "approve",
            notes=parsed.get("notes", [""])[-1].strip() or None,
        )
        review = proposal_store.lookup_manager_review_for_draft(draft_id)
        resolved_role = _resolve_role_view(actor_role).role.value
        if review is not None:
            return RedirectResponse(
                url=str(request.url_for("portal_manager_review_detail", review_id=review.review_id))
                + f"?actor_role={resolved_role}",
                status_code=status.HTTP_303_SEE_OTHER,
            )
        return RedirectResponse(
            url=str(request.url_for("portal_admin_dashboard")) + f"?actor_role={resolved_role}",
            status_code=status.HTTP_303_SEE_OTHER,
        )

    @app.get(
        "/portal/admin",
        response_class=HTMLResponse,
        name="portal_admin_dashboard",
    )
    def portal_admin_dashboard(
        request: Request,
        authorization: str | None = Header(default=None),
        actor_role: str | None = Query(default=RoleName.FINANCE_ADMIN.value),
    ) -> HTMLResponse:
        auth_context = _authorize_request(
            authorization,
            required_permission=Permission.CONFIGURE,
            route=_route_identifier(request),
        )
        role_view = _resolve_role_view(actor_role)
        return _TEMPLATES.TemplateResponse(
            request=request,
            name="portal_admin.html",
            context=_admin_dashboard_context(
                request,
                role_view=role_view,
                auth_context=auth_context,
                reviews=proposal_store.list_manager_reviews(),
                exception_entries=proposal_store.list_exception_entries(),
                audit_events=proposal_store.list_audit_events(),
                runtime_config=PlannerRuntimeConfig.from_env(),
            ),
        )


def register_artifact_routes(app: FastAPI, proposal_store: PlannerProposalStore) -> None:
    """Register portal and expense artifact download routes."""

    @app.get("/portal/review/{draft_id}/artifacts/{artifact_name}")
    def portal_artifact(
        request: Request,
        draft_id: str,
        artifact_name: str,
        authorization: str | None = Header(default=None),
    ) -> Response:
        auth_context = _authorize_portal_view(
            request,
            authorization,
            draft_id=draft_id,
        )
        draft = proposal_store.lookup_portal_draft(draft_id)
        if draft is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"No portal draft found for '{draft_id}'.",
            )
        review = portal_review_state_for_persisted_draft(
            draft,
            proposal_store,
            required_fields=_PORTAL_REQUIRED_FIELDS,
            canonical_payload_builder=_canonical_payload_from_answers,
            generate_artifacts=not bool(draft.cached_artifacts),
        )
        if review.validation_errors:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT, detail=review.validation_errors
            )
        if review.policy_blocking_codes:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail={
                    "message": "Artifact download blocked by policy verdict.",
                    "blocking_codes": review.policy_blocking_codes,
                },
            )
        artifacts = draft.cached_artifacts
        if not artifacts:
            artifacts = review.artifacts
            if artifacts:
                proposal_store.cache_portal_artifacts(draft.draft_id, artifacts)
        artifact = artifacts.get(artifact_name)
        if artifact is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"No artifact named '{artifact_name}' for draft '{draft_id}'.",
            )
        proposal_store.record_artifact_download(auth_context, draft_id, artifact_name)
        return Response(
            content=artifact.content,
            media_type=artifact.media_type,
            headers={"Content-Disposition": f'attachment; filename="{artifact.filename}"'},
        )

    @app.get("/portal/expenses/{draft_id}/artifacts/{artifact_name}")
    def portal_expense_artifact(
        request: Request,
        draft_id: str,
        artifact_name: str,
        authorization: str | None = Header(default=None),
    ) -> Response:
        auth_context = _authorize_request(
            authorization,
            required_permission=Permission.EXPORT,
            route=_route_identifier(request),
        )
        draft = proposal_store.lookup_expense_draft(draft_id)
        if draft is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"No expense portal draft found for '{draft_id}'.",
            )
        linkage_validation = _validate_expense_linkage(proposal_store, draft.answers)
        if linkage_validation.blocks_export:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Expense export is blocked: " + "; ".join(linkage_validation.errors),
            )
        review = _expense_review_state(
            draft.draft_id,
            draft.answers,
            proposal_store=proposal_store,
            export_service=request.app.state.expense_export_service,
        )
        if review.validation_errors:
            raise HTTPException(status_code=400, detail="; ".join(review.validation_errors))
        artifacts = review.artifacts
        artifact = artifacts.get(artifact_name)
        if artifact is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"No artifact named '{artifact_name}' for expense draft '{draft_id}'.",
            )
        proposal_store.record_artifact_download(auth_context, draft_id, artifact_name)
        return Response(
            content=artifact.content,
            media_type=artifact.media_type,
            headers={"Content-Disposition": f'attachment; filename="{artifact.filename}"'},
        )


def create_app(
    store: PlannerProposalStore | None = None,
    *,
    export_service: ExportService | None = None,
) -> FastAPI:
    """Create the planner-facing ASGI application."""

    audit.install_store_from_env()
    proposal_store = store or PlannerProposalStore(state_path=_default_portal_state_path())

    app = FastAPI(
        lifespan=portal_store_lifespan(proposal_store),
        title="Travel Plan Permission Planner Service",
        version="0.1.0",
        summary="Thin HTTP adapter over the planner-facing policy API builders.",
    )
    app.state.proposal_store = proposal_store

    receipt_mode = os.environ.get("TPP_RECEIPT_MODE")
    receipt_root = os.environ.get("TPP_RECEIPT_ROOT")
    delivery = (
        ReceiptDelivery(receipt_mode, root=Path(receipt_root) if receipt_root else None)
        if receipt_mode
        else None
    )
    app.state.expense_export_service = export_service or ExportService(receipt_delivery=delivery)
    demo_mode = demo_seed.demo_mode_enabled()
    if demo_mode:
        try:
            seeded = demo_seed.seed_demo_data(proposal_store)
            logger.info(
                "TPP_DEMO_MODE: seeded %d synthetic manager review(s) from fixtures.",
                seeded,
            )
        except demo_seed.DemoSeedError:
            logger.exception("TPP_DEMO_MODE enabled but synthetic demo seeding failed.")

    register_portal_routes(app, proposal_store, demo_mode=demo_mode)
    register_review_routes(app, proposal_store)
    register_portal_submission_route(app, proposal_store)
    register_manager_routes(app, proposal_store)
    register_admin_routes(app, proposal_store)
    register_artifact_routes(app, proposal_store)
    register_planner_api_routes(app, proposal_store)
    register_portal_receipt_routes(app, proposal_store)
    return app


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="tpp-planner-service",
        description="Run the planner-facing Travel Plan Permission HTTP service.",
    )
    parser.add_argument("--host", default="127.0.0.1", help="Host interface to bind.")
    parser.add_argument(
        "--port",
        type=int,
        default=8000,
        help="TCP port for the local planner-facing service.",
    )
    parser.add_argument(
        "--reload",
        action="store_true",
        help="Enable uvicorn auto-reload for local development.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """Run the planner-facing HTTP service."""

    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        PlannerRuntimeConfig.from_env().ensure_valid()
    except PlannerRuntimeConfigError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    uvicorn.run(
        "travel_plan_permission.http_service:create_app",
        factory=True,
        host=args.host,
        port=args.port,
        reload=args.reload,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
