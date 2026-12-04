"""Resolve canonical and legacy proposal execution identifiers for persisted submissions."""

from __future__ import annotations

from collections.abc import Iterable

from .http_contract_models import StoredProposal
from .policy_api import acceptable_proposal_execution_ids


def resolve_proposal_submission(
    execution_id: str,
    submissions: dict[str, StoredProposal],
    *,
    proposal_id: str | None = None,
) -> StoredProposal | None:
    """Return the stored submission referenced by canonical or legacy execution ID."""

    direct = submissions.get(execution_id)
    if direct is not None:
        if proposal_id is not None and direct.request.proposal_id != proposal_id:
            return None
        return _copy_submission(direct)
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
    )
