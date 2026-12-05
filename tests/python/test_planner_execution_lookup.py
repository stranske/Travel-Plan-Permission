"""Unit tests for canonical and legacy planner execution identifier resolution."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest

from travel_plan_permission.http_contract_models import StoredProposal
from travel_plan_permission.models import TripPlan
from travel_plan_permission.planner_execution_lookup import resolve_proposal_submission
from travel_plan_permission.policy_api import (
    _legacy_stable_operation_id,
    _proposal_execution_id,
    submit_proposal,
)
from travel_plan_permission.policy_contract_models import PlannerProposalSubmissionRequest


@pytest.fixture()
def trip_plan() -> TripPlan:
    return TripPlan(
        trip_id="TRIP-LOOKUP-001",
        traveler_name="Alex Rivera",
        destination="New York, NY",
        departure_date=date(2024, 9, 15),
        return_date=date(2024, 9, 20),
        purpose="Client workshop",
        estimated_cost=Decimal("1000.00"),
    )


def _stored_submission(
    *,
    trip_id: str,
    proposal_id: str,
    proposal_version: str,
    trip_plan,
) -> tuple[str, StoredProposal]:
    request = PlannerProposalSubmissionRequest(
        trip_id=trip_id,
        proposal_id=proposal_id,
        proposal_version=proposal_version,
    )
    response = submit_proposal(trip_plan, request)
    execution_id = str(response.result_payload["execution_id"])
    stored = StoredProposal(trip_plan=trip_plan, request=request, response=response)
    return execution_id, stored


def test_resolve_proposal_submission_rejects_proposal_id_mismatch_on_direct_hit(
    trip_plan,
) -> None:
    execution_id, stored = _stored_submission(
        trip_id=trip_plan.trip_id,
        proposal_id="proposal-direct",
        proposal_version="v1",
        trip_plan=trip_plan,
    )
    submissions = {execution_id: stored}

    assert (
        resolve_proposal_submission(
            execution_id,
            submissions,
            proposal_id="other-proposal",
        )
        is None
    )


def test_resolve_proposal_submission_matches_legacy_execution_id(trip_plan) -> None:
    execution_id, stored = _stored_submission(
        trip_id=trip_plan.trip_id,
        proposal_id="proposal-legacy-store",
        proposal_version="v2",
        trip_plan=trip_plan,
    )
    legacy_id = _legacy_stable_operation_id(
        "exec",
        stored.request.trip_id,
        stored.request.proposal_id,
        stored.request.proposal_version,
    )
    assert legacy_id != execution_id

    resolved = resolve_proposal_submission(
        legacy_id,
        {execution_id: stored},
        proposal_id=stored.request.proposal_id,
    )

    assert resolved is not None
    assert resolved.request.proposal_id == stored.request.proposal_id
    assert (
        _proposal_execution_id(
            trip_id=resolved.request.trip_id,
            proposal_id=resolved.request.proposal_id,
            proposal_version=resolved.request.proposal_version,
        )
        == execution_id
    )


def test_resolve_proposal_submission_returns_none_when_legacy_match_is_ambiguous(
    trip_plan,
) -> None:
    first_id, first_stored = _stored_submission(
        trip_id=trip_plan.trip_id,
        proposal_id="a:b",
        proposal_version="c",
        trip_plan=trip_plan,
    )
    second_id, second_stored = _stored_submission(
        trip_id=trip_plan.trip_id,
        proposal_id="a",
        proposal_version="b:c",
        trip_plan=trip_plan,
    )
    assert first_id != second_id
    shared_legacy = _legacy_stable_operation_id(
        "exec",
        trip_plan.trip_id,
        "a:b",
        "c",
    )
    submissions = {first_id: first_stored, second_id: second_stored}

    assert resolve_proposal_submission(shared_legacy, submissions) is None
    assert (
        resolve_proposal_submission(
            shared_legacy,
            submissions,
            proposal_id=first_stored.request.proposal_id,
        )
        is not None
    )
