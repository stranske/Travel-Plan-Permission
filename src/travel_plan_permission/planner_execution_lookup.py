"""Resolve canonical and legacy proposal execution identifiers for persisted submissions."""

from __future__ import annotations

from collections.abc import Iterable

from .http_contract_models import StoredProposal
from .models import TripPlan
from .policy_api import PlannerProposalOperationResponse, acceptable_proposal_execution_ids
from .policy_contract_models import PlannerProposalSubmissionRequest

_PROPOSAL_SUBMISSION_CONTENT_FIELDS = ("trip_id", "proposal_id", "proposal_version", "payload")


def planner_submission_content_matches(
    stored: PlannerProposalSubmissionRequest,
    incoming: PlannerProposalSubmissionRequest,
) -> bool:
    """Return whether two submissions share the same persisted proposal identity and payload."""

    return all(
        getattr(stored, field) == getattr(incoming, field)
        for field in _PROPOSAL_SUBMISSION_CONTENT_FIELDS
    )


def replay_stored_submission_response(
    prior: StoredProposal | None,
    *,
    trip_plan: TripPlan,
    request: PlannerProposalSubmissionRequest,
) -> PlannerProposalOperationResponse | None:
    """Return the stored submission response when the incoming proposal content matches."""

    if prior is None or prior.trip_plan != trip_plan:
        return None
    if not planner_submission_content_matches(prior.request, request):
        return None
    return prior.response.model_copy(deep=True)


def resolve_proposal_submission(
    execution_id: str,
    submissions: dict[str, StoredProposal],
    *,
    proposal_id: str | None = None,
) -> StoredProposal | None:
    """Return the stored submission referenced by canonical or legacy execution ID."""

    direct = submissions.get(execution_id)
    if direct is not None and (proposal_id is None or direct.request.proposal_id == proposal_id):
        return _copy_submission(direct)
    # A persisted legacy key can also be an alias for another proposal.
    matches = _matching_submissions(
        execution_id,
        submissions.values(),
        proposal_id=proposal_id,
    )
    if len(matches) != 1:
        return None
    return _copy_submission(matches[0])


def _matching_submissions(
    execution_id: str,
    submissions: Iterable[StoredProposal],
    *,
    proposal_id: str | None,
) -> list[StoredProposal]:
    matches: list[StoredProposal] = []
    for stored in submissions:
        request = stored.request
        if proposal_id is not None and request.proposal_id != proposal_id:
            continue
        if execution_id in acceptable_proposal_execution_ids(
            trip_id=request.trip_id,
            proposal_id=request.proposal_id,
            proposal_version=request.proposal_version,
        ):
            matches.append(stored)
    return matches


def _copy_submission(stored: StoredProposal) -> StoredProposal:
    return StoredProposal(
        trip_plan=stored.trip_plan.model_copy(deep=True),
        request=stored.request.model_copy(deep=True),
        response=stored.response.model_copy(deep=True),
        portal_binding=stored.portal_binding,
    )
