"""Shared portal validation and review-state builders.

Review transitions that mutate persisted manager-review state and emit durable
audit events are committed atomically by :class:`http_service.PlannerProposalStore`
via ``_persist_state_with_audit``; this module only computes derived portal
review context and does not write audit rows directly.

Blocking policy issues prevent workbook artifact generation and downloads.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import TYPE_CHECKING, Any

from pydantic import ValidationError

from .canonical import CanonicalTripPlan, canonical_trip_plan_to_model
from .models import ExceptionRequest, TripPlan
from .planner_status import blocking_codes
from .policy_api import (
    PlannerPolicySnapshot,
    PlannerPolicySnapshotRequest,
    PlannerProposalOperationResponse,
    check_trip_plan,
    get_policy_snapshot,
    render_travel_spreadsheet_bytes,
)
from .prompt_flow import build_output_bundle, generate_questions, required_field_gaps

if TYPE_CHECKING:
    from .review_workflow import ReviewRequest


_PORTAL_FARE_FIELD_PAIRS: tuple[tuple[str, str], ...] = (
    ("flight_pref_outbound.roundtrip_cost", "selected_fare"),
    ("lowest_cost_roundtrip", "lowest_fare"),
)


def _is_provided_portal_fare(value: object) -> bool:
    """Return False only for an absent or blank fare entry; invalid values count as provided."""

    if value is None:
        return False
    return not (isinstance(value, str) and not value.strip())


def _portal_unquantized_decimal(value: object) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, Decimal):
        raw = value
    elif isinstance(value, int | float):
        raw = Decimal(str(value))
    elif isinstance(value, str):
        raw = None
    else:
        return None
    try:
        amount = raw if raw is not None else Decimal(str(value).strip())
        if not amount.is_finite():
            return None
        return amount
    except (InvalidOperation, ValueError):
        return None


def _portal_decimal_answer(value: object) -> Decimal | None:
    amount = _portal_unquantized_decimal(value)
    if amount is None:
        return None
    try:
        return amount.quantize(Decimal("0.01"))
    except InvalidOperation:
        return None


def _reconcile_portal_fare_posted_fields(
    answers: dict[str, object],
    posted_fields: set[str],
) -> dict[str, object]:
    """Drop stale mirrored fare keys when the form posted only one side of a pair."""

    reconciled = dict(answers)
    for itinerary_field, policy_field in _PORTAL_FARE_FIELD_PAIRS:
        itinerary_posted = itinerary_field in posted_fields
        policy_posted = policy_field in posted_fields
        if itinerary_posted and not policy_posted:
            reconciled.pop(policy_field, None)
        elif policy_posted and not itinerary_posted:
            reconciled.pop(itinerary_field, None)
    return reconciled


def _align_portal_fare_answers(answers: dict[str, object]) -> dict[str, object]:
    """Mirror a single fare entry across itinerary and policy-readiness answer keys."""

    aligned = dict(answers)
    for itinerary_field, policy_field in _PORTAL_FARE_FIELD_PAIRS:
        itinerary_amount = _portal_decimal_answer(aligned.get(itinerary_field))
        policy_amount = _portal_decimal_answer(aligned.get(policy_field))
        if (
            itinerary_amount is not None
            and policy_amount is None
            and not _is_provided_portal_fare(aligned.get(policy_field))
        ):
            aligned[policy_field] = aligned[itinerary_field]
        elif (
            policy_amount is not None
            and itinerary_amount is None
            and not _is_provided_portal_fare(aligned.get(itinerary_field))
        ):
            aligned[itinerary_field] = aligned[policy_field]
    return aligned


def _normalize_portal_fare_answers(answers: dict[str, object]) -> dict[str, object]:
    """Rewrite parsed portal fare fields to cent precision for downstream consumers."""

    normalized = dict(answers)
    for fare_field in (field for pair in _PORTAL_FARE_FIELD_PAIRS for field in pair):
        fare_value = normalized.get(fare_field)
        amount = _portal_decimal_answer(fare_value)
        raw_amount = _portal_unquantized_decimal(fare_value)
        if amount is not None and raw_amount is not None and raw_amount >= 0:
            normalized[fare_field] = format(amount, "f")
    return normalized


def _portal_fare_field_conflicts(answers: dict[str, object]) -> list[str]:
    """Flag invalid provided fares and disagreeing itinerary vs policy fares."""

    errors: list[str] = []
    for fare_field in (field for pair in _PORTAL_FARE_FIELD_PAIRS for field in pair):
        fare_value = answers.get(fare_field)
        if _is_provided_portal_fare(fare_value) and _portal_decimal_answer(fare_value) is None:
            errors.append(f"Invalid fare value for {fare_field}.")
    for itinerary_field, policy_field in _PORTAL_FARE_FIELD_PAIRS:
        itinerary_amount = _portal_decimal_answer(answers.get(itinerary_field))
        policy_amount = _portal_decimal_answer(answers.get(policy_field))
        if (
            itinerary_amount is not None
            and policy_amount is not None
            and itinerary_amount != policy_amount
        ):
            errors.append(
                f"Conflicting fare fields: {itinerary_field} is {itinerary_amount} "
                f"but {policy_field} is {policy_amount}."
            )
    return errors


_POLICY_ANSWER_FIELDS: tuple[str, ...] = (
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


def _apply_policy_answers(plan: TripPlan, answers: dict[str, object]) -> TripPlan:
    """Merge portal-only policy fields into the canonical internal plan."""

    payload = plan.model_dump()
    payload.update(
        {
            field_name: answers[field_name]
            for field_name in _POLICY_ANSWER_FIELDS
            if answers.get(field_name) is not None
        }
    )
    return TripPlan.model_validate(payload)


@dataclass(frozen=True)
class PortalArtifact:
    """Generated portal artifact metadata and payload."""

    filename: str
    content: bytes
    media_type: str


@dataclass(frozen=True)
class PortalReviewState:
    """Computed portal review context derived from a draft."""

    draft_id: str
    answers: dict[str, object]
    missing_fields: list[str]
    next_questions: list[dict[str, object]]
    validation_errors: list[str]
    canonical_payload: dict[str, object] | None
    canonical_plan: CanonicalTripPlan | None
    trip_plan: TripPlan | None
    policy_snapshot: PlannerPolicySnapshot | None
    policy_result: Any | None
    policy_blocking_codes: list[str]
    artifacts: dict[str, PortalArtifact]
    submission_response: PlannerProposalOperationResponse | None = None
    manager_review: ReviewRequest | None = None
    lodging_nights_notice: str | None = None


def _format_nights(count: int) -> str:
    return f"{count} night" if count == 1 else f"{count} nights"


def _lodging_nights_mismatch_notice(canonical_plan: CanonicalTripPlan | None) -> str | None:
    if (
        canonical_plan is None
        or canonical_plan.hotel is None
        or canonical_plan.hotel.nights is None
    ):
        return None
    date_span_nights = (canonical_plan.return_date - canonical_plan.depart_date).days
    entered_nights = canonical_plan.hotel.nights
    if entered_nights == date_span_nights:
        return None
    message = (
        f"Lodging nights mismatch: you entered {_format_nights(entered_nights)} "
        f"(hotel.nights={entered_nights}), but the trip date span "
        f"({canonical_plan.depart_date.isoformat()} to {canonical_plan.return_date.isoformat()}) "
        f"is {_format_nights(date_span_nights)}. The organizational itinerary workbook calculates "
        f"lodging for the full date span ({_format_nights(date_span_nights)}, "
        "return_date - depart_date) rather than the entered hotel.nights."
    )
    if canonical_plan.hotel.nightly_rate is not None:
        nightly_rate = canonical_plan.hotel.nightly_rate
        entered_total = nightly_rate * Decimal(entered_nights)
        workbook_total = nightly_rate * Decimal(date_span_nights)
        return (
            f"{message} At ${nightly_rate:,.2f}/night, the workbook calculates "
            f"${workbook_total:,.2f} ({_format_nights(date_span_nights)}), whereas portal "
            f"estimated_cost and BUD-001 budget validation use your entered "
            f"{_format_nights(entered_nights)} (${entered_total:,.2f})."
        )
    return (
        f"{message} If a nightly rate is added, portal estimated_cost and BUD-001 budget "
        f"validation use the entered {_format_nights(entered_nights)}, while the workbook "
        f"calculates lodging from the {_format_nights(date_span_nights)} date span."
    )


def _review_validation_errors(exc: ValidationError) -> list[str]:
    errors: list[str] = []
    for error in exc.errors():
        location = ".".join(str(part) for part in error["loc"])
        errors.append(f"{location}: {error['msg']}")
    return errors


def _portal_artifacts(
    *,
    canonical: CanonicalTripPlan,
    plan: TripPlan,
    answers: dict[str, object],
) -> dict[str, PortalArtifact]:
    itinerary_excel = render_travel_spreadsheet_bytes(plan, canonical_plan=canonical)
    bundle = build_output_bundle(itinerary_excel=itinerary_excel, answers=answers)
    itinerary_payload = bundle["itinerary_excel"]
    summary_payload = bundle["summary_pdf"]
    if not isinstance(itinerary_payload, dict):
        raise RuntimeError("itinerary_excel bundle payload must be a mapping")
    if not isinstance(summary_payload, dict):
        raise RuntimeError("summary_pdf bundle payload must be a mapping")
    return {
        "itinerary": PortalArtifact(
            filename=str(itinerary_payload["filename"]),
            content=itinerary_excel,
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        ),
        "summary": PortalArtifact(
            filename=str(summary_payload["filename"]),
            content=bytes(summary_payload["content"]),
            media_type=str(summary_payload["mime_type"]),
        ),
    }


def portal_validation_state(
    answers: dict[str, object],
    *,
    required_fields: tuple[str, ...],
    canonical_payload_builder: Callable[[dict[str, object]], dict[str, object]],
) -> PortalReviewState:
    answers = _normalize_portal_fare_answers(_align_portal_fare_answers(answers))
    missing_fields = required_field_gaps(answers, required_fields=required_fields)
    next_questions: list[dict[str, object]] = [
        {
            "prompt": question.prompt,
            "fields": ", ".join(question.fields),
            "kind": question.kind,
        }
        for question in generate_questions(answers, max_questions=4)
    ]
    validation_errors: list[str] = _portal_fare_field_conflicts(answers)
    canonical_payload: dict[str, object] | None = None
    canonical_plan: CanonicalTripPlan | None = None

    if not missing_fields and not validation_errors:
        canonical_payload = canonical_payload_builder(answers)
        try:
            canonical_plan = CanonicalTripPlan.model_validate(canonical_payload)
        except ValidationError as exc:
            validation_errors = _review_validation_errors(exc)

    return PortalReviewState(
        draft_id="",
        answers=answers,
        missing_fields=missing_fields,
        next_questions=next_questions,
        validation_errors=validation_errors,
        canonical_payload=canonical_payload,
        canonical_plan=canonical_plan,
        trip_plan=None,
        policy_snapshot=None,
        policy_result=None,
        policy_blocking_codes=[],
        artifacts={},
    )


def portal_review_state(
    draft_id: str,
    answers: dict[str, object],
    *,
    required_fields: tuple[str, ...],
    canonical_payload_builder: Callable[[dict[str, object]], dict[str, object]],
    generate_artifacts: bool = True,
    submission_response: PlannerProposalOperationResponse | None = None,
    manager_review: ReviewRequest | None = None,
    exception_requests: list[ExceptionRequest] | None = None,
) -> PortalReviewState:
    validation_state = portal_validation_state(
        answers,
        required_fields=required_fields,
        canonical_payload_builder=canonical_payload_builder,
    )
    answers = validation_state.answers
    missing_fields = validation_state.missing_fields
    next_questions = validation_state.next_questions
    validation_errors = validation_state.validation_errors
    canonical_payload = validation_state.canonical_payload
    canonical_plan = validation_state.canonical_plan
    trip_plan: TripPlan | None = None
    policy_snapshot: PlannerPolicySnapshot | None = None
    policy_result: Any | None = None
    policy_blocking_codes: list[str] = []
    artifacts: dict[str, PortalArtifact] = {}
    lodging_nights_notice = _lodging_nights_mismatch_notice(canonical_plan)

    linked_trip_ids: set[str] = set()
    if manager_review is not None:
        linked_trip_ids.add(manager_review.trip_plan.trip_id)
    if submission_response is not None:
        response_trip_id = submission_response.result_payload.get("trip_id")
        if isinstance(response_trip_id, str):
            linked_trip_ids.add(response_trip_id)
    if len(linked_trip_ids) > 1:
        rendered = ", ".join(sorted(linked_trip_ids))
        validation_errors.append(
            f"Portal draft '{draft_id}' has conflicting linked trip IDs: {rendered}"
        )
    established_trip_id = next(iter(linked_trip_ids), None)

    if not missing_fields and canonical_plan is not None and not validation_errors:
        trip_plan = _apply_policy_answers(
            canonical_trip_plan_to_model(canonical_plan),
            answers,
        )
        if established_trip_id is not None:
            trip_plan = trip_plan.model_copy(update={"trip_id": established_trip_id})
        if trip_plan.expenses is None:
            trip_plan = trip_plan.model_copy(update={"expenses": []})
        if exception_requests:
            # Approved exceptions can waive blocking rules, so attach them before evaluation.
            trip_plan = trip_plan.model_copy(
                update={"exception_requests": [item.model_copy() for item in exception_requests]}
            )
        policy_snapshot = get_policy_snapshot(
            trip_plan,
            PlannerPolicySnapshotRequest(trip_id=trip_plan.trip_id),
        )
        policy_result = check_trip_plan(trip_plan)
        policy_blocking_codes = blocking_codes(policy_result)
        if not policy_blocking_codes and generate_artifacts:
            artifacts = _portal_artifacts(
                canonical=canonical_plan,
                plan=trip_plan,
                answers=answers,
            )

    return PortalReviewState(
        draft_id=draft_id,
        answers=answers,
        missing_fields=missing_fields,
        next_questions=next_questions,
        validation_errors=validation_errors,
        canonical_payload=canonical_payload,
        canonical_plan=canonical_plan,
        trip_plan=trip_plan,
        policy_snapshot=policy_snapshot,
        policy_result=policy_result,
        policy_blocking_codes=policy_blocking_codes,
        artifacts=artifacts,
        submission_response=submission_response,
        manager_review=manager_review,
        lodging_nights_notice=lodging_nights_notice,
    )


def portal_review_state_for_persisted_draft(
    draft: Any,
    proposal_store: Any,
    *,
    required_fields: tuple[str, ...],
    canonical_payload_builder: Callable[[dict[str, object]], dict[str, object]],
    generate_artifacts: bool = True,
    submission_response: PlannerProposalOperationResponse | None = None,
    manager_review: ReviewRequest | None = None,
) -> PortalReviewState:
    """Portal review for a stored draft, preserving linked trip identity."""

    return portal_review_state(
        draft.draft_id,
        draft.answers,
        required_fields=required_fields,
        canonical_payload_builder=canonical_payload_builder,
        generate_artifacts=generate_artifacts,
        submission_response=(
            submission_response if submission_response is not None else draft.submission_response
        ),
        manager_review=(
            manager_review
            if manager_review is not None
            else proposal_store.lookup_manager_review_for_draft(draft.draft_id)
        ),
        exception_requests=proposal_store.list_exception_requests(draft.draft_id),
    )
