"""Focused helpers for planner execution-status responses."""

from __future__ import annotations

from datetime import datetime
from urllib.parse import quote

from .policy_contract_models import (
    PlannerErrorRecord,
    PlannerProposalExecutionStatus,
    PlannerProposalOperationResponse,
    PolicyCheckResult,
)
from .security import PLANNER_EXECUTION_STATUS_ENDPOINT

_PROPOSAL_STATUS_PATH_TEMPLATE = PLANNER_EXECUTION_STATUS_ENDPOINT.removeprefix("GET ")


def validate_proposal_id(proposal_id: str) -> str:
    """Validate that ``proposal_id`` can round-trip as a single URL path segment."""

    if not proposal_id or not proposal_id.strip():
        raise ValueError(
            "Unsupported proposal_id: value must be a non-empty, non-whitespace "
            "single URL path segment."
        )
    if "/" in proposal_id or "\\" in proposal_id:
        raise ValueError(
            f"Unsupported proposal_id {proposal_id!r}: '/' and '\\\\' path separators "
            "are not permitted in single-segment proposal identifiers."
        )
    if proposal_id in {".", ".."}:
        raise ValueError(
            f"Unsupported proposal_id {proposal_id!r}: relative dot-segments '.' and '..' "
            "are not permitted."
        )
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in proposal_id):
        raise ValueError(
            f"Unsupported proposal_id {proposal_id!r}: ASCII control characters are not "
            "permitted."
        )
    return proposal_id


def format_proposal_status_path(*, proposal_id: str, execution_id: str) -> str:
    """Build a single-segment percent-encoded status path for a proposal execution."""

    encoded_proposal_id = quote(proposal_id, safe="")
    encoded_execution_id = quote(execution_id, safe="")
    return _PROPOSAL_STATUS_PATH_TEMPLATE.replace(":proposal_id", encoded_proposal_id).replace(
        ":execution_id", encoded_execution_id
    )


def format_proposal_status_endpoint(*, proposal_id: str, execution_id: str) -> str:
    """Build the advertised ``GET`` status endpoint for a proposal execution."""

    return f"GET {format_proposal_status_path(proposal_id=proposal_id, execution_id=execution_id)}"


def blocking_codes(result: PolicyCheckResult) -> list[str]:
    """Return codes for policy issues that block proposal submission."""

    return [issue.code for issue in result.issues if issue.is_blocking]


def blocked_policy_response(
    response: PlannerProposalOperationResponse,
    codes: list[str],
    event_time: datetime,
) -> PlannerProposalOperationResponse:
    """Replace a pending-approval response with its completed blocking verdict."""

    payload = dict(response.result_payload)
    payload.pop("approval_state", None)
    payload.update(
        queue_state="blocked_by_policy",
        evaluation_state="completed",
        blocking_codes=codes,
    )
    return response.model_copy(
        update={
            "submission_status": "failed",
            "execution_status": PlannerProposalExecutionStatus(
                state="failed",
                terminal=True,
                summary=(
                    "Policy evaluation finished; the proposal is blocked and must be "
                    "updated before approval."
                ),
                external_status="409 Conflict",
                updated_at=event_time,
            ),
            "result_payload": payload,
            "error": PlannerErrorRecord(
                code="proposal_blocked_by_policy",
                message="The proposal has blocking policy violations and cannot proceed.",
                category="policy",
                retryable=False,
                details={"blocking_codes": codes},
            ),
            "retry": None,
        }
    )
