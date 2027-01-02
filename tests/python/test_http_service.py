from __future__ import annotations

import asyncio
import html
import io
import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import zipfile
from collections.abc import Iterator
from contextlib import closing, contextmanager
from copy import deepcopy
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest.mock import Mock

import httpx
import jwt
import pytest
import yaml
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient
from openpyxl import load_workbook

from travel_plan_permission import (
    audit,
    canonical,
    http_service,
    planner_auth,
    portal_review,
)
from travel_plan_permission import (
    policy_api as policy_api_module,
)
from travel_plan_permission.http_service import (
    PlannerProposalStore,
    PortalArtifact,
    create_app,
    main,
)
from travel_plan_permission.models import (
    ApprovalOutcome,
    ApprovalStatus,
    ExceptionApprovalLevel,
    ExceptionRequest,
    ExceptionStatus,
    ExceptionType,
    TripPlan,
)
from travel_plan_permission.persistence import SQLitePortalStateStore
from travel_plan_permission.planner_auth import mint_bootstrap_token
from travel_plan_permission.planner_client import (
    PlannerJsonResponse,
    TravelPlanPermissionClient,
)
from travel_plan_permission.policy_api import (
    PlannerCorrelationId,
    PlannerProposalOperationResponse,
    PlannerProposalSubmissionRequest,
)
from travel_plan_permission.security import (
    API_ENDPOINT_PERMISSIONS,
    DEFAULT_ROLES,
    EXCEPTION_TIER_ENTITLEMENT_ENV_VAR,
    PLANNED_ENDPOINT_PERMISSIONS,
    AuditEventType,
    Permission,
    RoleName,
)

FIXTURE_ROOT = Path(__file__).resolve().parents[1] / "fixtures" / "planner_integration"
VALIDATION_SNAPSHOT_FIXTURE_ROOT = (
    Path(__file__).resolve().parents[1] / "fixtures" / "validation_snapshots"
)
AUTH_HEADER = {"Authorization": "Bearer dev-token"}

_REVIEW_SUMMARY_INTERNAL_JARGON = (
    "Policy-lite posture",
    "Canonical payload",
    "Review surface",
    "Access posture",
    "Permission posture",
    "Authenticated caller",
    "Next intake questions",
    "policy seams",
    "policy posture",
    "review posture",
    "reviewer-facing posture",
    "Ready for submit",
    "submission seam",
    "execution contract",
    "bootstrap-token",
    "static-token",
)


def _load_fixture(name: str) -> dict[str, object]:
    return json.loads((FIXTURE_ROOT / name).read_text(encoding="utf-8"))


def _load_validation_snapshot_fixture(name: str) -> dict[str, object]:
    return json.loads((VALIDATION_SNAPSHOT_FIXTURE_ROOT / name).read_text(encoding="utf-8"))


def _set_runtime_env(monkeypatch, *, provider: str = "google") -> None:
    monkeypatch.setenv("TPP_BASE_URL", "http://127.0.0.1:8000")
    monkeypatch.setenv("TPP_OIDC_PROVIDER", provider)
    monkeypatch.setenv("TPP_AUTH_MODE", "static-token")
    monkeypatch.setenv("TPP_ACCESS_TOKEN", "dev-token")
    monkeypatch.setenv("TPP_HANDOFF_SIGNING_SECRET", "test-handoff-signing-secret")


def _set_bootstrap_runtime_env(monkeypatch, *, provider: str = "google") -> None:
    monkeypatch.setenv("TPP_BASE_URL", "http://127.0.0.1:8000")
    monkeypatch.setenv("TPP_OIDC_PROVIDER", provider)
    monkeypatch.setenv("TPP_AUTH_MODE", "bootstrap-token")
    monkeypatch.setenv("TPP_BOOTSTRAP_SIGNING_SECRET", "bootstrap-secret-123")
    monkeypatch.setenv("TPP_HANDOFF_SIGNING_SECRET", "test-handoff-signing-secret")


def _set_oidc_runtime_env(monkeypatch) -> None:
    monkeypatch.setenv("TPP_BASE_URL", "http://127.0.0.1:8000")
    monkeypatch.setenv("TPP_OIDC_PROVIDER", "google")
    monkeypatch.setenv("TPP_AUTH_MODE", "oidc")
    monkeypatch.setenv("TPP_OIDC_AUDIENCE", "trip-planner")
    monkeypatch.setenv("TPP_OIDC_ISSUER", "https://accounts.google.com")
    monkeypatch.setenv("TPP_OIDC_JWKS_URL", "https://issuer.example/jwks.json")


def _build_oidc_token_and_jwks(*, audience: str = "trip-planner") -> tuple[str, dict[str, object]]:
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(private_key.public_key()))
    jwk.update({"kid": "planner-key", "alg": "RS256", "use": "sig"})
    now = datetime.now(UTC)
    token = jwt.encode(
        {
            "iss": "https://accounts.google.com",
            "aud": audience,
            "sub": "planner@example.com",
            "exp": now + timedelta(minutes=10),
            "nbf": now - timedelta(seconds=5),
        },
        private_key,
        algorithm="RS256",
        headers={"kid": "planner-key"},
    )
    return token, {"keys": [jwk]}


def _oidc_auth_header(monkeypatch, *, audience: str = "trip-planner") -> dict[str, str]:
    monkeypatch.setattr(planner_auth, "_JWKS_CACHE", {})
    token, jwks = _build_oidc_token_and_jwks(audience=audience)
    monkeypatch.setattr(
        planner_auth,
        "_fetch_jwks_document",
        lambda _url: jwks,
    )
    return {"Authorization": f"Bearer {token}"}


@contextmanager
def _serve_jwks(document: dict[str, object]) -> Iterator[str]:
    payload = json.dumps(document).encode("utf-8")

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802 - stdlib hook name
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, _format: str, *_args: object) -> None:
            return

    server = HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/jwks.json"
    finally:
        server.shutdown()
        thread.join(timeout=2)
        server.server_close()


def _bootstrap_auth_header(
    *,
    subject: str,
    permissions: tuple[Permission, ...],
    provider: str = "google",
) -> dict[str, str]:
    token = mint_bootstrap_token(
        subject=subject,
        permissions=permissions,
        provider=provider,
        secret="bootstrap-secret-123",
        expires_in_seconds=600,
    )
    return {"Authorization": f"Bearer {token}"}


def _create_portal_draft(
    client: TestClient,
    *,
    payload: dict[str, str] | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[str, str]:
    response = client.post(
        "/portal/draft",
        data=payload or _portal_form_payload(),
        headers=headers,
        follow_redirects=False,
    )

    assert response.status_code == 303
    location = response.headers["location"]
    match = re.search(r"/portal/review/([^/]+)$", location)
    assert match is not None
    return match.group(1), location


def _get_portal_review(
    client: TestClient,
    draft_id: str,
    *,
    headers: dict[str, str] | None = None,
):
    return client.get(
        f"/portal/review/{draft_id}",
        headers=headers or AUTH_HEADER,
        follow_redirects=True,
    )


def _portal_form_payload() -> dict[str, str]:
    today = date.today()
    booking_date = today - timedelta(days=21)
    depart_date = today + timedelta(days=45)
    return_date = depart_date + timedelta(days=4)
    event_start = depart_date + timedelta(days=1)
    event_end = depart_date + timedelta(days=3)
    return {
        "traveler_name": "Alex Rivera",
        "business_purpose": "Regional partner summit",
        "cost_center": "OPS-410",
        "city_state": "Seattle, WA",
        "destination_zip": "98101",
        "event_dates": (f"{event_start.strftime('%m/%d/%Y')} - {event_end.strftime('%m/%d/%Y')}"),
        "departure_city_airport": "Portland (PDX)",
        "return_city_airport": "Seattle (SEA)",
        "depart_date": depart_date.isoformat(),
        "return_date": return_date.isoformat(),
        "notes": "Request airport pickup and late checkout.",
        "flight_pref_outbound.carrier_flight": "AS120",
        "flight_pref_outbound.depart_time": f"{depart_date.isoformat()}T07:15",
        "flight_pref_outbound.arrive_time": f"{depart_date.isoformat()}T09:40",
        "flight_pref_outbound.roundtrip_cost": "455.25",
        "flight_pref_return.carrier_flight": "AS221",
        "flight_pref_return.depart_time": f"{return_date.isoformat()}T18:10",
        "flight_pref_return.arrive_time": f"{return_date.isoformat()}T20:30",
        "lowest_cost_roundtrip": "430.00",
        "hotel.name": "Pine Street Suites",
        "hotel.address": "120 Pine St",
        "hotel.city_state": "Seattle, WA",
        "hotel.nightly_rate": "210.00",
        "hotel.nights": "4",
        "hotel.conference_hotel": "true",
        "hotel.price_compare_notes": "Conference hotel is $20 more per night.",
        "comparable_hotels[0].name": "Marketview Hotel",
        "comparable_hotels[0].nightly_rate": "190.00",
        "comparable_hotels[1].name": "Pioneer Square Inn",
        "comparable_hotels[1].nightly_rate": "199.00",
        "ground_transport_pref": "rideshare/taxi",
        "ground_transport_estimate": "84.00",
        "meal_counts.breakfast": "4",
        "meal_counts.lunch": "3",
        "meal_counts.dinner": "4",
        "attestations.budget_ok": "true",
        "parking_estimate": "35.00",
        "event_registration_cost": "320.00",
        "booking_date": booking_date.isoformat(),
        "cabin_class": "economy",
        "flight_duration_hours": "2.5",
        "fare_evidence_attached": "true",
        "driving_cost": "120.00",
        "flight_cost": "200.00",
        "distance_from_office_miles": "12.5",
        "overnight_stay": "true",
        "meals_provided": "false",
        "meal_per_diem_requested": "true",
    }


def _expense_form_payload() -> dict[str, str]:
    return {
        "approved_request_id": "REQ-410",
        "trip_id": "TRIP-410",
        "traveler_name": "Alex Rivera",
        "cost_center": "OPS-410",
        "expense_description": "Conference hotel folio",
        "expense_category": "lodging",
        "expense_amount": "640.00",
        "expense_date": "2025-10-09",
        "expense_vendor": "Pine Street Suites",
        "receipt_file_reference": "receipts/hotel-folio.pdf",
        "receipt_file_size_bytes": "2048",
        "receipt_total": "640.00",
        "receipt_date": "2025-10-09",
        "receipt_vendor": "Pine Street Suites",
        "receipt_ocr_text": "Pine Street Suites\nTotal: 640.00\n2025-10-09",
        "reimbursement_status": "manager_review",
        "manager_disposition": "Need lodging policy confirmation",
        "accounting_disposition": "Queue next export batch",
    }


def _seed_manager_review(
    store: PlannerProposalStore,
    *,
    review_id: str = "REQ-410",
    draft_id: str = "draft-410",
    traveler_name: str = "Alex Rivera",
    trip_id: str = "TRIP-410",
    status: http_service.ReviewStatus = http_service.ReviewStatus.APPROVED,
) -> http_service.ReviewRequest:
    fixture = _load_fixture("proposal_submission.json")
    trip_plan = http_service.TripPlan.model_validate(fixture)
    trip_plan = trip_plan.model_copy(update={"trip_id": trip_id, "traveler_name": traveler_name})
    snapshot = http_service.get_policy_snapshot(trip_plan)
    result = http_service.check_trip_plan(trip_plan)
    timestamp = datetime.now(UTC)
    review = http_service.ReviewRequest(
        review_id=review_id,
        draft_id=draft_id,
        trip_plan=trip_plan,
        policy_snapshot=snapshot,
        policy_result=result,
        status=status,
        submitted_at=timestamp,
        updated_at=timestamp,
        history=(),
    )
    store.manager_reviews.reviews_by_id[review_id] = review
    store.manager_reviews.review_ids_by_draft_id[draft_id] = review_id
    return review


def test_readyz_reports_missing_runtime_config(monkeypatch) -> None:
    monkeypatch.delenv("TPP_BASE_URL", raising=False)
    monkeypatch.delenv("TPP_ACCESS_TOKEN", raising=False)
    monkeypatch.delenv("TPP_OIDC_PROVIDER", raising=False)
    monkeypatch.delenv("TPP_AUTH_MODE", raising=False)
    monkeypatch.delenv("TPP_BOOTSTRAP_SIGNING_SECRET", raising=False)

    client = TestClient(create_app())

    response = client.get("/readyz")

    assert response.status_code == 503
    payload = response.json()
    assert payload["status"] == "misconfigured"
    assert payload["config"]["missing_config"] == [
        "TPP_BASE_URL",
        "TPP_OIDC_PROVIDER",
        "TPP_AUTH_MODE",
    ]
    assert payload["config"]["invalid_config"] == []


def test_snapshot_route_returns_planner_contract(monkeypatch) -> None:
    _set_runtime_env(monkeypatch)

    client = TestClient(create_app())
    trip_plan = _load_fixture("proposal_submission.json")
    snapshot_request = _load_fixture("policy_snapshot_request.json")

    response = client.request(
        "GET",
        "/api/planner/policy-snapshot",
        headers=AUTH_HEADER,
        json={"trip_plan": trip_plan, "request": snapshot_request},
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["trip_id"] == snapshot_request["trip_id"]
    assert payload["auth"]["endpoint"] == "GET /api/planner/policy-snapshot"
    assert payload["versioning"]["planner_known_policy_version"] == "d7a6d25a"


def test_planner_distinct_identity_tuples_persist_and_replay_independently(
    monkeypatch,
) -> None:
    _set_runtime_env(monkeypatch)

    store = PlannerProposalStore()
    client = TestClient(create_app(store))
    trip_plan = _load_fixture("proposal_submission.json")
    shared_trip_id = str(trip_plan["trip_id"])
    identities = (
        {
            "trip_id": shared_trip_id,
            "proposal_id": "a:b",
            "proposal_version": "c",
        },
        {
            "trip_id": shared_trip_id,
            "proposal_id": "a",
            "proposal_version": "b:c",
        },
    )
    execution_ids: list[str] = []
    submission_payloads: list[dict[str, object]] = []
    for identity in identities:
        response = client.post(
            "/api/planner/proposals",
            headers=AUTH_HEADER,
            json={"trip_plan": trip_plan, "request": identity},
        )
        assert response.status_code == 200
        submission_payloads.append(response.json())
        execution_ids.append(str(response.json()["result_payload"]["execution_id"]))

    assert len(set(execution_ids)) == 2

    for identity, execution_id in zip(identities, execution_ids, strict=True):
        stored = store.lookup_submission(execution_id)
        assert stored is not None
        assert stored.request.proposal_id == identity["proposal_id"]
        assert stored.request.trip_id == identity["trip_id"]
        assert stored.request.proposal_version == identity["proposal_version"]

        status = client.get(
            f"/api/planner/proposals/{identity['proposal_id']}/executions/{execution_id}",
            headers=AUTH_HEADER,
        )
        assert status.status_code == 200
        assert status.json()["result_payload"]["execution_id"] == execution_id

        evaluation = client.get(
            f"/api/planner/executions/{execution_id}/evaluation-result",
            headers=AUTH_HEADER,
        )
        assert evaluation.status_code == 200
        assert evaluation.json()["proposal_id"] == identity["proposal_id"]

        legacy_execution_id = policy_api_module._legacy_stable_operation_id(
            "exec",
            identity["trip_id"],
            identity["proposal_id"],
            identity["proposal_version"],
        )
        assert legacy_execution_id != execution_id

        legacy_status = client.get(
            f"/api/planner/proposals/{identity['proposal_id']}/executions/{legacy_execution_id}",
            headers=AUTH_HEADER,
        )
        assert legacy_status.status_code == 200
        assert legacy_status.json()["result_payload"]["execution_id"] == execution_id

        legacy_evaluation = client.get(
            f"/api/planner/executions/{legacy_execution_id}/evaluation-result",
            headers=AUTH_HEADER,
            params={"proposal_id": identity["proposal_id"]},
        )
        assert legacy_evaluation.status_code == 200
        assert legacy_evaluation.json()["proposal_id"] == identity["proposal_id"]
        assert legacy_evaluation.json()["proposal_version"] == identity["proposal_version"]

    shared_legacy = policy_api_module._legacy_stable_operation_id(
        "exec",
        shared_trip_id,
        identities[0]["proposal_id"],
        identities[0]["proposal_version"],
    )
    assert shared_legacy == policy_api_module._legacy_stable_operation_id(
        "exec",
        shared_trip_id,
        identities[1]["proposal_id"],
        identities[1]["proposal_version"],
    )
    ambiguous_legacy_eval = client.get(
        f"/api/planner/executions/{shared_legacy}/evaluation-result",
        headers=AUTH_HEADER,
    )
    assert ambiguous_legacy_eval.status_code == 404

    other_proposal_id = identities[1]["proposal_id"]
    mismatched_status = client.get(
        f"/api/planner/proposals/{other_proposal_id}/executions/{execution_ids[0]}",
        headers=AUTH_HEADER,
    )
    assert mismatched_status.status_code == 404

    repeat = client.post(
        "/api/planner/proposals",
        headers=AUTH_HEADER,
        json={"trip_plan": trip_plan, "request": identities[0]},
    )
    assert repeat.status_code == 200
    assert repeat.json() == submission_payloads[0]

    repeat_second = client.post(
        "/api/planner/proposals",
        headers=AUTH_HEADER,
        json={"trip_plan": trip_plan, "request": identities[1]},
    )
    assert repeat_second.status_code == 200
    assert repeat_second.json() == submission_payloads[1]


def test_planner_legacy_execution_id_lookup_for_single_submission(monkeypatch) -> None:
    _set_runtime_env(monkeypatch)

    client = TestClient(create_app(PlannerProposalStore()))
    trip_plan = _load_fixture("proposal_submission.json")
    request_payload = {
        "trip_id": trip_plan["trip_id"],
        "proposal_id": "legacy-lookup",
        "proposal_version": "v1",
    }
    submit_response = client.post(
        "/api/planner/proposals",
        headers=AUTH_HEADER,
        json={"trip_plan": trip_plan, "request": request_payload},
    )
    assert submit_response.status_code == 200
    canonical_execution_id = str(submit_response.json()["result_payload"]["execution_id"])
    legacy_execution_id = policy_api_module._legacy_stable_operation_id(
        "exec",
        request_payload["trip_id"],
        request_payload["proposal_id"],
        request_payload["proposal_version"],
    )
    assert legacy_execution_id != canonical_execution_id

    legacy_status = client.get(
        (
            f"/api/planner/proposals/{request_payload['proposal_id']}"
            f"/executions/{legacy_execution_id}"
        ),
        headers=AUTH_HEADER,
    )
    assert legacy_status.status_code == 200
    assert legacy_status.json()["result_payload"]["execution_id"] == canonical_execution_id

    legacy_evaluation = client.get(
        f"/api/planner/executions/{legacy_execution_id}/evaluation-result",
        headers=AUTH_HEADER,
    )
    assert legacy_evaluation.status_code == 200
    assert legacy_evaluation.json()["proposal_id"] == request_payload["proposal_id"]


def test_planner_replays_persisted_legacy_submission_after_upgrade(monkeypatch, tmp_path) -> None:
    _set_runtime_env(monkeypatch)
    trip_plan = _load_fixture("proposal_submission.json")
    original = {
        "trip_id": trip_plan["trip_id"],
        "proposal_id": "a:b",
        "proposal_version": "c",
    }
    distinct = original | {"proposal_id": "a", "proposal_version": "b:c"}
    state_path = tmp_path / "legacy-executions.sqlite3"
    with monkeypatch.context() as legacy:
        legacy.setattr(
            policy_api_module,
            "_stable_operation_id",
            policy_api_module._legacy_stable_operation_id,
        )
        legacy_store = PlannerProposalStore(state_path=state_path)
        with TestClient(create_app(legacy_store)) as client:
            first = client.post(
                "/api/planner/proposals",
                headers=AUTH_HEADER,
                json={"trip_plan": trip_plan, "request": original},
            )
            assert first.status_code == 200
    first_response = first.json()
    legacy_id = first_response["result_payload"]["execution_id"]

    upgraded_store = PlannerProposalStore(state_path=state_path)
    with TestClient(create_app(upgraded_store)) as client:
        conflict = client.post(
            "/api/planner/proposals",
            headers=AUTH_HEADER,
            json={
                "trip_plan": trip_plan,
                "request": original | {"payload": {"selected_options": ["flight-1"]}},
            },
        )
        assert conflict.status_code == 409
        assert set(upgraded_store.proposals_by_execution_id) == {legacy_id}

        second = client.post(
            "/api/planner/proposals",
            headers=AUTH_HEADER,
            json={"trip_plan": trip_plan, "request": distinct},
        )
        assert second.status_code == 200
        second_id = second.json()["result_payload"]["execution_id"]
        assert second_id != legacy_id

        retry = client.post(
            "/api/planner/proposals",
            headers=AUTH_HEADER,
            json={"trip_plan": trip_plan, "request": original},
        )
        assert retry.status_code == 200
        assert retry.json() == first_response

        second_retry = client.post(
            "/api/planner/proposals",
            headers=AUTH_HEADER,
            json={"trip_plan": trip_plan, "request": distinct},
        )
        assert second_retry.status_code == 200
        assert second_retry.json() == second.json()
        assert set(upgraded_store.proposals_by_execution_id) == {legacy_id, second_id}

        for execution_id, identity in ((legacy_id, original), (second_id, distinct)):
            evaluation = client.get(
                f"/api/planner/executions/{execution_id}/evaluation-result",
                headers=AUTH_HEADER,
                params={"proposal_id": identity["proposal_id"]},
            )
            assert evaluation.status_code == 200
            assert evaluation.json()["proposal_id"] == identity["proposal_id"]
            assert evaluation.json()["proposal_version"] == identity["proposal_version"]

        second_legacy_status = client.get(
            f"/api/planner/proposals/{distinct['proposal_id']}/executions/{legacy_id}",
            headers=AUTH_HEADER,
        )
        assert second_legacy_status.status_code == 200
        assert second_legacy_status.json()["result_payload"]["execution_id"] == second_id

        second_legacy_evaluation = client.get(
            f"/api/planner/executions/{legacy_id}/evaluation-result",
            headers=AUTH_HEADER,
            params={"proposal_id": distinct["proposal_id"]},
        )
        assert second_legacy_evaluation.status_code == 200
        assert second_legacy_evaluation.json()["proposal_id"] == distinct["proposal_id"]
        assert second_legacy_evaluation.json()["proposal_version"] == distinct["proposal_version"]
        assert second_legacy_evaluation.json()["execution_id"] == second_id
        result_endpoint = second_legacy_evaluation.json()["result_endpoint"]
        assert result_endpoint == (f"GET /api/planner/executions/{second_id}/evaluation-result")
        assert second_legacy_evaluation.json()["status_endpoint"].endswith(
            f"/executions/{second_id}"
        )
        followed = client.get(result_endpoint.removeprefix("GET "), headers=AUTH_HEADER)
        assert followed.status_code == 200
        assert followed.json()["proposal_id"] == distinct["proposal_id"]
        assert followed.json()["proposal_version"] == distinct["proposal_version"]

        original_legacy_evaluation = client.get(
            f"/api/planner/executions/{legacy_id}/evaluation-result",
            headers=AUTH_HEADER,
        )
        assert original_legacy_evaluation.status_code == 200
        assert original_legacy_evaluation.json()["proposal_id"] == original["proposal_id"]
        assert original_legacy_evaluation.json()["proposal_version"] == original["proposal_version"]


@pytest.mark.parametrize(
    "proposal_version",
    ["", "v\x001"],
    ids=["empty", "nul"],
)
def test_persisted_legacy_submissions_with_empty_and_nul_versions_survive_restart(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, proposal_version: str
) -> None:
    _set_runtime_env(monkeypatch)
    trip_plan = TripPlan.model_validate(_load_fixture("proposal_submission.json"))
    proposal_id = "proposal-normal"
    # Build the pre-upgrade request without applying current input validation.
    original = PlannerProposalSubmissionRequest.model_construct(
        trip_id=trip_plan.trip_id,
        proposal_id=proposal_id,
        proposal_version=proposal_version,
    )
    state_path = tmp_path / "legacy-restart-test.sqlite3"
    with monkeypatch.context() as legacy:
        legacy.setattr(
            policy_api_module,
            "_stable_operation_id",
            policy_api_module._legacy_stable_operation_id,
        )
        response = policy_api_module.submit_proposal(trip_plan, original)
    legacy_execution_id = policy_api_module._legacy_stable_operation_id(
        "exec", trip_plan.trip_id, proposal_id, proposal_version
    )
    saved_response = response.model_dump(mode="json")
    assert saved_response["result_payload"]["execution_id"] == legacy_execution_id
    submission = {
        "trip_plan": trip_plan.model_dump(mode="json"),
        "request": original.model_dump(mode="json"),
    }
    legacy_records = {legacy_execution_id: submission | {"response": saved_response}}
    legacy_store = SQLitePortalStateStore(state_path)
    legacy_store.initialize()
    legacy_store.save_snapshot({"proposals_by_execution_id": legacy_records})
    legacy_store.close()

    upgraded_store = PlannerProposalStore(state_path=state_path)
    with TestClient(create_app(upgraded_store)) as client:
        legacy_status = client.get(
            f"/api/planner/proposals/{proposal_id}/executions/{legacy_execution_id}",
            headers=AUTH_HEADER,
        )
        assert legacy_status.status_code == 200
        status_payload = legacy_status.json()["proposal_status"]
        assert status_payload["proposal_id"] == proposal_id
        assert status_payload["proposal_version"] == proposal_version
        assert status_payload["execution_id"] == policy_api_module._proposal_execution_id(
            trip_id=trip_plan.trip_id,
            proposal_id=proposal_id,
            proposal_version=proposal_version,
        )

        legacy_evaluation = client.get(
            f"/api/planner/executions/{legacy_execution_id}/evaluation-result",
            headers=AUTH_HEADER,
            params={"proposal_id": proposal_id},
        )
        assert legacy_evaluation.status_code == 200
        eval_payload = legacy_evaluation.json()
        assert eval_payload["proposal_version"] == proposal_version
        assert eval_payload["execution_id"] == legacy_execution_id

        retry = client.post("/api/planner/proposals", headers=AUTH_HEADER, json=submission)
        assert retry.status_code == 200
        assert retry.json() == saved_response
        assert upgraded_store.store is not None
        snapshot = upgraded_store.store.load_snapshot()
        assert snapshot is not None
        assert snapshot["proposals_by_execution_id"] == legacy_records


def _planner_client_for_asgi(
    client: TestClient,
    *,
    requested_paths: list[str] | None = None,
) -> TravelPlanPermissionClient:
    base_url = "http://tpp.test"

    def _transport(
        method: str,
        url: str,
        headers: dict[str, str],
        json_body: dict[str, object] | None,
        _timeout: float,
    ) -> PlannerJsonResponse:
        path = url.removeprefix(base_url)
        if requested_paths is not None:
            requested_paths.append(f"{method} {path}")
        response = client.request(method, path, headers=headers, json=json_body)
        try:
            body: object = response.json()
        except ValueError:
            body = response.text
        return PlannerJsonResponse(
            status_code=response.status_code,
            body=body,
            text=response.text,
        )

    return TravelPlanPermissionClient(
        base_url=base_url,
        token="dev-token",
        transport=_transport,
    )


def _proposal_audit_events(audit_path: Path, proposal_id: str) -> list[audit.AuditEvent]:
    audit.get_default_store().close()
    audit.reset_default_store()
    audit_store = audit.SQLiteAuditEventStore(audit_path)
    audit_store.initialize()
    try:
        return [
            event
            for event in audit_store.query()
            if event.target_id == proposal_id
            or event.event_type
            in {
                audit.EVENT_PROPOSAL_SUBMISSION_ATTEMPT,
                audit.EVENT_PROPOSAL_CREATED,
                audit.EVENT_PROPOSAL_STATUS_CHANGE,
            }
        ]
    finally:
        audit_store.close()


@pytest.mark.parametrize(
    ("proposal_id", "expected_segment", "accepted"),
    [
        ("proposal-123", "proposal-123", True),
        ("April 1", "April%201", True),
        ("April #1", "April%20%231", True),
        ("April?v=1", "April%3Fv%3D1", True),
        ("café #1", "caf%C3%A9%20%231", True),
        ("regional/123", None, False),
    ],
    ids=["ordinary", "space", "fragment", "query", "unicode", "slash"],
)
def test_submission_status_and_evaluation_routes_round_trip(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    proposal_id: str,
    expected_segment: str | None,
    accepted: bool,
) -> None:
    _set_runtime_env(monkeypatch, provider="okta")
    state_path = tmp_path / "round-trip-state.sqlite3"
    audit_path = tmp_path / "round-trip-audit.sqlite3"
    monkeypatch.setenv(audit.AUDIT_PATH_ENV_VAR, str(audit_path))

    store = PlannerProposalStore(state_path=state_path)
    trip_plan = _load_fixture("proposal_submission.json")
    request_payload = {
        "trip_id": trip_plan["trip_id"],
        "proposal_id": proposal_id,
        "proposal_version": "proposal-v1",
        "payload": {"selected_options": ["flight-1", "hotel-3"]},
    }

    with TestClient(create_app(store)) as client:
        submit_response = client.post(
            "/api/planner/proposals",
            headers=AUTH_HEADER,
            json={"trip_plan": trip_plan, "request": request_payload},
        )

        if not accepted:
            assert submit_response.status_code == 400
            assert "proposal_id" in submit_response.json()["detail"]
            assert store.proposals_by_execution_id == {}
            assert store.plans_by_trip_id == {}
            assert store.pending_audit_events == []
            assert store.store is not None
            assert store.store.load_snapshot() is None
            assert _proposal_audit_events(audit_path, proposal_id) == []
            return

        assert submit_response.status_code == 200
        submit_payload = submit_response.json()
        submit_contract = PlannerProposalOperationResponse.model_validate(submit_payload)
        execution_id = str(submit_contract.result_payload["execution_id"])
        expected_endpoint = (
            f"GET /api/planner/proposals/{expected_segment}/executions/{execution_id}"
        )
        assert submit_contract.status_endpoint == expected_endpoint
        stored = store.lookup_submission(execution_id, proposal_id=proposal_id)
        assert stored is not None
        assert stored.request.proposal_id == proposal_id

        status_url = submit_contract.status_endpoint.removeprefix("GET ")
        status_response = client.get(status_url, headers=AUTH_HEADER)
        assert status_response.status_code == 200
        status_payload = status_response.json()
        assert status_payload["operation"] == "poll_execution_status"
        assert status_payload["result_payload"]["proposal_id"] == proposal_id
        assert status_payload["result_payload"]["execution_id"] == execution_id
        assert status_payload["proposal_status"]["proposal_id"] == proposal_id
        assert status_payload["proposal_status"]["execution_id"] == execution_id
        assert status_payload["status_endpoint"] == expected_endpoint

        requested_paths: list[str] = []
        planner_client = _planner_client_for_asgi(client, requested_paths=requested_paths)
        polled = planner_client.poll_status(proposal_id=proposal_id, execution_id=execution_id)
        assert requested_paths == [expected_endpoint]
        assert polled.operation == "poll_execution_status"
        assert polled.result_payload == status_payload["result_payload"]
        assert polled.result_payload["proposal_id"] == proposal_id
        assert polled.result_payload["execution_id"] == execution_id
        assert polled.proposal_status is not None
        assert polled.proposal_status.model_dump(mode="json") == status_payload["proposal_status"]
        assert polled.proposal_status.proposal_id == proposal_id
        assert polled.proposal_status.execution_id == execution_id
        assert polled.status_endpoint == expected_endpoint

        evaluation_response = client.get(
            f"/api/planner/executions/{execution_id}/evaluation-result",
            headers=AUTH_HEADER,
        )
        assert evaluation_response.status_code == 200
        evaluation_payload = evaluation_response.json()
        assert evaluation_payload["proposal_id"] == proposal_id
        assert evaluation_payload["execution_id"] == execution_id
        assert evaluation_payload["status_endpoint"] == expected_endpoint


@pytest.mark.parametrize(
    "proposal_id",
    [
        "regional/123",
        "regional\\123",
        "",
        "   ",
        ".",
        "..",
        "proposal\n1",
        "proposal\x001",
    ],
    ids=["slash", "backslash", "empty", "whitespace", "dot", "dotdot", "newline", "nul"],
)
def test_submission_rejects_unsupported_proposal_ids_before_persistence_or_audit(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    proposal_id: str,
) -> None:
    _set_runtime_env(monkeypatch, provider="okta")
    state_path = tmp_path / "rejected-state.sqlite3"
    audit_path = tmp_path / "rejected-audit.sqlite3"
    monkeypatch.setenv(audit.AUDIT_PATH_ENV_VAR, str(audit_path))

    store = PlannerProposalStore(state_path=state_path)
    trip_plan = _load_fixture("proposal_submission.json")
    request_payload = {
        "trip_id": trip_plan["trip_id"],
        "proposal_id": proposal_id,
        "proposal_version": "proposal-v1",
    }

    with TestClient(create_app(store)) as client:
        for service_available in (True, False):
            response = client.post(
                "/api/planner/proposals",
                headers=AUTH_HEADER,
                json={
                    "trip_plan": trip_plan,
                    "request": request_payload | {"service_available": service_available},
                },
            )
            assert response.status_code == 400
            assert "proposal_id" in response.json()["detail"]

    assert store.proposals_by_execution_id == {}
    assert store.plans_by_trip_id == {}
    assert store.pending_audit_events == []
    assert store.store is not None
    assert store.store.load_snapshot() is None
    assert _proposal_audit_events(audit_path, proposal_id) == []


@pytest.mark.parametrize("legacy_id", [False, True], ids=["canonical", "legacy"])
def test_unavailable_proposal_poll_and_retry_are_idempotent_after_restart(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, legacy_id: bool
) -> None:
    _set_runtime_env(monkeypatch)
    state_path = tmp_path / "proposal-state.sqlite3"
    audit_path = tmp_path / "proposal-audit.sqlite3"
    monkeypatch.setenv(audit.AUDIT_PATH_ENV_VAR, str(audit_path))
    trip_plan = _load_fixture("proposal_submission.json")
    departure = date.today() + timedelta(days=45)
    trip_plan.update(
        departure_date=departure.isoformat(),
        return_date=(departure + timedelta(days=2)).isoformat(),
        booking_date=date.today().isoformat(),
        expenses=[
            {
                "category": "airfare",
                "description": "Round-trip economy airfare",
                "amount": "420.50",
                "expense_date": departure.isoformat(),
            }
        ],
    )
    request = {
        "trip_id": trip_plan["trip_id"],
        "proposal_id": "proposal-unavailable",
        "proposal_version": "v1",
        "request_id": "submit-unavailable-proposal",
        "service_available": False,
    }
    submission = {"trip_plan": trip_plan, "request": request}
    with monkeypatch.context() as patch:
        if legacy_id:
            patch.setattr(
                policy_api_module,
                "_stable_operation_id",
                policy_api_module._legacy_stable_operation_id,
            )
        with TestClient(create_app(PlannerProposalStore(state_path=state_path))) as client:
            failed = client.post("/api/planner/proposals", headers=AUTH_HEADER, json=submission)
    unavailable = failed.json()
    execution_id = unavailable["result_payload"]["execution_id"]
    status_url = unavailable["status_endpoint"].removeprefix("GET ")
    evaluation_url = f"/api/planner/executions/{execution_id}/evaluation-result"

    store = PlannerProposalStore(state_path=state_path)
    with TestClient(create_app(store)) as client:
        persisted = store.lookup_submission(execution_id)
        assert persisted is not None
        assert persisted.response.model_dump(mode="json") == unavailable
        assert store.lookup_trip_plan(str(trip_plan["trip_id"])) is None
        polled = client.get(status_url, headers=AUTH_HEADER)
        assert polled.status_code == 200
        poll = polled.json()
        assert poll["submission_status"] == "unavailable"
        assert poll["result_payload"]["queue_state"] == "unavailable"
        assert "approval_state" not in poll["result_payload"]
        assert poll["execution_status"] is None
        assert poll["proposal_status"] is None
        assert poll["retry"]["retryable"] is True
        assert failed.status_code == 503
        assert unavailable["error"]["code"] == "planner_transport_unavailable"
        assert client.get(evaluation_url, headers=AUTH_HEADER).status_code == 404

        retry = {
            "trip_plan": trip_plan,
            "request": request | {"service_available": True},
        }
        accepted = client.post("/api/planner/proposals", headers=AUTH_HEADER, json=retry)
        assert accepted.status_code == 200
        assert accepted.json()["submission_status"] == "pending"
        accepted_execution_id = accepted.json()["result_payload"]["execution_id"]
        assert (accepted_execution_id != execution_id) == legacy_id
        assert accepted.json()["request_id"] == unavailable["request_id"]
        assert (
            client.get(status_url, headers=AUTH_HEADER).json()["result_payload"]["queue_state"]
            == "awaiting_approval"
        )
        assert client.get(evaluation_url, headers=AUTH_HEADER).status_code == 200

    store = PlannerProposalStore(state_path=state_path)
    with TestClient(create_app(store)) as client:
        for payload in (retry, submission):
            replay = client.post("/api/planner/proposals", headers=AUTH_HEADER, json=payload)
            assert replay.status_code == 200
            assert replay.json() == accepted.json()
        assert set(store.proposals_by_execution_id) == {accepted_execution_id}
        assert store.list_manager_reviews() == []

    audit_store = audit.SQLiteAuditEventStore(audit_path)
    audit_store.initialize()
    try:
        events = [
            event for event in audit_store.query() if event.target_id == request["proposal_id"]
        ]
    finally:
        audit_store.close()
    assert [(event.event_type, event.outcome) for event in events] == [
        (audit.EVENT_PROPOSAL_SUBMISSION_ATTEMPT, "unavailable"),
        (audit.EVENT_PROPOSAL_CREATED, audit.OUTCOME_SUCCESS),
        (audit.EVENT_PROPOSAL_STATUS_CHANGE, "submitted"),
    ]


def test_blocked_proposal_submission_replay_after_restart_matches_audit_and_evaluation(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _set_runtime_env(monkeypatch)
    state_path = tmp_path / "blocked-proposal-state.sqlite3"
    audit_path = tmp_path / "blocked-proposal-audit.sqlite3"
    monkeypatch.setenv(audit.AUDIT_PATH_ENV_VAR, str(audit_path))
    trip_plan = _load_fixture("proposal_submission.json")
    departure = date.today() + timedelta(days=45)
    trip_plan.update(
        {
            "departure_date": departure.isoformat(),
            "return_date": (departure + timedelta(days=2)).isoformat(),
            "booking_date": date.today().isoformat(),
            "fare_evidence_attached": False,
        }
    )
    request = {
        "trip_id": trip_plan["trip_id"],
        "proposal_id": "proposal-blocked-audit-restart",
        "proposal_version": "v1",
        "request_id": "submit-blocked-audit-restart",
    }
    submission = {"trip_plan": trip_plan, "request": request}

    def proposal_events() -> list[audit.AuditEvent]:
        with closing(audit.SQLiteAuditEventStore(audit_path)) as audit_store:
            audit_store.initialize()
            return [
                event for event in audit_store.query() if event.target_id == request["proposal_id"]
            ]

    with TestClient(create_app(PlannerProposalStore(state_path=state_path))) as client:
        first = client.post("/api/planner/proposals", headers=AUTH_HEADER, json=submission)
        assert first.status_code == 200
        blocked = first.json()
        assert blocked["submission_status"] == "failed"
        assert blocked["result_payload"]["queue_state"] == "blocked_by_policy"
        execution_id = blocked["result_payload"]["execution_id"]
        status_url = blocked["status_endpoint"].removeprefix("GET ")
        status_response = client.get(status_url, headers=AUTH_HEADER)
        assert status_response.status_code == 200
        status = status_response.json()
        assert status["submission_status"] == "failed"
        assert status["result_payload"]["queue_state"] == "blocked_by_policy"
        evaluation_url = f"/api/planner/executions/{execution_id}/evaluation-result"
        evaluation_response = client.get(evaluation_url, headers=AUTH_HEADER)
        assert evaluation_response.status_code == 200
        evaluation = evaluation_response.json()
        assert evaluation["outcome"] == "non_compliant"
        assert any(issue["code"] == "fare_evidence" for issue in evaluation["blocking_issues"])

    events = proposal_events()
    assert len(events) == 1
    assert events[0].event_type == audit.EVENT_PROPOSAL_SUBMISSION_ATTEMPT
    assert events[0].outcome == "blocked_by_policy"
    assert events[0].metadata["execution_id"] == execution_id
    assert "fare_evidence" in events[0].metadata["blocking_codes"]

    store = PlannerProposalStore(state_path=state_path)
    with TestClient(create_app(store)) as client:
        stored = store.lookup_submission(execution_id, proposal_id=request["proposal_id"])
        assert stored is not None
        assert stored.response.model_dump(mode="json") == blocked
        replay = client.post("/api/planner/proposals", headers=AUTH_HEADER, json=submission)
        assert replay.status_code == 200
        assert replay.json() == blocked
        replayed_status_response = client.get(status_url, headers=AUTH_HEADER)
        assert replayed_status_response.status_code == 200
        replayed_status = replayed_status_response.json()
        assert replayed_status["submission_status"] == status["submission_status"]
        assert replayed_status["result_payload"] == status["result_payload"]
        replayed_evaluation = client.get(evaluation_url, headers=AUTH_HEADER)
        assert replayed_evaluation.status_code == 200
        replayed_result = replayed_evaluation.json()
        # This projection sets its generation time on each HTTP read.
        del replayed_result["generated_at"], evaluation["generated_at"]
        assert replayed_result == evaluation

    assert proposal_events() == events


def test_readyz_reports_invalid_oidc_provider(monkeypatch) -> None:
    _set_runtime_env(monkeypatch, provider="github")

    client = TestClient(create_app())

    response = client.get("/readyz")

    assert response.status_code == 503
    payload = response.json()
    assert payload["status"] == "misconfigured"
    assert payload["config"]["missing_config"] == []
    assert payload["config"]["invalid_config"] == ["TPP_OIDC_PROVIDER"]


def test_readyz_reports_oidc_provider_placeholder_overrides(monkeypatch) -> None:
    monkeypatch.setenv("TPP_BASE_URL", "http://127.0.0.1:8000")
    monkeypatch.setenv("TPP_OIDC_PROVIDER", "okta")
    monkeypatch.setenv("TPP_AUTH_MODE", "oidc")
    monkeypatch.setenv("TPP_OIDC_AUDIENCE", "trip-planner")
    monkeypatch.delenv("TPP_OIDC_ISSUER", raising=False)
    monkeypatch.delenv("TPP_OIDC_JWKS_URL", raising=False)

    client = TestClient(create_app())
    response = client.get("/readyz")

    assert response.status_code == 503
    payload = response.json()
    assert payload["status"] == "misconfigured"
    assert payload["config"]["missing_config"] == [
        "TPP_OIDC_ISSUER",
        "TPP_OIDC_JWKS_URL",
    ]


def test_planner_routes_require_bearer_token(monkeypatch) -> None:
    _set_runtime_env(monkeypatch)
    client = TestClient(create_app())
    trip_plan = _load_fixture("proposal_submission.json")
    snapshot_request = _load_fixture("policy_snapshot_request.json")

    missing = client.request(
        "GET",
        "/api/planner/policy-snapshot",
        json={"trip_plan": trip_plan, "request": snapshot_request},
    )
    invalid = client.request(
        "GET",
        "/api/planner/policy-snapshot",
        headers={"Authorization": "Bearer nope"},
        json={"trip_plan": trip_plan, "request": snapshot_request},
    )

    assert missing.status_code == 401
    assert missing.json()["detail"] == "Missing bearer token."
    assert invalid.status_code == 403
    assert invalid.json()["detail"] == "Invalid bearer token."


def test_planner_route_audit_events_include_route_identifier(monkeypatch, tmp_path) -> None:
    _set_runtime_env(monkeypatch)
    store_path = tmp_path / "audit.sqlite3"
    monkeypatch.setenv(audit.AUDIT_PATH_ENV_VAR, str(store_path))
    client = TestClient(create_app())
    trip_plan = _load_fixture("proposal_submission.json")
    snapshot_request = _load_fixture("policy_snapshot_request.json")

    response = client.request(
        "GET",
        "/api/planner/policy-snapshot",
        headers=AUTH_HEADER,
        json={"trip_plan": trip_plan, "request": snapshot_request},
    )

    assert response.status_code == 200
    audit.get_default_store().close()
    audit.reset_default_store()
    store = audit.SQLiteAuditEventStore(store_path)
    store.initialize()
    try:
        rows = list(store.query(event_type=audit.EVENT_AUTH_REQUEST))
    finally:
        store.close()
    assert [row.target_id for row in rows] == ["GET /api/planner/policy-snapshot"]


def test_bootstrap_token_allows_planner_routes(monkeypatch) -> None:
    _set_bootstrap_runtime_env(monkeypatch)
    client = TestClient(create_app())
    trip_plan = _load_fixture("proposal_submission.json")
    snapshot_request = _load_fixture("policy_snapshot_request.json")
    token = mint_bootstrap_token(
        subject="trip-planner-preview",
        permissions=(Permission.VIEW, Permission.CREATE),
        provider="google",
        secret="bootstrap-secret-123",
        expires_in_seconds=600,
    )

    response = client.request(
        "GET",
        "/api/planner/policy-snapshot",
        headers={"Authorization": f"Bearer {token}"},
        json={"trip_plan": trip_plan, "request": snapshot_request},
    )

    assert response.status_code == 200


def test_oidc_token_allows_planner_routes(monkeypatch) -> None:
    _set_oidc_runtime_env(monkeypatch)
    client = TestClient(create_app())
    trip_plan = _load_fixture("proposal_submission.json")
    snapshot_request = _load_fixture("policy_snapshot_request.json")

    response = client.request(
        "GET",
        "/api/planner/policy-snapshot",
        headers=_oidc_auth_header(monkeypatch),
        json={"trip_plan": trip_plan, "request": snapshot_request},
    )

    assert response.status_code == 200


def test_oidc_token_fetches_jwks_over_http(monkeypatch) -> None:
    _set_oidc_runtime_env(monkeypatch)
    monkeypatch.setattr(planner_auth, "_JWKS_CACHE", {})
    token, jwks = _build_oidc_token_and_jwks()
    with _serve_jwks(jwks) as jwks_url:
        monkeypatch.setenv("TPP_OIDC_JWKS_URL", jwks_url)
        client = TestClient(create_app())
        trip_plan = _load_fixture("proposal_submission.json")
        snapshot_request = _load_fixture("policy_snapshot_request.json")

        response = client.request(
            "GET",
            "/api/planner/policy-snapshot",
            headers={"Authorization": f"Bearer {token}"},
            json={"trip_plan": trip_plan, "request": snapshot_request},
        )

    assert response.status_code == 200


def test_oidc_invalid_audience_returns_structured_bearer_error(monkeypatch) -> None:
    _set_oidc_runtime_env(monkeypatch)
    client = TestClient(create_app())
    trip_plan = _load_fixture("proposal_submission.json")
    snapshot_request = _load_fixture("policy_snapshot_request.json")

    response = client.request(
        "GET",
        "/api/planner/policy-snapshot",
        headers=_oidc_auth_header(monkeypatch, audience="wrong-audience"),
        json={"trip_plan": trip_plan, "request": snapshot_request},
    )

    assert response.status_code == 401
    assert response.headers["www-authenticate"] == 'Bearer error="invalid_token"'
    assert response.json()["detail"]["error_code"] == "invalid_token"


def test_oidc_unsupported_algorithm_returns_structured_bearer_error(
    monkeypatch,
) -> None:
    _set_oidc_runtime_env(monkeypatch)
    monkeypatch.setattr(planner_auth, "_JWKS_CACHE", {})
    token = jwt.encode(
        {
            "iss": "https://accounts.google.com",
            "aud": "trip-planner",
            "sub": "planner@example.com",
            "exp": datetime.now(UTC) + timedelta(minutes=10),
            "nbf": datetime.now(UTC) - timedelta(seconds=5),
        },
        "shared-secret",
        algorithm="HS256",
        headers={"kid": "planner-key"},
    )
    monkeypatch.setattr(
        planner_auth,
        "_fetch_jwks_document",
        lambda _url: {"keys": [{"kid": "planner-key", "kty": "oct", "alg": "HS256"}]},
    )
    client = TestClient(create_app())
    trip_plan = _load_fixture("proposal_submission.json")
    snapshot_request = _load_fixture("policy_snapshot_request.json")

    response = client.request(
        "GET",
        "/api/planner/policy-snapshot",
        headers={"Authorization": f"Bearer {token}"},
        json={"trip_plan": trip_plan, "request": snapshot_request},
    )

    assert response.status_code == 401
    assert response.headers["www-authenticate"] == 'Bearer error="invalid_token"'
    assert response.json()["detail"]["error_code"] == "invalid_token"


def test_oidc_jwks_fetch_failure_returns_structured_bearer_error(monkeypatch) -> None:
    _set_oidc_runtime_env(monkeypatch)
    monkeypatch.setattr(planner_auth, "_JWKS_CACHE", {})
    token, _jwks = _build_oidc_token_and_jwks()
    monkeypatch.setenv("TPP_OIDC_JWKS_URL", "http://127.0.0.1:1/jwks.json")
    client = TestClient(create_app())
    trip_plan = _load_fixture("proposal_submission.json")
    snapshot_request = _load_fixture("policy_snapshot_request.json")

    response = client.request(
        "GET",
        "/api/planner/policy-snapshot",
        headers={"Authorization": f"Bearer {token}"},
        json={"trip_plan": trip_plan, "request": snapshot_request},
    )

    assert response.status_code == 401
    assert response.headers["www-authenticate"] == 'Bearer error="invalid_token"'
    assert response.json()["detail"]["error_code"] == "invalid_token"


def test_oidc_malformed_jwk_returns_structured_bearer_error(monkeypatch) -> None:
    _set_oidc_runtime_env(monkeypatch)
    monkeypatch.setattr(planner_auth, "_JWKS_CACHE", {})
    token, _jwks = _build_oidc_token_and_jwks()
    monkeypatch.setattr(
        planner_auth,
        "_fetch_jwks_document",
        lambda _url: {"keys": [{"kid": "planner-key", "kty": "RSA", "alg": "RS256"}]},
    )
    client = TestClient(create_app())
    trip_plan = _load_fixture("proposal_submission.json")
    snapshot_request = _load_fixture("policy_snapshot_request.json")

    response = client.request(
        "GET",
        "/api/planner/policy-snapshot",
        headers={"Authorization": f"Bearer {token}"},
        json={"trip_plan": trip_plan, "request": snapshot_request},
    )

    assert response.status_code == 401
    assert response.headers["www-authenticate"] == 'Bearer error="invalid_token"'
    assert response.json()["detail"]["error_code"] == "invalid_token"


def test_readyz_reports_missing_oidc_audience(monkeypatch) -> None:
    _set_oidc_runtime_env(monkeypatch)
    monkeypatch.delenv("TPP_OIDC_AUDIENCE")

    client = TestClient(create_app())
    response = client.get("/readyz")

    assert response.status_code == 503
    assert response.json()["config"]["missing_config"] == ["TPP_OIDC_AUDIENCE"]


def test_readyz_reports_conflicting_oidc_role_map_sources(monkeypatch, tmp_path: Path) -> None:
    _set_oidc_runtime_env(monkeypatch)
    role_map_file = tmp_path / "oidc-role-map.json"
    role_map_file.write_text('{"sub:planner@example.com":"approver"}', encoding="utf-8")
    monkeypatch.setenv("TPP_OIDC_ROLE_MAP", '{"sub:planner@example.com":"traveler"}')
    monkeypatch.setenv("TPP_OIDC_ROLE_MAP_FILE", str(role_map_file))

    client = TestClient(create_app())
    response = client.get("/readyz")

    assert response.status_code == 503
    payload = response.json()
    assert payload["status"] == "misconfigured"
    assert payload["config"]["missing_config"] == []
    assert payload["config"]["invalid_config"] == [
        "TPP_OIDC_ROLE_MAP",
        "TPP_OIDC_ROLE_MAP_FILE",
    ]
    assert payload["config"]["oidc_role_map_configured"] is True


def test_planner_route_returns_503_when_oidc_role_map_sources_conflict(
    monkeypatch, tmp_path: Path
) -> None:
    _set_oidc_runtime_env(monkeypatch)
    role_map_file = tmp_path / "oidc-role-map.json"
    role_map_file.write_text('{"sub:planner@example.com":"approver"}', encoding="utf-8")
    monkeypatch.setenv("TPP_OIDC_ROLE_MAP", '{"sub:planner@example.com":"traveler"}')
    monkeypatch.setenv("TPP_OIDC_ROLE_MAP_FILE", str(role_map_file))

    client = TestClient(create_app())
    trip_plan = _load_fixture("proposal_submission.json")
    snapshot_request = _load_fixture("policy_snapshot_request.json")

    response = client.request(
        "GET",
        "/api/planner/policy-snapshot",
        headers={"Authorization": "Bearer dev-token"},
        json={"trip_plan": trip_plan, "request": snapshot_request},
    )

    assert response.status_code == 503
    assert response.json()["detail"] == "Planner auth config is not ready."


def test_oidc_http_401_contract_includes_message_and_bearer_challenge(
    monkeypatch,
) -> None:
    _set_oidc_runtime_env(monkeypatch)
    client = TestClient(create_app())
    trip_plan = _load_fixture("proposal_submission.json")
    snapshot_request = _load_fixture("policy_snapshot_request.json")

    response = client.request(
        "GET",
        "/api/planner/policy-snapshot",
        headers=_oidc_auth_header(monkeypatch, audience="wrong-audience"),
        json={"trip_plan": trip_plan, "request": snapshot_request},
    )

    assert response.status_code == 401
    assert response.headers["www-authenticate"] == 'Bearer error="invalid_token"'
    assert response.json()["detail"] == {
        "error_code": "invalid_token",
        "message": "OIDC bearer token audience is invalid.",
    }


def test_oidc_http_401_contract_for_malformed_token_includes_bearer_challenge(
    monkeypatch,
) -> None:
    _set_oidc_runtime_env(monkeypatch)
    client = TestClient(create_app())
    trip_plan = _load_fixture("proposal_submission.json")
    snapshot_request = _load_fixture("policy_snapshot_request.json")

    response = client.request(
        "GET",
        "/api/planner/policy-snapshot",
        headers={"Authorization": "Bearer not-a-jwt"},
        json={"trip_plan": trip_plan, "request": snapshot_request},
    )

    assert response.status_code == 401
    assert response.headers["www-authenticate"] == 'Bearer error="invalid_token"'
    assert response.json()["detail"] == {
        "error_code": "invalid_token",
        "message": "OIDC bearer token is malformed.",
    }


def test_bootstrap_token_rejects_missing_create_permission(monkeypatch) -> None:
    _set_bootstrap_runtime_env(monkeypatch)
    client = TestClient(create_app())
    trip_plan = _load_fixture("proposal_submission.json")
    token = mint_bootstrap_token(
        subject="trip-planner-preview",
        permissions=(Permission.VIEW,),
        provider="google",
        secret="bootstrap-secret-123",
        expires_in_seconds=600,
    )
    request_payload = {
        "trip_id": trip_plan["trip_id"],
        "proposal_id": "proposal-123",
        "proposal_version": "proposal-v1",
        "payload": {"selected_options": ["flight-1", "hotel-3"]},
    }

    response = client.post(
        "/api/planner/proposals",
        headers={"Authorization": f"Bearer {token}"},
        json={"trip_plan": trip_plan, "request": request_payload},
    )

    assert response.status_code == 403
    assert "does not grant 'create'" in response.json()["detail"]


def test_main_fails_fast_when_runtime_is_misconfigured(monkeypatch, capsys) -> None:
    monkeypatch.delenv("TPP_BASE_URL", raising=False)
    monkeypatch.delenv("TPP_ACCESS_TOKEN", raising=False)
    monkeypatch.delenv("TPP_OIDC_PROVIDER", raising=False)
    monkeypatch.delenv("TPP_AUTH_MODE", raising=False)
    monkeypatch.delenv("TPP_BOOTSTRAP_SIGNING_SECRET", raising=False)

    exit_code = main([])
    assert exit_code == 1
    assert "missing:" in capsys.readouterr().err


def test_snapshot_route_returns_bad_request_for_contract_mismatch(
    monkeypatch, tmp_path: Path
) -> None:
    """A rejected body request must not replace a previously accepted trip-ID cache entry."""
    _set_runtime_env(monkeypatch)
    state_path = tmp_path / "snapshot-mismatch.sqlite3"
    store = PlannerProposalStore(state_path=state_path)
    client = TestClient(create_app(store))
    trip_plan = _load_fixture("proposal_submission.json")
    snapshot_request = _load_fixture("policy_snapshot_request.json")
    trip_id = str(trip_plan["trip_id"])

    seed = client.request(
        "GET",
        "/api/planner/policy-snapshot",
        headers=AUTH_HEADER,
        json={"trip_plan": trip_plan, "request": snapshot_request},
    )
    assert seed.status_code == 200
    baseline_payload = seed.json()
    baseline_plan = store.lookup_trip_plan(trip_id)
    assert baseline_plan is not None

    changed_plan = deepcopy(trip_plan)
    changed_plan["purpose"] = "Changed evidence must not persist on contract mismatch"
    bad_request = deepcopy(snapshot_request)
    bad_request["trip_id"] = "trip-mismatch"

    rejected = client.request(
        "GET",
        "/api/planner/policy-snapshot",
        headers=AUTH_HEADER,
        json={"trip_plan": changed_plan, "request": bad_request},
    )

    assert rejected.status_code == 400
    assert "trip_id" in rejected.json()["detail"]

    lookup = client.get(
        "/api/planner/policy-snapshot",
        params={"trip_id": trip_id},
        headers=AUTH_HEADER,
    )
    assert lookup.status_code == 200
    lookup_payload = lookup.json()
    assert lookup_payload["policy_status"] == baseline_payload["policy_status"]
    assert lookup_payload["versioning"]["etag"] == baseline_payload["versioning"]["etag"]
    assert store.lookup_trip_plan(trip_id).model_dump(mode="json") == baseline_plan.model_dump(
        mode="json"
    )

    store.close()
    reopened = PlannerProposalStore(state_path=state_path)
    reopened_client = TestClient(create_app(reopened))
    lookup_after_reopen = reopened_client.get(
        "/api/planner/policy-snapshot",
        params={"trip_id": trip_id},
        headers=AUTH_HEADER,
    )
    assert lookup_after_reopen.status_code == 200
    reopened_payload = lookup_after_reopen.json()
    assert reopened_payload["policy_status"] == baseline_payload["policy_status"]
    assert reopened_payload["versioning"]["etag"] == baseline_payload["versioning"]["etag"]
    assert reopened.lookup_trip_plan(trip_id).model_dump(mode="json") == baseline_plan.model_dump(
        mode="json"
    )


def test_snapshot_route_rejected_first_request_leaves_trip_unknown(
    monkeypatch, tmp_path: Path
) -> None:
    _set_runtime_env(monkeypatch)
    state_path = tmp_path / "snapshot-rejected-first.sqlite3"
    store = PlannerProposalStore(state_path=state_path)
    client = TestClient(create_app(store))
    trip_plan = _load_fixture("proposal_submission.json")
    snapshot_request = _load_fixture("policy_snapshot_request.json")
    trip_id = str(trip_plan["trip_id"])
    bad_request = deepcopy(snapshot_request)
    bad_request["trip_id"] = "trip-mismatch"

    rejected = client.request(
        "GET",
        "/api/planner/policy-snapshot",
        headers=AUTH_HEADER,
        json={"trip_plan": trip_plan, "request": bad_request},
    )

    assert rejected.status_code == 400
    assert "trip_id" in rejected.json()["detail"]
    assert store.lookup_trip_plan(trip_id) is None

    lookup = client.get(
        "/api/planner/policy-snapshot",
        params={"trip_id": trip_id},
        headers=AUTH_HEADER,
    )
    assert lookup.status_code == 404


def test_snapshot_route_matching_id_update_changes_guidance_and_etag(
    monkeypatch, tmp_path: Path
) -> None:
    _set_runtime_env(monkeypatch)
    state_path = tmp_path / "snapshot-matching-update.sqlite3"
    store = PlannerProposalStore(state_path=state_path)
    client = TestClient(create_app(store))
    trip_plan = _load_fixture("proposal_submission.json")
    snapshot_request = _load_fixture("policy_snapshot_request.json")
    trip_id = str(trip_plan["trip_id"])

    seed = client.request(
        "GET",
        "/api/planner/policy-snapshot",
        headers=AUTH_HEADER,
        json={"trip_plan": trip_plan, "request": snapshot_request},
    )
    assert seed.status_code == 200
    baseline_payload = seed.json()
    baseline_trigger_codes = [trigger["code"] for trigger in baseline_payload["approval_triggers"]]

    updated_plan = deepcopy(trip_plan)
    updated_plan["fare_evidence_attached"] = False

    update = client.request(
        "GET",
        "/api/planner/policy-snapshot",
        headers=AUTH_HEADER,
        json={"trip_plan": updated_plan, "request": snapshot_request},
    )
    assert update.status_code == 200
    updated_payload = update.json()
    updated_trigger_codes = [trigger["code"] for trigger in updated_payload["approval_triggers"]]
    assert updated_trigger_codes != baseline_trigger_codes
    assert "fare_evidence" in updated_trigger_codes
    assert updated_payload["versioning"]["etag"] != baseline_payload["versioning"]["etag"]
    assert store.lookup_trip_plan(trip_id).fare_evidence_attached is False


def test_portal_home_and_request_form_render() -> None:
    client = TestClient(create_app())

    home = client.get("/portal")
    form = client.get("/portal/draft/new")

    assert home.status_code == 200
    assert "Travel Request Portal" in home.text
    assert form.status_code == 200
    assert 'data-template="draft-entry"' in form.text
    assert "Draft a travel request through the real service runtime." in form.text


def test_draft_entry_form_get_stays_lightweight() -> None:
    client = TestClient(create_app())

    response = client.get("/portal/draft/new?traveler_name=Alex+Rivera")

    assert response.status_code == 200
    assert 'value="Alex Rivera"' not in response.text
    assert "Generated artifacts" not in response.text
    assert "Policy check" not in response.text
    for jargon in _REVIEW_SUMMARY_INTERNAL_JARGON:
        assert jargon not in response.text


def test_trip_planner_handoff_prefills_form_without_url_data(monkeypatch) -> None:
    _set_runtime_env(monkeypatch)
    client = TestClient(create_app(PlannerProposalStore()))

    response = client.post(
        "/portal/handoff",
        data={
            "business_purpose": "Washington client visit",
            "city_state": "Washington DC",
            "depart_date": "2026-10-14",
            "return_date": "2026-10-16",
            "notes": "Prepared from trip-planner scenario Washington runtime bundle.",
        },
    )

    assert response.status_code == 200
    assert 'action="/portal/handoff/draft"' in response.text
    assert "Complete the organization details" in response.text
    assert "Washington client visit" in response.text
    assert 'value="Washington DC"' in response.text
    cookie = response.headers["set-cookie"]
    assert "tpp_portal_handoff=" in cookie
    assert "HttpOnly" in cookie
    assert "SameSite=lax" in cookie


def test_trip_planner_handoff_can_review_and_download_but_not_submit(
    monkeypatch,
) -> None:
    _set_runtime_env(monkeypatch)
    store = PlannerProposalStore()
    client = TestClient(create_app(store))
    prefill = client.post(
        "/portal/handoff",
        data={"business_purpose": "Washington client visit"},
    )
    assert prefill.status_code == 200

    review = client.post(
        "/portal/handoff/draft",
        data=_portal_form_payload(),
        follow_redirects=True,
    )

    assert review.status_code == 200
    assert 'data-template="review-summary"' in review.text
    assert "trip-planner-handoff" in review.text
    assert "Signed in via Trip Planner handoff" in review.text
    assert "Generated artifacts" in review.text
    for jargon in _REVIEW_SUMMARY_INTERNAL_JARGON:
        assert jargon not in review.text
    assert "Submit request" not in review.text
    assert "Screenshot or fare evidence must be attached" not in review.text
    assert "Provide at least 2 comparable hotel rates" not in review.text
    match = re.search(r"/portal/review/([^/]+)/artifacts/itinerary", review.text)
    assert match is not None
    draft_id = match.group(1)
    itinerary = client.get(f"/portal/review/{draft_id}/artifacts/itinerary")
    submit = client.post(
        f"/portal/review/{draft_id}/submit",
        follow_redirects=False,
    )

    assert itinerary.status_code == 200
    assert itinerary.content.startswith(b"PK")
    assert submit.status_code == 401
    assert store.lookup_portal_draft(draft_id) is not None


@pytest.mark.parametrize("scheme", ["http", "https"])
def test_direct_draft_scoped_review_session(monkeypatch, scheme) -> None:
    from travel_plan_permission import portal_handoff

    _set_runtime_env(monkeypatch)
    store = PlannerProposalStore()
    other = store.save_portal_draft(_portal_form_payload())
    client = TestClient(create_app(store), base_url=f"{scheme}://testserver")
    issued_at = 2_000_000_000
    monkeypatch.setattr(portal_handoff.time, "time", lambda: issued_at)

    review = client.post("/portal/draft", data=_portal_form_payload(), follow_redirects=True)

    assert review.status_code == 200
    assert 'data-template="review-summary"' in review.text
    assert len(review.history) == 1
    assert review.history[0].status_code == 303
    assert "?" not in str(review.url)
    draft_id = review.url.path.rsplit("/", 1)[-1]
    cookie = review.history[0].headers["set-cookie"]
    assert "HttpOnly" in cookie
    assert "SameSite=lax" in cookie
    assert "Path=/portal" in cookie
    assert "Max-Age=900" in cookie
    assert ("Secure" in cookie) == (scheme == "https")
    assert "Submit request" not in review.text
    assert client.get(f"/portal/review/{other.draft_id}").status_code == 401
    assert client.post(f"/portal/review/{draft_id}/submit").status_code == 401
    assert client.get("/portal/manager/reviews").status_code == 401
    store.create_exception_request(
        draft_id,
        http_service.ExceptionRequest(
            type=http_service.ExceptionType.ADVANCE_BOOKING,
            justification="Need to lock in the only compliant conference fare. " * 2,
            requestor="traveler-1",
            amount="6000",
        ),
    )
    exceptions_before = [item.model_dump() for item in store.list_exception_requests(draft_id)]
    create_exception = client.post(
        f"/portal/review/{draft_id}/exceptions",
        data={
            "exception_type": "advance_booking",
            "amount": "6000",
            "justification": "Need to lock in the only compliant conference fare. " * 2,
            "supporting_doc": "docs/approval-workflow.md",
        },
        follow_redirects=False,
    )
    assert create_exception.status_code == 401
    assert [
        item.model_dump() for item in store.list_exception_requests(draft_id)
    ] == exceptions_before
    for decision in ("approve", "reject"):
        decide_exception = client.post(
            f"/portal/admin/exceptions/{draft_id}/0/decision?actor_role=approver",
            data={
                "actor_id": "forged-approver",
                "decision": decision,
                "notes": "Cookie only.",
            },
            follow_redirects=False,
        )
        assert decide_exception.status_code == 401
        assert [
            item.model_dump() for item in store.list_exception_requests(draft_id)
        ] == exceptions_before
    # The existing view capability permits only this draft's preview artifacts.
    artifact = client.get(f"/portal/review/{draft_id}/artifacts/itinerary")
    assert artifact.status_code == 200
    assert artifact.content.startswith(b"PK")
    assert store.lookup_portal_draft(draft_id) is not None

    monkeypatch.setattr(portal_handoff.time, "time", lambda: issued_at + 901)
    assert client.get(review.url).status_code == 401
    assert client.get(f"/portal/review/{draft_id}/artifacts/itinerary").status_code == 401


@pytest.mark.parametrize("secret", ["", "too-short"])
def test_direct_draft_signing_failure_preserves_form_without_saving(monkeypatch, secret) -> None:
    _set_runtime_env(monkeypatch)
    monkeypatch.setenv("TPP_HANDOFF_SIGNING_SECRET", secret)
    store = PlannerProposalStore()
    client = TestClient(create_app(store))

    response = client.post("/portal/draft", data=_portal_form_payload())

    assert response.status_code == 503
    assert response.headers["content-type"].startswith("text/html")
    assert "Your draft has not been saved" in response.text
    assert 'role="alert"' in response.text
    assert 'action="/portal/draft"' in response.text
    assert 'value="Alex Rivera"' in response.text
    assert "Save draft and review" in response.text
    assert "set-cookie" not in response.headers
    assert store.portal_drafts_by_id == {}

    monkeypatch.setenv("TPP_HANDOFF_SIGNING_SECRET", "restored-test-signing-secret")
    retry = client.post("/portal/draft", data=_portal_form_payload(), follow_redirects=True)
    assert retry.status_code == 200
    assert 'data-template="review-summary"' in retry.text
    assert len(store.portal_drafts_by_id) == 1


@pytest.fixture
def expense_auth_header(monkeypatch, tmp_path) -> dict[str, str]:
    receipt = tmp_path / "receipts" / "hotel-folio.pdf"
    receipt.parent.mkdir()
    receipt.write_bytes(b"fixture receipt")
    monkeypatch.setenv("TPP_RECEIPT_MODE", "local-reference")
    monkeypatch.setenv("TPP_RECEIPT_ROOT", str(tmp_path))
    _set_bootstrap_runtime_env(monkeypatch)
    return _bootstrap_auth_header(
        subject="expense-operator",
        permissions=(Permission.VIEW, Permission.CREATE, Permission.EXPORT),
    )


@pytest.mark.parametrize(
    "permissions",
    [
        None,
        (Permission.VIEW,),
        (Permission.CREATE,),
        (Permission.EXPORT,),
        tuple(Permission),
    ],
    ids=["anonymous", "view-only", "create-only", "export-only", "all-permissions"],
)
@pytest.mark.usefixtures("expense_auth_header")
def test_expense_routes_enforce_permissions(monkeypatch, permissions) -> None:
    _set_bootstrap_runtime_env(monkeypatch)
    store = PlannerProposalStore()
    _seed_manager_review(store)
    draft = store.save_expense_draft(_expense_form_payload())
    client = TestClient(create_app(store))
    headers = (
        _bootstrap_auth_header(subject="expense-accountant", permissions=permissions)
        if permissions is not None
        else {}
    )
    routes = [
        ("POST", "/portal/expenses/review", Permission.CREATE, 303),
        ("GET", f"/portal/expenses/{draft.draft_id}", Permission.VIEW, 200),
        (
            "GET",
            f"/portal/expenses/{draft.draft_id}/artifacts/expense-csv",
            Permission.EXPORT,
            200,
        ),
        (
            "GET",
            f"/portal/expenses/{draft.draft_id}/artifacts/expense-xlsx",
            Permission.EXPORT,
            200,
        ),
    ]
    for method, path, required, success_status in routes:
        allowed = permissions is not None and required in permissions
        before = store._serialize_state()
        events_before = list(store.security.audit_log.events)
        with monkeypatch.context() as denied_guard:
            if not allowed:

                def unexpected_draft_access(*_args, **_kwargs):
                    pytest.fail("Denied expense operation accessed draft state")

                for operation in (
                    "lookup_expense_draft",
                    "save_expense_draft",
                    "cache_expense_artifacts",
                ):
                    denied_guard.setattr(store, operation, unexpected_draft_access)
            response = client.request(
                method,
                path,
                headers=headers,
                data=_expense_form_payload() if method == "POST" else None,
                follow_redirects=False,
            )
        expected = success_status if allowed else (401 if permissions is None else 403)
        assert response.status_code == expected, (method, path, response.text)
        if not allowed:
            assert store._serialize_state() == before
            assert store.security.audit_log.events == events_before
        elif required == Permission.EXPORT:
            event = store.security.audit_log.events[-1]
            assert event.event_type == AuditEventType.EXPORT
            assert event.actor == "expense-accountant"
            assert event.subject == draft.draft_id
            assert event.outcome == "artifact_downloaded"
            assert event.metadata == {
                "artifact": path.rsplit("/", 1)[-1],
                "provider": "google",
                "permissions": sorted(permission.value for permission in permissions),
            }
            if path.endswith("expense-csv"):
                assert b"date,vendor,amount,category,cost_center,receipt_link" in response.content
            else:
                assert response.content.startswith(b"PK")

    # Permission does not bypass the approved-request linkage contract.
    if permissions is not None and Permission.CREATE in permissions:
        before = store._serialize_state()
        invalid = {**_expense_form_payload(), "approved_request_id": "unknown-request"}
        response = client.post("/portal/expenses/review", data=invalid, headers=headers)
        assert response.status_code == 404
        assert "was not found" in response.text
        assert store._serialize_state() == before
    if permissions is not None and Permission.EXPORT in permissions:
        _seed_manager_review(store, status=http_service.ReviewStatus.REJECTED)
        events_before = list(store.security.audit_log.events)
        for artifact_name in ("expense-csv", "expense-xlsx"):
            response = client.get(
                f"/portal/expenses/{draft.draft_id}/artifacts/{artifact_name}",
                headers=headers,
            )
            assert response.status_code == 403
            assert "not approved" in response.json()["detail"]
        assert store.security.audit_log.events == events_before


def test_expense_portal_form_renders() -> None:
    client = TestClient(create_app())

    response = client.get("/portal/expenses/new")

    assert response.status_code == 200
    assert "Prepare an expense report from an approved request." in response.text
    assert "Receipt intake" in response.text
    assert 'name="expense_currency"' in response.text
    assert '<option value="USD"' in response.text
    assert '<option value="CAD"' in response.text
    assert "Manager review ID" in response.text
    assert "Request ID" in response.text
    assert "req-" in response.text


@pytest.mark.parametrize("approved_request_id", ["REQ-410", "REQ-UNKNOWN"])
def test_expense_portal_400_rerender_preserves_submitted_currency(
    expense_auth_header,
    approved_request_id: str,
) -> None:
    store = PlannerProposalStore()
    _seed_manager_review(store)
    client = TestClient(create_app(store), headers=expense_auth_header)

    for submitted, expected in (("eur", "EUR"), ("jpy", "JPY")):
        payload = {
            **_expense_form_payload(),
            "expense_currency": submitted,
            "approved_request_id": approved_request_id,
        }
        del payload["traveler_name"]

        response = client.post("/portal/expenses/review", data=payload)

        assert response.status_code == 400
        assert re.search(rf'<option value="{expected}"\s+selected', response.text)
        assert not re.search(r'<option value="USD"\s+selected', response.text)


def test_expense_portal_review_surfaces_missing_receipt_warning(
    expense_auth_header,
) -> None:
    store = PlannerProposalStore()
    _seed_manager_review(store)
    client = TestClient(create_app(store), headers=expense_auth_header)
    payload = _expense_form_payload()
    payload.pop("receipt_file_reference")
    payload.pop("receipt_file_size_bytes")
    payload.pop("receipt_total")
    payload.pop("receipt_date")
    payload.pop("receipt_vendor")
    payload.pop("receipt_ocr_text")

    response = client.post(
        "/portal/expenses/review",
        data=payload,
        follow_redirects=True,
    )

    assert response.status_code == 200
    assert (
        "Receipt missing: reviewers should hold reimbursement until the traveler uploads support."
        in response.text
    )
    assert "Download CSV" in response.text
    assert store.expense_drafts_by_id


@pytest.mark.parametrize(
    ("description", "amount"),
    [
        ("Hotel bar wine and liquor", "19.00"),
        ("Personal spa massage", "45.00"),
    ],
)
def test_expense_review_blocks_non_reimbursable_items(
    expense_auth_header,
    description: str,
    amount: str,
) -> None:
    store = PlannerProposalStore()
    _seed_manager_review(store)
    client = TestClient(create_app(store), headers=expense_auth_header)
    payload = _expense_form_payload()
    payload["expense_description"] = description
    payload["expense_amount"] = amount
    payload["receipt_total"] = amount

    response = client.post("/portal/expenses/review", data=payload, follow_redirects=False)

    assert response.status_code == 400
    body = html.unescape(response.text)
    assert "non_reimbursable" in body.lower()
    assert "Policy block (non_reimbursable)" in body
    assert "auto_approved" not in body
    assert "flagged" in body
    assert "Download CSV" not in body
    assert not store.expense_drafts_by_id

    draft = store.save_expense_draft(payload)
    csv_export = client.get(f"/portal/expenses/{draft.draft_id}/artifacts/expense-csv")
    excel_export = client.get(f"/portal/expenses/{draft.draft_id}/artifacts/expense-xlsx")

    assert csv_export.status_code == 400
    assert excel_export.status_code == 400
    assert "non-reimbursable" in csv_export.json()["detail"].lower()
    assert excel_export.json()["detail"] == csv_export.json()["detail"]


def test_expense_portal_generates_exports_and_policy_warning(
    expense_auth_header,
) -> None:
    store = PlannerProposalStore()
    _seed_manager_review(store)
    client = TestClient(create_app(store), headers=expense_auth_header)
    payload = _expense_form_payload()
    payload["expense_amount"] = "7500.00"
    payload["receipt_total"] = "7500.00"

    response = client.post(
        "/portal/expenses/review",
        data=payload,
        follow_redirects=True,
    )

    assert response.status_code == 200
    assert (
        "Policy warning: manager or accounting review is required before reimbursement."
        in response.text
    )
    assert "Manual receipt entry overrides OCR values for total." in response.text

    match = re.search(r"/portal/expenses/([^/]+)/artifacts/expense-csv", response.text)
    assert match is not None
    draft_id = match.group(1)

    csv_export = client.get(f"/portal/expenses/{draft_id}/artifacts/expense-csv")
    excel_export = client.get(f"/portal/expenses/{draft_id}/artifacts/expense-xlsx")

    assert csv_export.status_code == 200
    assert b"date,vendor,amount,category,cost_center,receipt_link" in csv_export.content
    assert f"{draft_id}.csv" in csv_export.headers["content-disposition"]
    assert excel_export.status_code == 200
    assert excel_export.content.startswith(b"PK")
    assert f"{draft_id}.xlsx" in excel_export.headers["content-disposition"]


@pytest.mark.parametrize(
    ("override", "expected_status", "expected_rule"),
    [
        pytest.param(True, ApprovalStatus.FLAGGED, "lodging_manager_review", id="override"),
        pytest.param(False, ApprovalStatus.AUTO_APPROVED, "default_under_100", id="default"),
    ],
)
def test_expense_portal_uses_approval_rules_on_post_and_detail_get(
    monkeypatch, expense_auth_header, override, expected_status, expected_rule
) -> None:
    monkeypatch.delenv("APPROVAL_RULES", raising=False)
    if override:
        monkeypatch.setenv(
            "APPROVAL_RULES",
            """
rules:
  - name: lodging_manager_review
    category: lodging
    threshold: 50
    action: require_approval
    approver: manager
""",
        )
    store = PlannerProposalStore()
    _seed_manager_review(store)
    app = create_app(store)
    export_service = app.state.expense_export_service
    to_csv = Mock(wraps=export_service.to_csv)
    monkeypatch.setattr(export_service, "to_csv", to_csv)
    client = TestClient(app, headers=expense_auth_header)
    payload = {
        **_expense_form_payload(),
        "expense_amount": "80.00",
        "receipt_total": "80.00",
    }

    submission = client.post("/portal/expenses/review", data=payload, follow_redirects=False)

    assert submission.status_code == 303, re.findall(r"<li>(.*?)</li>", submission.text)
    assert to_csv.call_args_list
    for call in to_csv.call_args_list:
        (report,) = call.args[0]
        assert report.approval_status == expected_status
        assert report.approval_decisions[0].rule_name == expected_rule

    detail = client.get(submission.headers["location"])

    assert detail.status_code == 200
    assert expected_rule in detail.text
    assert re.search(rf'class="badge[^\"]*">\s*{expected_status.value}\s*</span>', detail.text)
    assert ("Policy warning: manager or accounting review is required" in detail.text) == override


def test_expense_review_flags_amount_vs_receipt_total_mismatch(
    expense_auth_header,
) -> None:
    store = PlannerProposalStore()
    _seed_manager_review(store)
    client = TestClient(create_app(store), headers=expense_auth_header)

    exceeds_payload = {
        **_expense_form_payload(),
        "expense_amount": "477.00",
        "receipt_total": "47.70",
        "receipt_ocr_text": "Pine Street Suites\nTotal: 47.70\n2025-10-09",
        # Disposition text no longer explains an over-receipt claim (see #1887): the
        # review page shows a validation error, not a reviewer warning.
        "manager_disposition": "Approved bundled resort fees beyond receipt scan total.",
    }
    exceeds_response = client.post(
        "/portal/expenses/review",
        data=exceeds_payload,
        follow_redirects=False,
    )

    assert exceeds_response.status_code == 400
    assert 'class="callout warn" role="alert"' in exceeds_response.text
    assert "Validation notes" in exceeds_response.text
    assert "Reviewer warnings" not in exceeds_response.text
    mismatch_over = (
        "Amount mismatch: claimed expense amount (477.00) exceeds "
        "attached receipt total (47.70); verify the discrepancy before reimbursement."
    )
    assert mismatch_over in exceeds_response.text
    assert "477.00" in exceeds_response.text
    assert "47.70" in exceeds_response.text
    receipt_state_marker = "<h3>Receipt state</h3>"
    assert exceeds_response.text.index(mismatch_over) < exceeds_response.text.index(
        receipt_state_marker
    )

    lower_payload = {
        **_expense_form_payload(),
        "expense_amount": "50.00",
        "receipt_total": "80.00",
        "receipt_ocr_text": "",
    }
    lower_response = client.post(
        "/portal/expenses/review",
        data=lower_payload,
        follow_redirects=True,
    )

    assert lower_response.status_code == 200
    assert 'class="callout warn" role="alert"' in lower_response.text
    assert "Reviewer warnings" in lower_response.text
    mismatch_under = (
        "Amount mismatch: claimed expense amount (50.00) is less than "
        "attached receipt total (80.00); verify the discrepancy before reimbursement."
    )
    assert mismatch_under in lower_response.text
    assert "50.00" in lower_response.text
    assert "80.00" in lower_response.text
    assert lower_response.text.index(mismatch_under) < lower_response.text.index(
        receipt_state_marker
    )

    exact_payload = {
        **_expense_form_payload(),
        "expense_amount": "80.00",
        "receipt_total": "80.00",
        "receipt_ocr_text": "Pine Street Suites\nTotal: 80.00\n2025-10-09",
    }
    exact_response = client.post(
        "/portal/expenses/review",
        data=exact_payload,
        follow_redirects=True,
    )

    assert exact_response.status_code == 200
    assert "Amount mismatch" not in exact_response.text
    assert "Reviewer warnings" not in exact_response.text


def test_expense_review_validation_error_when_expense_exceeds_receipt_without_explanation(
    expense_auth_header,
) -> None:
    store = PlannerProposalStore()
    _seed_manager_review(store)
    client = TestClient(create_app(store), headers=expense_auth_header)

    payload = {
        **_expense_form_payload(),
        "expense_amount": "477.00",
        "receipt_total": "47.70",
        "receipt_ocr_text": "Pine Street Suites\nTotal: 47.70\n2025-10-09",
        "manager_disposition": "",
        "accounting_disposition": "",
    }
    response = client.post(
        "/portal/expenses/review",
        data=payload,
        follow_redirects=False,
    )

    assert response.status_code == 400
    assert 'class="callout warn" role="alert"' in response.text
    assert "Validation notes" in response.text
    assert "Reviewer warnings" not in response.text
    mismatch_message = (
        "Amount mismatch: claimed expense amount (477.00) exceeds "
        "attached receipt total (47.70); verify the discrepancy before reimbursement."
    )
    assert mismatch_message in response.text
    receipt_state_marker = "<h3>Receipt state</h3>"
    assert response.text.index(mismatch_message) < response.text.index(receipt_state_marker)


def test_expense_review_validation_error_when_whitespace_disposition_only(
    expense_auth_header,
) -> None:
    store = PlannerProposalStore()
    _seed_manager_review(store)
    client = TestClient(create_app(store), headers=expense_auth_header)

    payload = {
        **_expense_form_payload(),
        "expense_amount": "477.00",
        "receipt_total": "47.70",
        "receipt_ocr_text": "Pine Street Suites\nTotal: 47.70\n2025-10-09",
        "manager_disposition": "   ",
        "accounting_disposition": "\t",
    }
    response = client.post(
        "/portal/expenses/review",
        data=payload,
        follow_redirects=False,
    )

    assert response.status_code == 400
    assert "Validation notes" in response.text
    assert (
        "Amount mismatch: claimed expense amount (477.00) exceeds "
        "attached receipt total (47.70); verify the discrepancy before reimbursement."
        in response.text
    )


def test_expense_review_validation_error_when_expense_exceeds_with_accounting_disposition_only(
    expense_auth_header,
) -> None:
    store = PlannerProposalStore()
    _seed_manager_review(store)
    client = TestClient(create_app(store), headers=expense_auth_header)

    payload = {
        **_expense_form_payload(),
        "expense_amount": "477.00",
        "receipt_total": "47.70",
        "receipt_ocr_text": "Pine Street Suites\nTotal: 47.70\n2025-10-09",
        "manager_disposition": "",
        "accounting_disposition": "Bundled resort taxes not shown on receipt scan.",
    }
    response = client.post(
        "/portal/expenses/review",
        data=payload,
        follow_redirects=False,
    )

    assert response.status_code == 400
    assert "Validation notes" in response.text
    assert 'class="callout warn" role="alert"' in response.text
    assert "Reviewer warnings" not in response.text
    assert (
        "Amount mismatch: claimed expense amount (477.00) exceeds "
        "attached receipt total (47.70); verify the discrepancy before reimbursement."
        in response.text
    )


@pytest.mark.usefixtures("expense_auth_header")
def test_expense_review_traveler_disposition_does_not_explain_over_receipt_claim(
    monkeypatch,
) -> None:
    # Regression for #1887: POST /portal/expenses/review only requires
    # Permission.CREATE, so disposition text in that submission is entered by
    # the submitter. It must not act as a reviewer explanation that downgrades
    # the $477.00 vs $47.70 over-receipt validation error to a warning.
    _set_bootstrap_runtime_env(monkeypatch)
    store = PlannerProposalStore()
    _seed_manager_review(store)
    traveler_headers = _bootstrap_auth_header(
        subject="traveler-1",
        permissions=(Permission.VIEW, Permission.CREATE),
    )
    client = TestClient(create_app(store), headers=traveler_headers)
    mismatch_message = (
        "Amount mismatch: claimed expense amount (477.00) exceeds "
        "attached receipt total (47.70); verify the discrepancy before reimbursement."
    )
    for disposition_fields in (
        {"manager_disposition": "Bundled fees, approved.", "accounting_disposition": ""},
        {"manager_disposition": "", "accounting_disposition": "Bundled taxes."},
    ):
        payload = {
            **_expense_form_payload(),
            "expense_amount": "477.00",
            "receipt_total": "47.70",
            "receipt_ocr_text": "Pine Street Suites\nTotal: 47.70\n2025-10-09",
            **disposition_fields,
        }
        before = store._serialize_state()
        response = client.post(
            "/portal/expenses/review",
            data=payload,
            follow_redirects=False,
        )
        assert response.status_code == 400
        assert "Validation notes" in response.text
        assert mismatch_message in response.text
        assert store._serialize_state() == before


def test_expense_portal_invalid_amount_returns_validation_error(
    expense_auth_header,
) -> None:
    store = PlannerProposalStore()
    _seed_manager_review(store)
    client = TestClient(create_app(store), headers=expense_auth_header)
    payload = _expense_form_payload()
    payload["expense_amount"] = "not-a-decimal"

    response = client.post("/portal/expenses/review", data=payload)

    assert response.status_code == 400
    assert "One or more currency amounts are not valid decimal values." in response.text


@pytest.mark.parametrize("method", ["post", "get"])
def test_expense_portal_malformed_approval_rules_returns_validation_error(
    monkeypatch, expense_auth_header, method
) -> None:
    monkeypatch.delenv("APPROVAL_RULES", raising=False)
    store = PlannerProposalStore()
    _seed_manager_review(store)
    client = TestClient(create_app(store), headers=expense_auth_header)
    payload = _expense_form_payload()

    if method == "get":
        submission = client.post("/portal/expenses/review", data=payload, follow_redirects=False)
        assert submission.status_code == 303
        monkeypatch.setenv("APPROVAL_RULES", "rules: [")
        response = client.get(submission.headers["location"])
        assert response.status_code == 200
    else:
        monkeypatch.setenv("APPROVAL_RULES", "rules: [")
        response = client.post("/portal/expenses/review", data=payload)
        assert response.status_code == 400

    assert (
        "Approval rules configuration is not valid YAML; expense policy review cannot be completed."
        in response.text
    )


def test_expense_portal_reports_export_limit_without_calling_valid_decimal_invalid(
    expense_auth_header,
) -> None:
    store = PlannerProposalStore()
    _seed_manager_review(store)
    client = TestClient(create_app(store), headers=expense_auth_header)
    payload = _expense_form_payload()
    payload["expense_amount"] = "1E+40"

    response = client.post("/portal/expenses/review", data=payload)

    assert response.status_code == 400
    assert "99999999999999999999999999.99" in response.text
    assert "not valid decimal" not in response.text


def test_expense_portal_missing_approval_rules_returns_validation_error(
    monkeypatch,
    expense_auth_header,
) -> None:
    store = PlannerProposalStore()
    _seed_manager_review(store)
    client = TestClient(create_app(store), headers=expense_auth_header)
    payload = _expense_form_payload()

    monkeypatch.setattr("travel_plan_permission.approval._default_rules_path", lambda: None)
    monkeypatch.setattr("travel_plan_permission.approval._package_rules_resource", lambda: None)

    response = client.post("/portal/expenses/review", data=payload)

    assert response.status_code == 400
    assert (
        "Approval rules configuration is unavailable; expense policy review cannot be completed."
        in response.text
    )


def test_expense_portal_caches_artifacts_with_persisted_draft_id(
    expense_auth_header,
) -> None:
    store = PlannerProposalStore()
    _seed_manager_review(store)
    client = TestClient(create_app(store), headers=expense_auth_header)

    response = client.post(
        "/portal/expenses/review",
        data=_expense_form_payload(),
        follow_redirects=True,
    )

    assert response.status_code == 200
    match = re.search(r"/portal/expenses/([^/]+)/artifacts/expense-csv", response.text)
    assert match is not None
    draft_id = match.group(1)

    draft = store.lookup_expense_draft(draft_id)
    assert draft is not None
    assert draft_id in draft.cached_artifacts["expense-csv"].filename
    assert draft_id in draft.cached_artifacts["expense-xlsx"].filename
    assert "preview" not in draft.cached_artifacts["expense-csv"].filename.lower()
    assert "preview" not in draft.cached_artifacts["expense-xlsx"].filename.lower()
    assert b"EXP-PREVIEW" not in draft.cached_artifacts["expense-csv"].content


def test_expense_artifact_download_revalidates_cached_linkage(
    expense_auth_header,
) -> None:
    store = PlannerProposalStore()
    review = _seed_manager_review(store)
    client = TestClient(create_app(store), headers=expense_auth_header)

    response = client.post(
        "/portal/expenses/review",
        data=_expense_form_payload(),
        follow_redirects=True,
    )

    assert response.status_code == 200
    match = re.search(r"/portal/expenses/([^/]+)/artifacts/expense-csv", response.text)
    assert match is not None
    draft_id = match.group(1)
    draft = store.lookup_expense_draft(draft_id)
    assert draft is not None
    assert set(draft.cached_artifacts) == {"expense-csv", "expense-xlsx"}

    store.manager_reviews.reviews_by_id[review.review_id] = replace(
        review,
        status=http_service.ReviewStatus.REJECTED,
        updated_at=datetime.now(UTC),
    )
    csv_export = client.get(f"/portal/expenses/{draft_id}/artifacts/expense-csv")
    excel_export = client.get(f"/portal/expenses/{draft_id}/artifacts/expense-xlsx")

    assert csv_export.status_code == 403
    assert excel_export.status_code == 403
    assert csv_export.json()["detail"] == (
        "Expense export is blocked: Approved request id 'REQ-410' was found "
        "in the manager_review store but its status is 'rejected', not approved."
    )
    assert excel_export.json() == csv_export.json()


def test_expense_portal_rejects_invalid_decimal_input_without_saving(
    expense_auth_header,
) -> None:
    store = PlannerProposalStore()
    _seed_manager_review(store)
    client = TestClient(create_app(store), headers=expense_auth_header)
    payload = _expense_form_payload()
    payload["expense_amount"] = "not-a-decimal"

    response = client.post(
        "/portal/expenses/review",
        data=payload,
        follow_redirects=True,
    )

    assert response.status_code == 400
    assert "not-a-decimal" in response.text
    assert not store.expense_drafts_by_id


def test_expense_portal_blocks_export_when_approved_request_id_unknown(
    expense_auth_header,
) -> None:
    store = PlannerProposalStore()
    client = TestClient(create_app(store), headers=expense_auth_header)
    payload = _expense_form_payload()

    response = client.post("/portal/expenses/review", data=payload)

    assert response.status_code == 404
    assert (
        "Approved request id 'REQ-410' was not found in the manager-review or "
        "exception-request stores." in html.unescape(response.text)
    )
    assert not store.expense_drafts_by_id


def test_expense_linkage_accepts_submission_request_id_and_displays_review_id(
    monkeypatch,
    tmp_path,
) -> None:
    receipt = tmp_path / "receipts" / "hotel-folio.pdf"
    receipt.parent.mkdir(parents=True, exist_ok=True)
    receipt.write_bytes(b"fixture receipt")
    monkeypatch.setenv("TPP_RECEIPT_MODE", "local-reference")
    monkeypatch.setenv("TPP_RECEIPT_ROOT", str(tmp_path))
    _set_bootstrap_runtime_env(monkeypatch)
    store = PlannerProposalStore()
    traveler_header = _bootstrap_auth_header(
        subject="traveler",
        permissions=(Permission.VIEW, Permission.CREATE, Permission.EXPORT),
    )
    portal_client = TestClient(create_app(store))
    expense_client = TestClient(create_app(store), headers=traveler_header)

    draft_id, _location = _create_portal_draft(portal_client, headers=traveler_header)
    submit = portal_client.post(
        f"/portal/review/{draft_id}/submit",
        headers=traveler_header,
        follow_redirects=True,
    )
    assert submit.status_code == 200

    manager_review = store.lookup_manager_review_for_draft(draft_id)
    assert manager_review is not None

    manager_header = _bootstrap_auth_header(
        subject="manager-reviewer",
        permissions=(Permission.VIEW, Permission.APPROVE),
    )
    decision = portal_client.post(
        f"/portal/manager/reviews/{manager_review.review_id}/decision",
        headers=manager_header,
        data={
            "actor_id": "manager-17",
            "action": "approve",
            "rationale": "Approved for reimbursement linkage test.",
        },
        follow_redirects=True,
    )
    assert decision.status_code == 200

    approved_review = store.lookup_manager_review(manager_review.review_id)
    assert approved_review is not None
    assert approved_review.status == http_service.ReviewStatus.APPROVED

    portal_draft = store.lookup_portal_draft(draft_id)
    assert portal_draft is not None and portal_draft.submission_response is not None
    request_id = portal_draft.submission_response.request_id
    assert request_id.startswith("req-")

    assert "Manager review ID" in submit.text
    assert f"<dd>{manager_review.review_id}</dd>" in submit.text
    assert f"<dd>{request_id}</dd>" in submit.text

    def expense_payload(approved_request_id: str) -> dict[str, str]:
        payload = _expense_form_payload()
        payload["approved_request_id"] = approved_request_id
        payload["trip_id"] = approved_review.trip_plan.trip_id
        payload["traveler_name"] = approved_review.trip_plan.traveler_name
        return payload

    for linkage_id in (request_id, manager_review.review_id):
        response = expense_client.post(
            "/portal/expenses/review",
            data=expense_payload(linkage_id),
            follow_redirects=True,
        )
        assert response.status_code == 200
        assert "Download CSV" in response.text

    unknown = expense_client.post("/portal/expenses/review", data=expense_payload("REQ-999"))
    assert unknown.status_code == 404
    assert (
        "Approved request id 'REQ-999' was not found in the manager-review or "
        "exception-request stores." in html.unescape(unknown.text)
    )


@pytest.mark.parametrize(
    "status_value",
    [
        http_service.ReviewStatus.PENDING_MANAGER_REVIEW,
        http_service.ReviewStatus.REJECTED,
        http_service.ReviewStatus.CHANGES_REQUESTED,
    ],
)
def test_expense_portal_blocks_export_when_linkage_not_approved(
    expense_auth_header,
    status_value: http_service.ReviewStatus,
) -> None:
    store = PlannerProposalStore()
    _seed_manager_review(store, status=status_value)
    client = TestClient(create_app(store), headers=expense_auth_header)

    response = client.post("/portal/expenses/review", data=_expense_form_payload())

    assert response.status_code == 400
    assert (
        f"Approved request id 'REQ-410' was found in the manager_review store but "
        f"its status is '{status_value.value}', not approved." in html.unescape(response.text)
    )
    assert not store.expense_drafts_by_id


@pytest.mark.parametrize(
    "status_value",
    [
        http_service.ReviewStatus.REJECTED,
        http_service.ReviewStatus.CHANGES_REQUESTED,
    ],
)
def test_expense_portal_blocks_export_when_manager_denies_despite_approved_exception(
    expense_auth_header,
    status_value: http_service.ReviewStatus,
) -> None:
    store = PlannerProposalStore()
    portal_draft = store.save_portal_draft({"traveler_name": "Alex Rivera", "trip_id": "TRIP-410"})
    store.create_exception_request(
        portal_draft.draft_id,
        http_service.ExceptionRequest(
            type=http_service.ExceptionType.HOTEL_COMPARISON,
            justification="Advisory hotel comparison exception must not override manager denial.",
            requestor="alex.rivera",
            amount="100",
        ),
    )
    store.exception_requests_by_draft_id[portal_draft.draft_id][0].status = ExceptionStatus.APPROVED
    review = _seed_manager_review(
        store,
        review_id="rev-expense-exception-denial",
        draft_id=portal_draft.draft_id,
        status=status_value,
    )
    client = TestClient(create_app(store), headers=expense_auth_header)

    payload = _expense_form_payload()
    payload["approved_request_id"] = portal_draft.draft_id

    blocked = client.post("/portal/expenses/review", data=payload)
    assert blocked.status_code == 400
    assert (
        f"Approved request id '{portal_draft.draft_id}' was found in the manager_review store but "
        f"its status is '{status_value.value}', not approved." in html.unescape(blocked.text)
    )
    assert not store.expense_drafts_by_id

    store.manager_reviews.reviews_by_id[review.review_id] = replace(
        review,
        status=http_service.ReviewStatus.APPROVED,
        updated_at=datetime.now(UTC),
    )
    saved = client.post("/portal/expenses/review", data=payload, follow_redirects=True)
    assert saved.status_code == 200
    match = re.search(r"/portal/expenses/([^/]+)/artifacts/expense-csv", saved.text)
    assert match is not None
    expense_draft_id = match.group(1)

    store.manager_reviews.reviews_by_id[review.review_id] = replace(
        review,
        status=status_value,
        updated_at=datetime.now(UTC),
    )
    csv_export = client.get(f"/portal/expenses/{expense_draft_id}/artifacts/expense-csv")
    excel_export = client.get(f"/portal/expenses/{expense_draft_id}/artifacts/expense-xlsx")
    assert csv_export.status_code == 403
    assert excel_export.status_code == 403
    assert (
        f"Approved request id '{portal_draft.draft_id}' was found in the manager_review store but "
        f"its status is '{status_value.value}', not approved." in csv_export.json()["detail"]
    )


def test_expense_portal_cross_subject_blocks_foreign_owned_request_linkage(
    monkeypatch,
    tmp_path,
) -> None:
    receipt = tmp_path / "receipts" / "hotel-folio.pdf"
    receipt.parent.mkdir()
    receipt.write_bytes(b"fixture receipt")
    monkeypatch.setenv("TPP_RECEIPT_MODE", "local-reference")
    monkeypatch.setenv("TPP_RECEIPT_ROOT", str(tmp_path))
    _set_bootstrap_runtime_env(monkeypatch)

    store = PlannerProposalStore()
    owner_a = _bootstrap_auth_header(
        subject="traveler-a",
        permissions=(Permission.VIEW, Permission.CREATE, Permission.EXPORT),
    )
    subject_b = _bootstrap_auth_header(
        subject="traveler-b",
        permissions=(Permission.VIEW, Permission.CREATE, Permission.EXPORT),
    )
    portal_draft = store.save_portal_draft(
        {"traveler_name": "Owned Traveler", "trip_id": "TRIP-OWNED"},
        owner=http_service.PortalDraftOwner(
            owner_mode="bootstrap-token",
            owner_provider="google",
            owner_subject="traveler-a",
            owner_namespace="google",
        ),
    )
    review_id = "REQ-OWNED-SECRET"
    _seed_manager_review(
        store,
        review_id=review_id,
        draft_id=portal_draft.draft_id,
        traveler_name="Owned Traveler",
        trip_id="TRIP-OWNED",
    )
    client_b = TestClient(create_app(store), headers=subject_b)
    client_a = TestClient(create_app(store), headers=owner_a)

    peer_payload = {
        **_expense_form_payload(),
        "traveler_name": "Wrong traveler",
        "trip_id": "TRIP-WRONG",
    }
    unknown_id = "REQ-NOT-REAL"
    unknown = client_b.post(
        "/portal/expenses/review",
        data={**peer_payload, "approved_request_id": unknown_id},
    )
    foreign = client_b.post(
        "/portal/expenses/review",
        data={**peer_payload, "approved_request_id": review_id},
    )

    assert unknown.status_code == 404
    assert foreign.status_code == 404
    assert foreign.text.replace(review_id, unknown_id) == unknown.text
    foreign_body = html.unescape(foreign.text)
    assert (
        f"Approved request id '{review_id}' was not found in the manager-review or "
        "exception-request stores." in foreign_body
    )
    assert "Owned Traveler" not in foreign_body
    assert "TRIP-OWNED" not in foreign_body
    assert not store.expense_drafts_by_id

    owner_payload = {
        **_expense_form_payload(),
        "approved_request_id": review_id,
        "traveler_name": "Owned Traveler",
        "trip_id": "TRIP-OWNED",
    }
    owner_save = client_a.post(
        "/portal/expenses/review", data=owner_payload, follow_redirects=False
    )
    assert owner_save.status_code == 303, owner_save.text
    expense_draft_id = owner_save.headers["location"].rstrip("/").split("/")[-1]

    assert client_b.get(f"/portal/expenses/{expense_draft_id}").status_code == 404
    assert (
        client_b.get(f"/portal/expenses/{expense_draft_id}/artifacts/expense-csv").status_code
        == 404
    )
    assert (
        client_b.get(f"/portal/expenses/{expense_draft_id}/artifacts/expense-xlsx").status_code
        == 404
    )


def test_finance_export_visibility_is_limited_to_expenses(
    monkeypatch,
    tmp_path,
) -> None:
    receipt = tmp_path / "receipts" / "hotel-folio.pdf"
    receipt.parent.mkdir()
    receipt.write_bytes(b"fixture receipt")
    monkeypatch.setenv("TPP_RECEIPT_MODE", "local-reference")
    monkeypatch.setenv("TPP_RECEIPT_ROOT", str(tmp_path))
    _set_bootstrap_runtime_env(monkeypatch)

    store = PlannerProposalStore()
    owner_a = _bootstrap_auth_header(
        subject="traveler-a",
        permissions=(Permission.VIEW, Permission.CREATE, Permission.EXPORT),
    )
    finance_export = _bootstrap_auth_header(
        subject="finance-export",
        permissions=(Permission.VIEW, Permission.EXPORT),
    )
    client_a = TestClient(create_app(store), headers=owner_a)
    portal_draft_id, _ = _create_portal_draft(
        client_a,
        payload={**_portal_form_payload(), "traveler_name": "Owned Traveler"},
    )
    review_id = "REQ-FINANCE-EXPORT"
    _seed_manager_review(
        store,
        review_id=review_id,
        draft_id=portal_draft_id,
        traveler_name="Owned Traveler",
        trip_id="TRIP-OWNED",
    )
    finance_client = TestClient(create_app(store), headers=finance_export)

    owner_payload = {
        **_expense_form_payload(),
        "approved_request_id": review_id,
        "traveler_name": "Owned Traveler",
        "trip_id": "TRIP-OWNED",
    }
    owner_save = client_a.post(
        "/portal/expenses/review", data=owner_payload, follow_redirects=False
    )
    assert owner_save.status_code == 303, owner_save.text
    expense_draft_id = owner_save.headers["location"].rstrip("/").split("/")[-1]

    assert finance_client.get(f"/portal/expenses/{expense_draft_id}").status_code == 200
    csv_export = finance_client.get(
        f"/portal/expenses/{expense_draft_id}/artifacts/expense-csv",
    )
    assert csv_export.status_code == 200
    assert csv_export.headers["content-type"].startswith("text/csv")

    queue_url = "/portal/manager/reviews"
    assert review_id in client_a.get(queue_url).text
    queue = finance_client.get(queue_url)
    assert queue.status_code == 200
    assert review_id not in queue.text
    assert "Owned Traveler" not in queue.text

    for url in (
        f"{queue_url}/{review_id}",
        f"/portal/review/{portal_draft_id}",
        f"/portal/review/{portal_draft_id}/artifacts/itinerary",
    ):
        assert client_a.get(url).status_code == 200, url
        assert finance_client.get(url).status_code == 404, url


def test_expense_portal_same_namespace_approver_reads_foreign_owned_draft(
    monkeypatch,
    tmp_path,
) -> None:
    receipt = tmp_path / "receipts" / "hotel-folio.pdf"
    receipt.parent.mkdir()
    receipt.write_bytes(b"fixture receipt")
    monkeypatch.setenv("TPP_RECEIPT_MODE", "local-reference")
    monkeypatch.setenv("TPP_RECEIPT_ROOT", str(tmp_path))
    _set_bootstrap_runtime_env(monkeypatch)

    store = PlannerProposalStore()
    owner_a = _bootstrap_auth_header(
        subject="traveler-a",
        permissions=(Permission.VIEW, Permission.CREATE, Permission.EXPORT),
    )
    namespace_approver = _bootstrap_auth_header(
        subject="manager-approver",
        permissions=(Permission.VIEW, Permission.APPROVE),
    )
    portal_draft = store.save_portal_draft(
        {"traveler_name": "Owned Traveler", "trip_id": "TRIP-OWNED"},
        owner=http_service.PortalDraftOwner(
            owner_mode="bootstrap-token",
            owner_provider="google",
            owner_subject="traveler-a",
            owner_namespace="google",
        ),
    )
    review_id = "REQ-NAMESPACE-APPROVER"
    _seed_manager_review(
        store,
        review_id=review_id,
        draft_id=portal_draft.draft_id,
        traveler_name="Owned Traveler",
        trip_id="TRIP-OWNED",
    )
    client_a = TestClient(create_app(store), headers=owner_a)
    approver_client = TestClient(create_app(store), headers=namespace_approver)

    owner_payload = {
        **_expense_form_payload(),
        "approved_request_id": review_id,
        "traveler_name": "Owned Traveler",
        "trip_id": "TRIP-OWNED",
    }
    owner_save = client_a.post(
        "/portal/expenses/review", data=owner_payload, follow_redirects=False
    )
    assert owner_save.status_code == 303, owner_save.text
    expense_draft_id = owner_save.headers["location"].rstrip("/").split("/")[-1]

    assert approver_client.get(f"/portal/expenses/{expense_draft_id}").status_code == 200


def test_expense_portal_legacy_unowned_draft_keeps_shared_lookup_and_export(
    expense_auth_header,
) -> None:
    """Unowned expense drafts predate owner scoping and must stay readable across callers."""
    store = PlannerProposalStore()
    _seed_manager_review(store)
    legacy_draft = store.save_expense_draft(_expense_form_payload())
    assert legacy_draft.owner is None

    owner_client = TestClient(create_app(store), headers=expense_auth_header)
    peer_header = _bootstrap_auth_header(
        subject="peer-expense-accountant",
        permissions=(Permission.VIEW, Permission.EXPORT),
    )
    peer_client = TestClient(create_app(store), headers=peer_header)

    assert owner_client.get(f"/portal/expenses/{legacy_draft.draft_id}").status_code == 200
    assert peer_client.get(f"/portal/expenses/{legacy_draft.draft_id}").status_code == 200
    csv_export = peer_client.get(
        f"/portal/expenses/{legacy_draft.draft_id}/artifacts/expense-csv",
    )
    assert csv_export.status_code == 200
    assert csv_export.headers["content-type"].startswith("text/csv")


def test_expense_portal_legacy_unowned_draft_linked_to_owned_review_keeps_export(
    expense_auth_header,
) -> None:
    """Drafts saved before owner scoping can link to a review that already had an owner."""
    store = PlannerProposalStore()
    portal_draft = store.save_portal_draft(
        {"traveler_name": "Alex Rivera", "trip_id": "TRIP-410"},
        owner=http_service.PortalDraftOwner(
            owner_mode="bootstrap-token",
            owner_provider="google",
            owner_subject="traveler-a",
            owner_namespace="google",
        ),
    )
    _seed_manager_review(store, draft_id=portal_draft.draft_id)
    legacy_draft = store.save_expense_draft(_expense_form_payload())
    peer_client = TestClient(create_app(store), headers=expense_auth_header)
    detail_url = f"/portal/expenses/{legacy_draft.draft_id}"
    csv_url = f"{detail_url}/artifacts/expense-csv"

    detail = peer_client.get(detail_url)
    assert detail.status_code == 200
    assert csv_url in detail.text
    csv_export = peer_client.get(csv_url)
    assert csv_export.status_code == 200, csv_export.text
    assert csv_export.headers["content-type"].startswith("text/csv")

    # The legacy read path does not let the same peer link a new expense to that review.
    resubmitted = peer_client.post("/portal/expenses/review", data=_expense_form_payload())
    assert resubmitted.status_code == 404
    assert "was not found in the manager-review" in html.unescape(resubmitted.text)
    assert list(store.expense_drafts_by_id) == [legacy_draft.draft_id]


def test_expense_portal_static_token_submission_is_saved_without_an_owner(
    monkeypatch,
    tmp_path,
) -> None:
    """The shared service token has no individual identity to record, but may still submit."""
    receipt = tmp_path / "receipts" / "hotel-folio.pdf"
    receipt.parent.mkdir()
    receipt.write_bytes(b"fixture receipt")
    monkeypatch.setenv("TPP_RECEIPT_MODE", "local-reference")
    monkeypatch.setenv("TPP_RECEIPT_ROOT", str(tmp_path))
    _set_runtime_env(monkeypatch)
    store = PlannerProposalStore()
    _seed_manager_review(store)
    client = TestClient(create_app(store), headers=AUTH_HEADER)

    saved = client.post(
        "/portal/expenses/review", data=_expense_form_payload(), follow_redirects=False
    )

    assert saved.status_code == 303, saved.text
    (draft,) = store.expense_drafts_by_id.values()
    assert draft.owner is None
    assert client.get(saved.headers["location"]).status_code == 200


def test_expense_portal_blocks_export_when_traveler_name_mismatch(
    expense_auth_header,
) -> None:
    store = PlannerProposalStore()
    _seed_manager_review(store, traveler_name="Jamie Park")
    client = TestClient(create_app(store), headers=expense_auth_header)

    response = client.post("/portal/expenses/review", data=_expense_form_payload())

    assert response.status_code == 400
    assert (
        "Approved request id 'REQ-410' is for traveler 'Jamie Park', but the "
        "expense draft lists traveler 'Alex Rivera'." in html.unescape(response.text)
    )
    assert not store.expense_drafts_by_id


def test_expense_portal_blocks_export_when_trip_id_mismatch(
    expense_auth_header,
) -> None:
    store = PlannerProposalStore()
    portal_draft = store.save_portal_draft(
        {"traveler_name": "Alex Rivera", "trip_id": "TRIP-OTHER"},
        owner=http_service.PortalDraftOwner(
            owner_mode="bootstrap-token",
            owner_provider="google",
            owner_subject="expense-operator",
            owner_namespace="google",
        ),
    )
    _seed_manager_review(store, draft_id=portal_draft.draft_id, trip_id="TRIP-OTHER")
    client = TestClient(create_app(store), headers=expense_auth_header)

    response = client.post("/portal/expenses/review", data=_expense_form_payload())

    assert response.status_code == 400
    assert (
        "Approved request id 'REQ-410' is for trip 'TRIP-OTHER', but the "
        "expense draft lists trip 'TRIP-410'." in html.unescape(response.text)
    )
    assert not store.expense_drafts_by_id


def test_expense_portal_bad_linkage_response_hides_export_actions(
    expense_auth_header,
) -> None:
    """Portal review route should not render export actions when linkage validation fails."""
    store = PlannerProposalStore()
    _seed_manager_review(store, traveler_name="Jamie Park")
    client = TestClient(create_app(store), headers=expense_auth_header)

    response = client.post("/portal/expenses/review", data=_expense_form_payload())

    assert response.status_code == 400
    body = html.unescape(response.text)
    assert "Validation notes" in body
    assert "Download CSV" not in body
    assert "Download Excel" not in body
    assert not store.expense_drafts_by_id


def test_expense_portal_resolves_linkage_via_exception_request_store(
    expense_auth_header,
) -> None:
    store = PlannerProposalStore()
    portal_draft = store.save_portal_draft({"traveler_name": "Alex Rivera", "trip_id": "TRIP-410"})
    store.create_exception_request(
        portal_draft.draft_id,
        http_service.ExceptionRequest(
            type=http_service.ExceptionType.ADVANCE_BOOKING,
            justification=(
                "Reimbursement cycle requires the prior advance-booking exception "
                "to ride alongside the receipt batch for this trip."
            ),
            requestor="alex.rivera",
            amount="100",
        ),
    )
    raw = store.exception_requests_by_draft_id[portal_draft.draft_id][0]
    raw.status = ExceptionStatus.APPROVED
    payload = _expense_form_payload()
    payload["approved_request_id"] = portal_draft.draft_id
    client = TestClient(create_app(store), headers=expense_auth_header)

    response = client.post(
        "/portal/expenses/review",
        data=payload,
        follow_redirects=True,
    )

    assert response.status_code == 200
    assert "Download CSV" in response.text


def test_expense_portal_resolves_exception_linkage_via_submission_request_id(
    expense_auth_header,
) -> None:
    store = PlannerProposalStore()
    portal_draft = store.save_portal_draft({"traveler_name": "Alex Rivera", "trip_id": "TRIP-410"})
    store.create_exception_request(
        portal_draft.draft_id,
        http_service.ExceptionRequest(
            type=http_service.ExceptionType.ADVANCE_BOOKING,
            justification=(
                "Approved exception must resolve when the expense form uses the "
                "submission seam request id instead of the portal draft id."
            ),
            requestor="alex.rivera",
            amount="100",
        ),
    )
    raw = store.exception_requests_by_draft_id[portal_draft.draft_id][0]
    raw.status = ExceptionStatus.APPROVED
    request_id = "req-exception-http-portal"
    response = PlannerProposalOperationResponse(
        operation="submit_proposal",
        submission_status="pending",
        request_id=request_id,
        correlation_id=PlannerCorrelationId(value="corr-expense-exception-http"),
        transport_pattern="async",
        result_payload={"trip_id": "TRIP-410"},
        received_at=datetime.now(UTC),
    )
    store.record_portal_submission(portal_draft.draft_id, response)
    payload = _expense_form_payload()
    payload["approved_request_id"] = request_id
    client = TestClient(create_app(store), headers=expense_auth_header)

    review = client.post(
        "/portal/expenses/review",
        data=payload,
        follow_redirects=True,
    )

    assert review.status_code == 200
    assert "Download CSV" in review.text


@pytest.mark.parametrize(
    "exception_status",
    [
        ExceptionStatus.PENDING,
        ExceptionStatus.REJECTED,
        ExceptionStatus.WITHDRAWN,
    ],
)
def test_expense_portal_blocks_export_when_exception_request_unapproved(
    expense_auth_header,
    exception_status: ExceptionStatus,
) -> None:
    store = PlannerProposalStore()
    portal_draft = store.save_portal_draft({"traveler_name": "Alex Rivera", "trip_id": "TRIP-410"})
    store.create_exception_request(
        portal_draft.draft_id,
        http_service.ExceptionRequest(
            type=http_service.ExceptionType.ADVANCE_BOOKING,
            justification=(
                f"Exception request in '{exception_status.value}' state must not "
                "unlock reimbursement exports until manager approval is recorded."
            ),
            requestor="alex.rivera",
            amount="100",
        ),
    )
    raw = store.exception_requests_by_draft_id[portal_draft.draft_id][0]
    raw.status = exception_status
    payload = _expense_form_payload()
    payload["approved_request_id"] = portal_draft.draft_id
    client = TestClient(create_app(store), headers=expense_auth_header)

    response = client.post("/portal/expenses/review", data=payload)

    assert response.status_code == 400
    assert (
        f"Approved request id '{portal_draft.draft_id}' was found in the "
        f"exception_request store but its status is '{exception_status.value}', "
        "not approved." in html.unescape(response.text)
    )
    assert not store.expense_drafts_by_id


def _seed_exception_request(
    store: PlannerProposalStore,
    *,
    traveler_name: str = "Alex Rivera",
    trip_id: str = "TRIP-410",
    status: ExceptionStatus = ExceptionStatus.APPROVED,
    justification: str = "Reimbursement cycle requires the prior advance-booking exception.",
) -> str:
    portal_draft = store.save_portal_draft({"traveler_name": traveler_name, "trip_id": trip_id})
    store.create_exception_request(
        portal_draft.draft_id,
        http_service.ExceptionRequest(
            type=http_service.ExceptionType.ADVANCE_BOOKING,
            justification=justification,
            requestor="alex.rivera",
            amount="100",
        ),
    )
    raw = store.exception_requests_by_draft_id[portal_draft.draft_id][0]
    raw.status = status
    return portal_draft.draft_id


def test_expense_linkage_validation_marks_unapproved_exception_as_export_blocking() -> None:
    store = PlannerProposalStore()
    draft_id = _seed_exception_request(store, status=ExceptionStatus.REJECTED)
    answers = _expense_form_payload()
    answers["approved_request_id"] = draft_id

    validation = http_service._validate_expense_linkage(store, answers)

    assert validation.blocks_export is True
    assert validation.errors == (
        f"Approved request id '{draft_id}' was found in the exception_request "
        "store but its status is 'rejected', not approved.",
    )


def test_expense_linkage_validation_marks_missing_linkage_as_export_blocking() -> None:
    store = PlannerProposalStore()
    answers = _expense_form_payload()
    answers["approved_request_id"] = "REQ-404"

    validation = http_service._validate_expense_linkage(store, answers)

    assert validation.blocks_export is True
    assert validation.errors == (
        "Approved request id 'REQ-404' was not found in the manager-review or "
        "exception-request stores.",
    )


def test_http_service_resolve_expense_linkage_accepts_submission_request_id() -> None:
    store = PlannerProposalStore()
    draft = store.save_portal_draft({"traveler_name": "Alex Rivera", "trip_id": "TRIP-410"})
    _seed_manager_review(store, review_id="rev-http-link", draft_id=draft.draft_id)
    request_id = "req-http-service-linkage"
    response = PlannerProposalOperationResponse(
        operation="submit_proposal",
        submission_status="pending",
        request_id=request_id,
        correlation_id=PlannerCorrelationId(value="corr-http-expense-link"),
        transport_pattern="async",
        result_payload={"trip_id": "TRIP-410"},
        received_at=datetime.now(UTC),
    )
    store.record_portal_submission(draft.draft_id, response)

    resolution = http_service._resolve_expense_linkage(store, request_id)

    assert resolution is not None
    assert resolution.kind == "manager_review"
    assert resolution.is_approved is True
    assert http_service._resolve_expense_linkage(store, "REQ-410") is None


@pytest.mark.parametrize(
    "exception_status",
    [
        ExceptionStatus.PENDING,
        ExceptionStatus.REJECTED,
        ExceptionStatus.WITHDRAWN,
    ],
)
def test_expense_linkage_validation_marks_unapproved_exception_statuses_as_export_blocking(
    exception_status: ExceptionStatus,
) -> None:
    store = PlannerProposalStore()
    draft_id = _seed_exception_request(store, status=exception_status)
    answers = _expense_form_payload()
    answers["approved_request_id"] = draft_id

    validation = http_service._validate_expense_linkage(store, answers)

    assert validation.blocks_export is True
    assert validation.errors == (
        f"Approved request id '{draft_id}' was found in the exception_request "
        f"store but its status is '{exception_status.value}', not approved.",
    )


def test_expense_linkage_validation_allows_approved_manager_review_exports() -> None:
    store = PlannerProposalStore()
    _seed_manager_review(store)

    validation = http_service._validate_expense_linkage(store, _expense_form_payload())

    assert validation.blocks_export is False
    assert validation.errors == ()


def test_expense_linkage_validation_marks_exception_traveler_mismatch_as_export_blocking() -> None:
    store = PlannerProposalStore()
    draft_id = _seed_exception_request(store, traveler_name="Jamie Park")
    answers = _expense_form_payload()
    answers["approved_request_id"] = draft_id

    validation = http_service._validate_expense_linkage(store, answers)

    assert validation.blocks_export is True
    assert validation.errors == (
        f"Approved request id '{draft_id}' is for traveler 'Jamie Park', but the "
        "expense draft lists traveler 'Alex Rivera'.",
    )


def test_expense_linkage_validation_marks_exception_trip_mismatch_as_export_blocking() -> None:
    store = PlannerProposalStore()
    draft_id = _seed_exception_request(store, trip_id="TRIP-OTHER")
    answers = _expense_form_payload()
    answers["approved_request_id"] = draft_id

    validation = http_service._validate_expense_linkage(store, answers)

    assert validation.blocks_export is True
    assert validation.errors == (
        f"Approved request id '{draft_id}' is for trip 'TRIP-OTHER', but the "
        "expense draft lists trip 'TRIP-410'.",
    )


def test_expense_review_state_blocks_artifacts_when_linkage_missing() -> None:
    store = PlannerProposalStore()
    answers = _expense_form_payload()

    state = http_service._expense_review_state(
        "draft-410",
        answers,
        proposal_store=store,
    )

    assert any(
        "was not found in the manager-review or exception-request stores" in error
        for error in state.validation_errors
    )
    assert state.expense_report is None
    assert state.artifacts == {}


def test_expense_review_state_blocks_artifacts_when_manager_review_unapproved() -> None:
    store = PlannerProposalStore()
    _seed_manager_review(store, status=http_service.ReviewStatus.PENDING_MANAGER_REVIEW)
    answers = _expense_form_payload()

    state = http_service._expense_review_state(
        "draft-410",
        answers,
        proposal_store=store,
    )

    assert any(
        "manager_review store but its status is 'pending_manager_review'" in error
        for error in state.validation_errors
    )
    assert state.expense_report is None
    assert state.artifacts == {}


def test_expense_review_state_blocks_artifacts_when_exception_request_rejected() -> None:
    store = PlannerProposalStore()
    draft_id = _seed_exception_request(store, status=ExceptionStatus.REJECTED)
    answers = _expense_form_payload()
    answers["approved_request_id"] = draft_id

    state = http_service._expense_review_state(
        "draft-410",
        answers,
        proposal_store=store,
    )

    assert any(
        "exception_request store but its status is 'rejected'" in error
        for error in state.validation_errors
    )
    assert state.expense_report is None
    assert state.artifacts == {}


@pytest.mark.parametrize(
    "exception_status",
    [
        ExceptionStatus.PENDING,
        ExceptionStatus.REJECTED,
        ExceptionStatus.WITHDRAWN,
    ],
)
def test_expense_review_state_blocks_artifacts_when_exception_request_unapproved(
    exception_status: ExceptionStatus,
) -> None:
    store = PlannerProposalStore()
    draft_id = _seed_exception_request(store, status=exception_status)
    answers = _expense_form_payload()
    answers["approved_request_id"] = draft_id

    state = http_service._expense_review_state(
        "draft-410",
        answers,
        proposal_store=store,
    )

    assert any(
        f"exception_request store but its status is '{exception_status.value}'" in error
        for error in state.validation_errors
    )
    assert state.expense_report is None
    assert state.artifacts == {}


def test_expense_review_state_blocks_artifacts_on_traveler_mismatch() -> None:
    store = PlannerProposalStore()
    _seed_manager_review(store, traveler_name="Jamie Park")
    answers = _expense_form_payload()

    state = http_service._expense_review_state(
        "draft-410",
        answers,
        proposal_store=store,
    )

    assert any("is for traveler 'Jamie Park'" in error for error in state.validation_errors)
    assert state.expense_report is None
    assert state.artifacts == {}


def test_expense_review_state_blocks_artifacts_on_trip_mismatch() -> None:
    store = PlannerProposalStore()
    _seed_manager_review(store, trip_id="TRIP-OTHER")
    answers = _expense_form_payload()

    state = http_service._expense_review_state(
        "draft-410",
        answers,
        proposal_store=store,
    )

    assert any("is for trip 'TRIP-OTHER'" in error for error in state.validation_errors)
    assert state.expense_report is None
    assert state.artifacts == {}


def test_expense_review_state_blocks_artifacts_when_non_reimbursable() -> None:
    store = PlannerProposalStore()
    _seed_manager_review(store)
    answers = _expense_form_payload()
    answers["expense_description"] = "Personal spa massage"
    answers["expense_amount"] = "45.00"
    answers["expense_category"] = "meals"
    answers["receipt_total"] = "45.00"

    state = http_service._expense_review_state(
        "draft-410",
        answers,
        proposal_store=store,
    )

    assert any("non-reimbursable" in error.lower() for error in state.validation_errors)
    assert any("Policy block (non_reimbursable)" in warning for warning in state.review_warnings)
    assert state.expense_report is not None
    assert state.expense_report.approval_status == ApprovalStatus.FLAGGED
    assert state.artifacts == {}


def test_expense_review_state_emits_artifacts_when_linkage_valid(
    receipt_hosted_delivery,
) -> None:
    store = PlannerProposalStore()
    _seed_manager_review(store)
    answers = _expense_form_payload()

    state = http_service._expense_review_state(
        "draft-410",
        answers,
        proposal_store=store,
        export_service=http_service.ExportService(receipt_delivery=receipt_hosted_delivery),
    )

    linkage_errors = [
        error
        for error in state.validation_errors
        if "approved_request_id" in error.lower() or "approved request id" in error
    ]
    assert linkage_errors == []
    assert state.expense_report is not None
    assert state.expense_report.expenses[0].currency == "USD"
    assert state.artifacts != {}


def test_expense_review_state_honors_selected_currency(
    receipt_hosted_delivery,
) -> None:
    store = PlannerProposalStore()
    _seed_manager_review(store)
    answers = {**_expense_form_payload(), "expense_currency": "EUR"}

    state = http_service._expense_review_state(
        "draft-410",
        answers,
        proposal_store=store,
        export_service=http_service.ExportService(receipt_delivery=receipt_hosted_delivery),
    )

    assert state.expense_report is not None
    assert state.expense_report.expenses[0].currency == "EUR"


def test_expense_portal_detail_surfaces_validation_errors_when_approval_rescinded(
    expense_auth_header,
) -> None:
    """GET detail page re-validates linkage and renders errors even for saved drafts."""
    store = PlannerProposalStore()
    _seed_manager_review(store)
    client = TestClient(create_app(store), headers=expense_auth_header)

    # Save a valid expense draft while approval is still active.
    save_response = client.post(
        "/portal/expenses/review",
        data=_expense_form_payload(),
        follow_redirects=False,
    )
    assert save_response.status_code == 303
    location = save_response.headers["location"]
    draft_id = location.rstrip("/").split("/")[-1]

    # Rescind the approval by overwriting the stored review with REJECTED status.
    _seed_manager_review(store, status=http_service.ReviewStatus.REJECTED)

    # GET the detail page — must re-validate and surface the new linkage error.
    detail_response = client.get(f"/portal/expenses/{draft_id}")
    assert detail_response.status_code == 200
    assert "Validation notes" in detail_response.text
    assert "status is 'rejected', not approved" in html.unescape(detail_response.text)


def test_portal_draft_validation_returns_bad_request_without_saving() -> None:
    store = PlannerProposalStore()
    client = TestClient(create_app(store))

    response = client.post(
        "/portal/draft",
        data={"traveler_name": "Alex Rivera", "business_purpose": "Partner summit"},
    )

    assert response.status_code == 400
    assert 'data-template="validation-feedback"' in response.text
    assert "Complete the missing details before this draft can be saved." in response.text
    assert store.portal_drafts_by_id == {}
    assert re.search(
        r'<ul class="missing-fields">.*?<li><code>destination_zip</code></li>',
        response.text,
        re.DOTALL,
    )
    assert "Where are you headed and what" in response.text


def test_portal_draft_validation_rejects_invalid_present_payload_without_saving() -> None:
    store = PlannerProposalStore()
    client = TestClient(create_app(store))
    payload = _portal_form_payload()
    payload["destination_zip"] = "98A01"

    response = client.post("/portal/draft", data=payload)

    assert response.status_code == 400
    assert 'data-template="validation-feedback"' in response.text
    assert store.portal_drafts_by_id == {}
    assert "destination_zip:" in response.text
    assert '<ul class="missing-fields">' not in response.text
    assert '<ul class="validation-errors">' in response.text


def test_conflicting_chosen_or_lowest_fare_fields_are_flagged(monkeypatch, tmp_path) -> None:
    """Disagreeing itinerary vs policy fare fields must block save and submission."""
    _set_bootstrap_runtime_env(monkeypatch)
    store = PlannerProposalStore(state_path=tmp_path / "fare-conflict.sqlite3")
    client = TestClient(create_app(store))
    traveler = _bootstrap_auth_header(
        subject="traveler", permissions=(Permission.VIEW, Permission.CREATE)
    )
    payload = _portal_form_payload()
    payload.update(
        {
            "flight_pref_outbound.roundtrip_cost": "900.00",
            "selected_fare": "512.40",
            "lowest_cost_roundtrip": "389.90",
            "lowest_fare": "800.00",
        }
    )

    response = client.post("/portal/draft", data=payload, headers=traveler)

    assert response.status_code == 400
    assert 'data-template="validation-feedback"' in response.text
    assert store.portal_drafts_by_id == {}
    assert "Conflicting fare fields" in response.text
    assert (
        "flight_pref_outbound.roundtrip_cost is 900.00 but selected_fare is 512.40" in response.text
    )
    assert "lowest_cost_roundtrip is 389.90 but lowest_fare is 800.00" in response.text

    draft_id, _ = _create_portal_draft(client, payload=_portal_form_payload(), headers=traveler)
    draft = store.lookup_portal_draft(draft_id)
    assert draft is not None
    store.portal_drafts_by_id[draft_id] = replace(draft, answers=dict(payload))
    submit = client.post(f"/portal/review/{draft_id}/submit", headers=traveler)
    assert submit.status_code == 409
    assert "Conflicting fare fields" in submit.json()["detail"]
    assert (
        client.get(f"/portal/review/{draft_id}/artifacts/itinerary", headers=traveler).status_code
        == 409
    )
    store.close()


def test_handoff_draft_rejects_conflicting_fare_fields(monkeypatch) -> None:
    """Trip-planner handoff saves must reject divergent itinerary and policy fare pairs."""
    _set_runtime_env(monkeypatch)
    store = PlannerProposalStore()
    client = TestClient(create_app(store))
    prefill = client.post(
        "/portal/handoff",
        data={"business_purpose": "Regional partner summit"},
    )
    assert prefill.status_code == 200

    payload = _portal_form_payload()
    payload.update(
        {
            "flight_pref_outbound.roundtrip_cost": "900.00",
            "selected_fare": "512.40",
            "lowest_cost_roundtrip": "389.90",
            "lowest_fare": "800.00",
        }
    )
    response = client.post("/portal/handoff/draft", data=payload)

    assert response.status_code == 400
    assert 'data-template="validation-feedback"' in response.text
    assert store.portal_drafts_by_id == {}
    assert "Conflicting fare fields" in response.text
    assert (
        "flight_pref_outbound.roundtrip_cost is 900.00 but selected_fare is 512.40" in response.text
    )


def test_portal_draft_mirrors_itinerary_fare_fields_into_policy_answers(
    monkeypatch, tmp_path
) -> None:
    """The portal form collects each fare once; validation mirrors policy-readiness keys."""
    _set_bootstrap_runtime_env(monkeypatch)
    store = PlannerProposalStore(state_path=tmp_path / "fare-mirror.sqlite3")
    client = TestClient(create_app(store))
    traveler = _bootstrap_auth_header(
        subject="traveler", permissions=(Permission.VIEW, Permission.CREATE)
    )
    payload = _portal_form_payload()
    payload.pop("selected_fare", None)
    payload.pop("lowest_fare", None)

    draft_id, _ = _create_portal_draft(client, payload=payload, headers=traveler)
    draft = store.lookup_portal_draft(draft_id)
    assert draft is not None
    assert draft.answers["flight_pref_outbound.roundtrip_cost"] == "455.25"
    assert draft.answers["lowest_cost_roundtrip"] == "430.00"
    assert draft.answers["selected_fare"] == "455.25"
    assert draft.answers["lowest_fare"] == "430.00"
    store.close()


def test_portal_handoff_api_persists_aligned_fare_answers(monkeypatch, tmp_path) -> None:
    """API handoff preparation must store the same aligned answers used on submit."""
    _set_bootstrap_runtime_env(monkeypatch)
    store = PlannerProposalStore(state_path=tmp_path / "handoff-fare-mirror.sqlite3")
    client = TestClient(create_app(store))
    traveler = _bootstrap_auth_header(
        subject="traveler", permissions=(Permission.VIEW, Permission.CREATE)
    )
    payload = _portal_form_payload()
    payload.pop("selected_fare", None)
    payload.pop("lowest_fare", None)
    response = client.post(
        "/api/planner/portal-handoffs",
        headers=traveler,
        json={
            "handoff_id": "fare-mirror-handoff",
            "snapshot_version": "v1",
            "answers": payload,
        },
    )
    assert response.status_code == 200, response.text
    draft = store.lookup_portal_draft(response.json()["draft_id"])
    assert draft is not None
    assert draft.answers["selected_fare"] == "455.25"
    assert draft.answers["lowest_fare"] == "430.00"
    submitted = client.post(
        f"/portal/review/{draft.draft_id}/submit",
        headers=traveler,
    )
    assert submitted.status_code == 200, submitted.text
    store.close()


def test_draft_correction_reconciles_stale_policy_fare_before_validation(
    monkeypatch, tmp_path
) -> None:
    """Legacy stored policy fares must not block correction when only itinerary fares post."""
    _set_bootstrap_runtime_env(monkeypatch)
    store = PlannerProposalStore(state_path=tmp_path / "fare-edit-reconcile.sqlite3")
    client = TestClient(create_app(store))
    traveler = _bootstrap_auth_header(
        subject="traveler", permissions=(Permission.VIEW, Permission.CREATE)
    )
    manager = _bootstrap_auth_header(
        subject="manager", permissions=(Permission.VIEW, Permission.APPROVE)
    )
    payload = _portal_form_payload()
    draft_id = _draft_in_changes_requested(client, store, payload, traveler, manager)
    draft = store.lookup_portal_draft(draft_id)
    assert draft is not None
    store.portal_drafts_by_id[draft_id] = replace(
        draft,
        answers={
            **draft.answers,
            "selected_fare": "512.40",
            "lowest_fare": "800.00",
        },
    )
    browser_post = {
        key: value for key, value in payload.items() if key not in {"selected_fare", "lowest_fare"}
    }
    browser_post["flight_pref_outbound.roundtrip_cost"] = "500.00"
    browser_post["lowest_cost_roundtrip"] = "410.00"

    edited = client.post(
        f"/portal/draft/{draft_id}/edit",
        headers=traveler,
        data=browser_post,
        follow_redirects=False,
    )

    assert edited.status_code == 303
    answers = store.lookup_portal_draft(draft_id).answers
    assert answers["flight_pref_outbound.roundtrip_cost"] == "500.00"
    assert answers["selected_fare"] == "500.00"
    assert answers["lowest_cost_roundtrip"] == "410.00"
    assert answers["lowest_fare"] == "410.00"
    store.close()


@pytest.mark.parametrize(
    ("itinerary_field", "policy_field"),
    [
        ("flight_pref_outbound.roundtrip_cost", "selected_fare"),
        ("lowest_cost_roundtrip", "lowest_fare"),
    ],
)
def test_draft_correction_clears_blank_itinerary_fare_and_stale_policy_counterpart(
    monkeypatch, tmp_path, itinerary_field: str, policy_field: str
) -> None:
    """Blanking an itinerary fare while omitting its policy twin must drop both keys."""
    _set_bootstrap_runtime_env(monkeypatch)
    store = PlannerProposalStore(state_path=tmp_path / "fare-edit-blank.sqlite3")
    client = TestClient(create_app(store))
    traveler = _bootstrap_auth_header(
        subject="traveler", permissions=(Permission.VIEW, Permission.CREATE)
    )
    manager = _bootstrap_auth_header(
        subject="manager", permissions=(Permission.VIEW, Permission.APPROVE)
    )
    payload = _portal_form_payload()
    draft_id = _draft_in_changes_requested(client, store, payload, traveler, manager)
    draft = store.lookup_portal_draft(draft_id)
    assert draft is not None
    assert itinerary_field in draft.answers
    assert policy_field in draft.answers
    browser_post = {
        key: value
        for key, value in payload.items()
        if key not in {"selected_fare", "lowest_fare", itinerary_field}
    }
    browser_post[itinerary_field] = ""

    edited = client.post(
        f"/portal/draft/{draft_id}/edit",
        headers=traveler,
        data=browser_post,
        follow_redirects=False,
    )

    assert edited.status_code == 303, edited.text
    answers = store.lookup_portal_draft(draft_id).answers
    assert itinerary_field not in answers
    assert policy_field not in answers
    store.close()


def test_draft_correction_rejects_conflicting_fare_fields(monkeypatch, tmp_path) -> None:
    """Correction posts with disagreeing itinerary and policy fares must not save."""
    _set_bootstrap_runtime_env(monkeypatch)
    store = PlannerProposalStore(state_path=tmp_path / "fare-edit-conflict.sqlite3")
    client = TestClient(create_app(store))
    traveler = _bootstrap_auth_header(
        subject="traveler", permissions=(Permission.VIEW, Permission.CREATE)
    )
    manager = _bootstrap_auth_header(
        subject="manager", permissions=(Permission.VIEW, Permission.APPROVE)
    )
    draft_id = _draft_in_changes_requested(client, store, _portal_form_payload(), traveler, manager)
    before = store.lookup_portal_draft(draft_id).answers
    edited = client.post(
        f"/portal/draft/{draft_id}/edit",
        headers=traveler,
        data={
            **_portal_form_payload(),
            "flight_pref_outbound.roundtrip_cost": "900.00",
            "selected_fare": "512.40",
            "lowest_cost_roundtrip": "389.90",
            "lowest_fare": "800.00",
        },
    )

    assert edited.status_code == 400
    assert "Conflicting fare fields" in edited.text
    assert store.lookup_portal_draft(draft_id).answers == before
    store.close()


def test_portal_review_allows_optional_fields_to_remain_blank(monkeypatch) -> None:
    _set_runtime_env(monkeypatch)
    client = TestClient(create_app(PlannerProposalStore()))
    payload = _portal_form_payload()
    for field_name in (
        "cost_center",
        "event_registration_cost",
        "flight_pref_outbound.carrier_flight",
        "flight_pref_return.carrier_flight",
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
        "ground_transport_pref",
        "notes",
    ):
        payload.pop(field_name)

    draft_id, _location = _create_portal_draft(client, payload=payload)
    response = _get_portal_review(client, draft_id)

    assert response.status_code == 200
    assert 'data-template="review-summary"' in response.text
    assert "Missing required inputs" not in response.text
    # Without a lowest roundtrip fare, policy comparison may block artifact generation.
    assert "Policy check" in response.text
    assert "Generated artifacts" not in response.text


def test_portal_review_persists_policy_readiness_answers(monkeypatch) -> None:
    _set_runtime_env(monkeypatch)
    client = TestClient(create_app(PlannerProposalStore()))

    draft_id, _location = _create_portal_draft(client)
    response = _get_portal_review(client, draft_id)

    assert response.status_code == 200
    assert 'data-template="review-summary"' in response.text
    assert "<dt>booking_date</dt>" in response.text
    assert f"<dd>{(date.today() - timedelta(days=21)).isoformat()}</dd>" in response.text
    assert "<dt>cabin_class</dt>" in response.text
    assert "<dd>economy</dd>" in response.text
    assert "<dt>driving_cost</dt>" in response.text
    assert "<dd>120.00</dd>" in response.text


def test_portal_generates_review_artifacts_and_submission(monkeypatch) -> None:
    _set_runtime_env(monkeypatch)
    client = TestClient(create_app(PlannerProposalStore()))

    draft_id, _location = _create_portal_draft(client)
    response = _get_portal_review(client, draft_id)

    assert response.status_code == 200
    assert 'data-template="review-summary"' in response.text
    assert "Policy check" in response.text
    assert "Generated artifacts" in response.text
    assert "dev-token" not in response.text
    assert "planner-static-client" in response.text
    assert "Signed in with a development access token" in response.text
    for jargon in _REVIEW_SUMMARY_INTERNAL_JARGON:
        assert jargon not in response.text

    itinerary = client.get(
        f"/portal/review/{draft_id}/artifacts/itinerary",
        headers=AUTH_HEADER,
    )
    summary = client.get(
        f"/portal/review/{draft_id}/artifacts/summary",
        headers=AUTH_HEADER,
    )
    submit = client.post(
        f"/portal/review/{draft_id}/submit",
        headers=AUTH_HEADER,
        follow_redirects=True,
    )

    assert itinerary.status_code == 200
    assert itinerary.content.startswith(b"PK")
    assert summary.status_code == 200
    assert summary.content
    assert summary.headers["content-type"].startswith(("application/pdf", "text/plain"))
    assert submit.status_code == 200
    assert "Submission result" in submit.text
    assert "Your travel request was submitted successfully." in submit.text
    for jargon in _REVIEW_SUMMARY_INTERNAL_JARGON:
        assert jargon not in submit.text


def test_portal_replay_preserves_established_trip_id_after_upgrade(monkeypatch, tmp_path) -> None:
    _set_runtime_env(monkeypatch)
    state_path = tmp_path / "legacy-trip-id.sqlite3"
    monkeypatch.setattr(
        canonical,
        "_default_trip_id",
        lambda plan: f"TRIP-{plan.depart_date:%Y%m%d}-{canonical._slugify(plan.traveler_name)}",
    )
    first_store = PlannerProposalStore(state_path=state_path)
    first_client = TestClient(create_app(first_store))
    draft_id, _location = _create_portal_draft(first_client)

    first_submit = first_client.post(
        f"/portal/review/{draft_id}/submit",
        headers=AUTH_HEADER,
        follow_redirects=True,
    )

    assert first_submit.status_code == 200
    legacy_id = next(iter(first_store.plans_by_trip_id))
    assert legacy_id == f"TRIP-{date.today() + timedelta(days=45):%Y%m%d}-ALEX-RIVERA"

    monkeypatch.setattr(
        canonical,
        "_default_trip_id",
        lambda plan: (
            f"TRIP-{plan.depart_date:%Y%m%d}-{canonical._slugify(plan.traveler_name)}-NEW-HASH-ID"
        ),
    )
    replay_store = PlannerProposalStore(state_path=state_path)
    replay_client = TestClient(create_app(replay_store))
    replay = replay_client.post(
        f"/portal/review/{draft_id}/submit",
        headers=AUTH_HEADER,
        follow_redirects=True,
    )

    assert replay.status_code == 200
    assert set(replay_store.plans_by_trip_id) == {legacy_id}
    linked_ids = {
        stored.request.trip_id
        for stored in replay_store.proposals_by_execution_id.values()
        if stored.request.payload.get("draft_id") == draft_id
    }
    assert linked_ids == {legacy_id}
    manager_review = replay_store.lookup_manager_review_for_draft(draft_id)
    assert manager_review is not None
    assert manager_review.trip_plan.trip_id == legacy_id


def test_portal_conflicting_linked_trip_ids_return_conflict(monkeypatch) -> None:
    _set_runtime_env(monkeypatch)
    store = PlannerProposalStore()
    client = TestClient(create_app(store))
    draft_id, _location = _create_portal_draft(client)
    assert (
        client.post(
            f"/portal/review/{draft_id}/submit",
            headers=AUTH_HEADER,
        ).status_code
        == 200
    )
    draft = store.portal_drafts_by_id[draft_id]
    assert draft.submission_response is not None
    conflicting_response = draft.submission_response.model_copy(deep=True)
    conflicting_response.result_payload["trip_id"] = "TRIP-CONFLICTING-ID"
    store.portal_drafts_by_id[draft_id] = replace(
        draft,
        submission_response=conflicting_response,
    )
    plans_before = deepcopy(store.plans_by_trip_id)
    proposals_before = deepcopy(store.proposals_by_execution_id)
    manager_review_before = deepcopy(store.lookup_manager_review_for_draft(draft_id))

    response = client.post(
        f"/portal/review/{draft_id}/submit",
        headers=AUTH_HEADER,
    )

    assert response.status_code == 409
    assert "conflicting linked trip IDs" in response.json()["detail"]
    assert store.plans_by_trip_id == plans_before
    assert store.proposals_by_execution_id == proposals_before
    assert store.lookup_manager_review_for_draft(draft_id) == manager_review_before
    artifact = client.get(
        f"/portal/review/{draft_id}/artifacts/itinerary",
        headers=AUTH_HEADER,
    )
    assert artifact.status_code == 409
    assert "conflicting linked trip IDs" in artifact.json()["detail"][0]


def test_portal_submit_rejects_blocking_policy_verdict(monkeypatch) -> None:
    _set_runtime_env(monkeypatch)
    store = PlannerProposalStore()
    client = TestClient(create_app(store))
    original_portal_review_state = http_service.portal_review_state_for_persisted_draft

    def blocked_portal_review_state(*args, **kwargs):
        review = original_portal_review_state(*args, **kwargs)
        return replace(review, policy_blocking_codes=["fare_evidence"])

    monkeypatch.setattr(
        http_service,
        "portal_review_state_for_persisted_draft",
        blocked_portal_review_state,
    )
    draft_id, _location = _create_portal_draft(client)

    submit = client.post(
        f"/portal/review/{draft_id}/submit",
        headers=AUTH_HEADER,
        follow_redirects=False,
    )

    assert submit.status_code == 409
    assert submit.json()["detail"]["blocking_codes"] == ["fare_evidence"]
    assert store.lookup_manager_review_for_draft(draft_id) is None
    assert store.proposals_by_execution_id == {}


@pytest.mark.parametrize(
    ("trip_rule", "airfare_rule", "blocking_codes", "score_effects"),
    [
        pytest.param(
            ("error", True),
            ("error", True),
            ["PARITY-BUDGET", "PARITY-BUDGET"],
            [("hard_block", True), ("hard_block", True)],
            id="blocking-error",
        ),
        pytest.param(("error", False), ("error", False), [], [], id="non-blocking-error"),
        pytest.param(
            ("warning", True),
            ("warning", True),
            [],
            [("soft_penalty", False), ("soft_penalty", False)],
            id="warning-with-blocking-flag",
        ),
        pytest.param(
            ("warning", False),
            ("warning", False),
            [],
            [("soft_penalty", False), ("soft_penalty", False)],
            id="non-blocking-warning",
        ),
        pytest.param(("info", True), ("info", True), [], [], id="info-with-blocking-flag"),
        pytest.param(
            ("error", False),
            ("warning", True),
            [],
            [("soft_penalty", False)],
            id="mixed-severity",
        ),
        pytest.param(
            ("error", True),
            ("warning", True),
            ["PARITY-BUDGET"],
            [("hard_block", True), ("soft_penalty", False)],
            id="one-effective-blocker",
        ),
    ],
)
def test_portal_and_planner_validation_blocking_parity(
    monkeypatch: pytest.MonkeyPatch,
    trip_rule: tuple[str, bool],
    airfare_rule: tuple[str, bool],
    blocking_codes: list[str],
    score_effects: list[tuple[str, bool]],
) -> None:
    vetoes = bool(blocking_codes)
    _set_runtime_env(monkeypatch)
    trip_severity, trip_blocking = trip_rule
    airfare_severity, airfare_blocking = airfare_rule
    monkeypatch.setenv(
        "POLICY_CONFIG",
        "rules:\n"
        "  - type: budget_limit\n"
        "    name: parity_trip_budget\n"
        "    code: PARITY-BUDGET\n"
        f"    severity: {trip_severity}\n"
        f"    blocking: {str(trip_blocking).lower()}\n"
        "    trip_limit: 1\n"
        "  - type: budget_limit\n"
        "    name: parity_airfare_budget\n"
        "    code: PARITY-BUDGET\n"
        f"    severity: {airfare_severity}\n"
        f"    blocking: {str(airfare_blocking).lower()}\n"
        "    category_limits: {airfare: 1}\n",
    )
    store = PlannerProposalStore()
    client = TestClient(create_app(store))
    draft_id, _location = _create_portal_draft(client)
    draft = store.lookup_portal_draft(draft_id)
    assert draft is not None
    review = portal_review.portal_review_state_for_persisted_draft(
        draft,
        store,
        required_fields=http_service._PORTAL_REQUIRED_FIELDS,
        canonical_payload_builder=http_service._canonical_payload_from_answers,
        generate_artifacts=False,
    )
    plan = review.trip_plan
    assert plan is not None
    portal_review_response = _get_portal_review(client, draft_id)
    assert portal_review_response.status_code == 200
    assert ("Submit request" in portal_review_response.text) is (not vetoes)
    portal_artifact = client.get(
        f"/portal/review/{draft_id}/artifacts/itinerary", headers=AUTH_HEADER
    )
    assert portal_artifact.status_code == (403 if vetoes else 200)
    if vetoes:
        assert portal_artifact.json()["detail"]["blocking_codes"] == blocking_codes

    portal_submit = client.post(f"/portal/review/{draft_id}/submit", headers=AUTH_HEADER)
    planner_submit = client.post(
        "/api/planner/proposals",
        headers=AUTH_HEADER,
        json={
            "trip_plan": plan.model_dump(mode="json"),
            "request": {
                "trip_id": plan.trip_id,
                "proposal_id": "proposal-validation-parity",
                "proposal_version": "v1",
            },
        },
    )
    assert planner_submit.status_code == 200
    submission = planner_submit.json()
    execution_id = submission["result_payload"]["execution_id"]
    planner_status = client.get(
        f"/api/planner/proposals/proposal-validation-parity/executions/{execution_id}",
        headers=AUTH_HEADER,
    )
    assert planner_status.status_code == 200
    status = planner_status.json()
    planner_evaluation = client.get(
        f"/api/planner/executions/{execution_id}/evaluation-result", headers=AUTH_HEADER
    )
    assert planner_evaluation.status_code == 200
    result = planner_evaluation.json()
    planner_snapshot = client.get(
        "/api/planner/policy-snapshot",
        params={"trip_id": plan.trip_id},
        headers=AUTH_HEADER,
    )
    assert planner_snapshot.status_code == 200
    snapshot = planner_snapshot.json()

    assert portal_submit.status_code == (409 if vetoes else 200)
    assert (
        submission["submission_status"]
        == status["submission_status"]
        == ("failed" if vetoes else "pending")
    )
    assert review.policy_blocking_codes == blocking_codes
    assert review.policy_snapshot is not None
    assert (
        review.policy_snapshot.policy_status
        == snapshot["policy_status"]
        == ("fail" if vetoes else "pass")
    )
    trip_effectively_blocks = trip_severity == "error" and trip_blocking
    assert review.policy_snapshot.budget_rules["blocking"] is trip_effectively_blocks
    assert snapshot["budget_rules"]["blocking"] is trip_effectively_blocks
    assert submission["result_payload"].get("blocking_codes", []) == blocking_codes
    assert status["result_payload"].get("blocking_codes", []) == blocking_codes
    assert [issue["code"] for issue in result["blocking_issues"]] == blocking_codes
    if vetoes:
        assert portal_submit.json()["detail"]["blocking_codes"] == blocking_codes
    manager_review = store.lookup_manager_review_for_draft(draft_id)
    assert (manager_review is None) is vetoes
    assert result["outcome"] == ("non_compliant" if vetoes else "compliant")
    assert result["policy_result"]["status"] == ("fail" if vetoes else "pass")
    score = result["score_explanation"]
    assert score["hard_blocked"] is vetoes
    assert (score["final_preference_score"] == 0) is vetoes
    assert any(effect["category"] == "preference_tradeoff" for effect in score["effects"]) is (
        not vetoes
    )

    issues = [
        issue for issue in result["policy_result"]["issues"] if issue["code"] == "PARITY-BUDGET"
    ]
    messages = [
        f"Estimated cost {plan.estimated_cost} exceeds trip limit 1",
        f"Planned airfare spend {plan.expense_breakdown['airfare']} exceeds limit 1",
    ]
    assert [issue["message"] for issue in issues] == messages
    if manager_review is not None:
        assert manager_review.policy_snapshot.policy_status == "pass"
        assert manager_review.policy_result.status == "pass"
        assert [
            issue.message
            for issue in manager_review.policy_result.issues
            if issue.code == "PARITY-BUDGET"
        ] == messages
    snapshot_triggers = [
        trigger for trigger in snapshot["approval_triggers"] if trigger["code"] == "PARITY-BUDGET"
    ]
    assert [(trigger["blocking"], trigger["summary"]) for trigger in snapshot_triggers] == [
        (severity == "error" and blocking, message)
        for (severity, blocking), message in zip((trip_rule, airfare_rule), messages, strict=True)
    ]
    assert [issue["context"]["rule_name"] for issue in issues] == [
        "parity_trip_budget",
        "parity_airfare_budget",
    ]
    assert [
        (effect["category"], effect["blocking"])
        for effect in score["effects"]
        if effect["code"] == "PARITY-BUDGET"
    ] == score_effects
    for issue, (severity, blocking) in zip(issues, (trip_rule, airfare_rule), strict=True):
        assert issue["severity"] == severity
        assert issue["context"]["blocking"] is blocking
        assert issue["message"] in portal_review_response.text
        if not vetoes:
            assert issue["message"] in portal_submit.text


def test_portal_draft_submission_redirects_without_authorization_header(
    monkeypatch,
) -> None:
    _set_runtime_env(monkeypatch)
    client = TestClient(create_app(PlannerProposalStore()))

    response = client.post(
        "/portal/draft",
        data=_portal_form_payload(),
        follow_redirects=False,
    )

    assert response.status_code == 303
    location = response.headers["location"]
    assert "/portal/review/" in location


def test_submission_creates_manager_review_queue_entry(monkeypatch) -> None:
    _set_runtime_env(monkeypatch)
    store = PlannerProposalStore()
    client = TestClient(create_app(store))

    draft_id, _location = _create_portal_draft(client)

    submit = client.post(
        f"/portal/review/{draft_id}/submit",
        headers=AUTH_HEADER,
        follow_redirects=True,
    )

    assert submit.status_code == 200
    assert "Submission result" in submit.text
    assert "Your travel request was submitted successfully." in submit.text
    for jargon in _REVIEW_SUMMARY_INTERNAL_JARGON:
        assert jargon not in submit.text
    review = store.lookup_manager_review_for_draft(draft_id)
    assert review is not None
    queue = client.get("/portal/manager/reviews", headers=AUTH_HEADER)
    detail = client.get(
        f"/portal/manager/reviews/{review.review_id}",
        headers=AUTH_HEADER,
    )

    assert queue.status_code == 200
    assert review.trip_plan.traveler_name in queue.text
    assert "pending_manager_review" in queue.text
    assert detail.status_code == 200
    assert "Current policy posture" in detail.text
    assert "Required follow-up" in detail.text


def test_manager_review_decision_updates_status_and_history(monkeypatch) -> None:
    _set_bootstrap_runtime_env(monkeypatch)
    store = PlannerProposalStore()
    client = TestClient(create_app(store))

    draft_id, _location = _create_portal_draft(client)
    traveler_header = _bootstrap_auth_header(
        subject="traveler",
        permissions=(Permission.CREATE,),
    )

    client.post(
        f"/portal/review/{draft_id}/submit",
        headers=traveler_header,
        follow_redirects=True,
    )
    review = store.lookup_manager_review_for_draft(draft_id)
    assert review is not None

    manager_header = _bootstrap_auth_header(
        subject="manager-reviewer",
        permissions=(Permission.VIEW, Permission.APPROVE),
    )

    decision = client.post(
        f"/portal/manager/reviews/{review.review_id}/decision",
        headers=manager_header,
        data={
            "actor_id": "manager-17",
            "action": "request_changes",
            "rationale": "Need a clearer justification before approval.",
        },
        follow_redirects=True,
    )

    assert decision.status_code == 200
    assert "changes_requested" in decision.text
    assert "Need a clearer justification before approval." in decision.text
    updated = store.lookup_manager_review(review.review_id)
    assert updated is not None
    assert updated.status.value == "changes_requested"
    assert updated.trip_plan.approval_history[-1].outcome.value == "flagged"
    assert updated.trip_plan.approval_history[-1].approver_id == "manager-reviewer"


def _seed_tiered_exception(
    client: TestClient,
    draft_id: str,
    creator: dict[str, str],
    *,
    exception_type: str,
    amount: str,
) -> None:
    assert (
        client.post(
            f"/portal/review/{draft_id}/exceptions",
            headers=creator,
            data={
                "exception_type": exception_type,
                "amount": amount,
                "justification": ("Documented business need for this routed exception tier. " * 2),
                "supporting_doc": "docs/exception-policy.md",
            },
            follow_redirects=False,
        ).status_code
        == 303
    )


def _decide_exception(
    client: TestClient,
    draft_id: str,
    index: int,
    headers: dict[str, str],
    *,
    decision: str = "approve",
    actor_role: str = "approver",
    form_actor: str | None = None,
    omit_decision: bool = False,
    form_body: str | None = None,
):
    url = f"/portal/admin/exceptions/{draft_id}/{index}/decision?actor_role={actor_role}"
    if form_body is not None:
        encoded_headers = {
            **headers,
            "content-type": "application/x-www-form-urlencoded",
        }
        return client.post(
            url,
            headers=encoded_headers,
            content=form_body,
            follow_redirects=False,
        )
    payload: dict[str, str] = {"notes": "Tier authority check."}
    if not omit_decision:
        payload["decision"] = decision
    if form_actor is not None:
        payload["actor_id"] = form_actor
    return client.post(url, headers=headers, data=payload, follow_redirects=False)


def _set_tier_entitlements(monkeypatch, mapping: dict[str, str]) -> None:
    monkeypatch.setenv(EXCEPTION_TIER_ENTITLEMENT_ENV_VAR, json.dumps(mapping))


def _short_notice_portal_payload(city_state: str, notice_days: int) -> dict[str, str]:
    today = date.today()
    depart_date = today + timedelta(days=notice_days)
    return_date = depart_date + timedelta(days=4)
    payload = _portal_form_payload()
    payload.update(
        {
            "city_state": city_state,
            "hotel.city_state": city_state,
            "event_dates": (
                f"{(depart_date + timedelta(days=1)).strftime('%m/%d/%Y')} - "
                f"{(depart_date + timedelta(days=3)).strftime('%m/%d/%Y')}"
            ),
            "depart_date": depart_date.isoformat(),
            "return_date": return_date.isoformat(),
            "flight_pref_outbound.depart_time": f"{depart_date.isoformat()}T07:15",
            "flight_pref_outbound.arrive_time": f"{depart_date.isoformat()}T09:40",
            "flight_pref_return.depart_time": f"{return_date.isoformat()}T18:10",
            "flight_pref_return.arrive_time": f"{return_date.isoformat()}T20:30",
            "booking_date": today.isoformat(),
        }
    )
    return payload


@pytest.mark.parametrize(
    ("city_state", "notice_days"),
    [("Denver, CO", 3), ("London, United Kingdom", 10)],
    ids=["domestic-3-days", "international-10-days"],
)
@pytest.mark.parametrize("decision", ["approve", "reject", None], ids=lambda d: d or "pending")
def test_approved_advance_booking_exception_unblocks_submit_and_downloads(
    monkeypatch, city_state: str, notice_days: int, decision: str | None
) -> None:
    """Only an approved advance_booking exception waives the blocking ADV-001 gate."""

    _set_bootstrap_runtime_env(monkeypatch)
    client = TestClient(create_app(PlannerProposalStore()))
    traveler = _bootstrap_auth_header(
        subject="traveler-1",
        permissions=tuple(
            sorted(DEFAULT_ROLES[RoleName.TRAVELER].permissions, key=lambda p: p.value)
        ),
    )
    approver = _bootstrap_auth_header(
        subject="approver-1",
        permissions=tuple(
            sorted(DEFAULT_ROLES[RoleName.APPROVER].permissions, key=lambda p: p.value)
        ),
    )
    draft_id, _location = _create_portal_draft(
        client,
        payload=_short_notice_portal_payload(city_state, notice_days),
        headers=traveler,
    )

    blocked_submit = client.post(f"/portal/review/{draft_id}/submit", headers=traveler)
    assert blocked_submit.status_code == 409
    assert blocked_submit.json()["detail"]["blocking_codes"] == ["ADV-001"]

    _seed_tiered_exception(
        client, draft_id, traveler, exception_type="advance_booking", amount="450"
    )
    if decision is not None:
        assert (
            _decide_exception(client, draft_id, 0, approver, decision=decision).status_code == 303
        )

    submit = client.post(f"/portal/review/{draft_id}/submit", headers=traveler)
    itinerary = client.get(f"/portal/review/{draft_id}/artifacts/itinerary", headers=traveler)
    if decision == "approve":
        assert submit.status_code == 200, submit.text
        assert itinerary.status_code == 200
        assert itinerary.content.startswith(b"PK")
    else:
        assert submit.status_code == 409
        assert submit.json()["detail"]["blocking_codes"] == ["ADV-001"]
        assert itinerary.status_code == 403
        assert itinerary.json()["detail"]["blocking_codes"] == ["ADV-001"]


def _role_auth_header(subject: str, role: RoleName) -> dict[str, str]:
    return _bootstrap_auth_header(
        subject=subject,
        permissions=tuple(sorted(DEFAULT_ROLES[role].permissions, key=lambda p: p.value)),
    )


def test_exception_decision_redirect_succeeds_for_approver_without_configure(
    monkeypatch,
) -> None:
    """A pre-submission decision must land on a page the decider is allowed to open."""

    _set_bootstrap_runtime_env(monkeypatch)
    store = PlannerProposalStore()
    client = TestClient(create_app(store))
    traveler = _role_auth_header("traveler-1", RoleName.TRAVELER)
    cases = [
        ("approver-1", RoleName.APPROVER, "approver", "/portal/review/{draft_id}"),
        ("finance-1", RoleName.FINANCE_ADMIN, "approver", "/portal/review/{draft_id}"),
        (
            "finance-2",
            RoleName.FINANCE_ADMIN,
            "finance_admin",
            "/portal/review/{draft_id}",
        ),
        ("system-1", RoleName.SYSTEM_ADMIN, "approver", "/portal/admin"),
    ]
    for subject, role, actor_role, expected_path in cases:
        draft_id, _location = _create_portal_draft(
            client,
            payload=_short_notice_portal_payload("Denver, CO", 3),
            headers=traveler,
        )
        _seed_tiered_exception(
            client, draft_id, traveler, exception_type="advance_booking", amount="450"
        )
        assert store.lookup_manager_review_for_draft(draft_id) is None

        decision = client.post(
            f"/portal/admin/exceptions/{draft_id}/0/decision?actor_role={actor_role}",
            headers=_role_auth_header(subject, role),
            data={"decision": "approve", "notes": "Approved"},
            follow_redirects=True,
        )

        assert [hop.status_code for hop in decision.history] == [303], role
        assert decision.status_code == 200, (role, decision.text)
        assert decision.url.path == expected_path.format(draft_id=draft_id), role
        assert store.list_exception_requests(draft_id)[0].status == ExceptionStatus.APPROVED


def test_manager_decision_redirects_stay_open_to_approver_without_configure(
    monkeypatch,
) -> None:
    """After submission, every approver decision redirect resolves to a 200 page."""

    _set_bootstrap_runtime_env(monkeypatch)
    store = PlannerProposalStore()
    client = TestClient(create_app(store))
    traveler = _role_auth_header("traveler-1", RoleName.TRAVELER)
    approver = _role_auth_header("approver-1", RoleName.APPROVER)
    draft_id, _location = _create_portal_draft(
        client,
        payload=_short_notice_portal_payload("Denver, CO", 3),
        headers=traveler,
    )
    _seed_tiered_exception(
        client, draft_id, traveler, exception_type="advance_booking", amount="450"
    )
    _seed_tiered_exception(
        client, draft_id, traveler, exception_type="advance_booking", amount="300"
    )
    assert _decide_exception(client, draft_id, 0, approver).status_code == 303
    submit = client.post(f"/portal/review/{draft_id}/submit", headers=traveler)
    assert submit.status_code == 200, submit.text
    review = store.lookup_manager_review_for_draft(draft_id)
    assert review is not None
    review_path = f"/portal/manager/reviews/{review.review_id}"

    exception_decision = client.post(
        f"/portal/admin/exceptions/{draft_id}/1/decision?actor_role=approver",
        headers=approver,
        data={"decision": "reject", "notes": "Second request not needed."},
        follow_redirects=True,
    )
    assert exception_decision.status_code == 200, exception_decision.text
    assert exception_decision.url.path == review_path

    review_decision = client.post(
        f"{review_path}/decision?actor_role=approver",
        headers=approver,
        data={"action": "approve", "rationale": "Within policy."},
        follow_redirects=True,
    )
    assert [hop.status_code for hop in review_decision.history] == [303]
    assert review_decision.status_code == 200, review_decision.text
    assert review_decision.url.path == review_path


def test_exception_approval_enforces_tier(monkeypatch, tmp_path: Path) -> None:
    """Routed exception levels must be backed by authenticated tier entitlement."""

    _set_bootstrap_runtime_env(monkeypatch)
    state_path = tmp_path / "tier-state.sqlite3"
    store = PlannerProposalStore(state_path=state_path)
    client = TestClient(create_app(store))
    draft_id, _location = _create_portal_draft(client)
    creator = _bootstrap_auth_header(subject="traveler", permissions=(Permission.CREATE,))

    # index 0 -> manager (base level, small amount)
    _seed_tiered_exception(
        client, draft_id, creator, exception_type="advance_booking", amount="250"
    )
    # index 1 -> director (amount >= 5,000)
    _seed_tiered_exception(
        client, draft_id, creator, exception_type="advance_booking", amount="6000"
    )
    # index 2 -> board (amount >= 20,000)
    _seed_tiered_exception(
        client, draft_id, creator, exception_type="advance_booking", amount="25000"
    )
    # index 3 -> manager now, director after the 48-hour escalation applied below
    _seed_tiered_exception(
        client, draft_id, creator, exception_type="advance_booking", amount="250"
    )

    seeded = store.list_exception_requests(draft_id)
    assert [item.approval_level for item in seeded] == [
        ExceptionApprovalLevel.MANAGER,
        ExceptionApprovalLevel.DIRECTOR,
        ExceptionApprovalLevel.BOARD,
        ExceptionApprovalLevel.MANAGER,
    ]

    generic = _bootstrap_auth_header(
        subject="generic-approver",
        permissions=(Permission.VIEW, Permission.APPROVE),
    )

    def assert_untouched(index: int) -> None:
        stored = store.list_exception_requests(draft_id)[index]
        assert stored.status is ExceptionStatus.PENDING
        assert stored.approval is None

    # No entitlements configured at all: the deployment default fails closed.
    monkeypatch.delenv(EXCEPTION_TIER_ENTITLEMENT_ENV_VAR, raising=False)
    for blocked_index in (1, 2):
        assert (
            _decide_exception(
                client, draft_id, blocked_index, generic, decision="approve"
            ).status_code
            == 403
        )
        assert_untouched(blocked_index)

    # Generic approve still finalizes the baseline manager tier.
    assert _decide_exception(client, draft_id, 0, generic, decision="approve").status_code == 303
    approved_manager = store.list_exception_requests(draft_id)[0]
    assert approved_manager.status is ExceptionStatus.APPROVED
    assert approved_manager.approval is not None
    assert approved_manager.approval.approver_id == "generic-approver"
    assert approved_manager.approval.level is ExceptionApprovalLevel.MANAGER

    # Request-supplied identity/role fields are not authority.
    _set_tier_entitlements(monkeypatch, {"board-chair": "board", "director-1": "director"})
    spoofed = _decide_exception(
        client,
        draft_id,
        2,
        generic,
        decision="approve",
        actor_role="finance_admin",
        form_actor="board-chair",
    )
    assert spoofed.status_code == 403
    assert_untouched(2)

    # A director entitlement does not reach the board tier.
    director = _bootstrap_auth_header(
        subject="director-1",
        permissions=(Permission.VIEW, Permission.APPROVE),
    )
    assert _decide_exception(client, draft_id, 2, director, decision="approve").status_code == 403
    assert_untouched(2)

    # Rejecting is a decision at the routed tier too, so it is gated identically.
    assert _decide_exception(client, draft_id, 2, generic, decision="reject").status_code == 403
    assert_untouched(2)

    # The explicitly entitled board subject can finalize the board request.
    board = _bootstrap_auth_header(
        subject="board-chair",
        permissions=(Permission.VIEW, Permission.APPROVE),
    )
    assert _decide_exception(client, draft_id, 2, board, decision="approve").status_code == 303
    approved_board = store.list_exception_requests(draft_id)[2]
    assert approved_board.status is ExceptionStatus.APPROVED
    assert approved_board.approval is not None
    assert approved_board.approval.approver_id == "board-chair"
    assert approved_board.approval.level is ExceptionApprovalLevel.BOARD

    # ... and the director-entitled subject can finalize the director request.
    assert _decide_exception(client, draft_id, 1, director, decision="approve").status_code == 303
    assert store.list_exception_requests(draft_id)[1].status is ExceptionStatus.APPROVED

    # 48-hour escalation raises the tier of an otherwise manager-level request.
    raw = store.exception_requests_by_draft_id[draft_id][3]
    assert raw.escalate_if_overdue(reference_time=raw.requested_at + timedelta(hours=49))
    assert raw.approval_level is ExceptionApprovalLevel.DIRECTOR
    assert _decide_exception(client, draft_id, 3, generic, decision="approve").status_code == 403
    assert store.list_exception_requests(draft_id)[3].approval is None
    assert _decide_exception(client, draft_id, 3, director, decision="approve").status_code == 303
    escalated = store.list_exception_requests(draft_id)[3]
    assert escalated.status is ExceptionStatus.APPROVED
    assert escalated.approval is not None
    assert escalated.approval.approver_id == "director-1"

    # Every denial was recorded, and no denial mutated decision history.
    denials = [
        event
        for event in store.list_audit_events()
        if event.event_type is AuditEventType.EXCEPTION and event.outcome == "denied"
    ]
    assert len(denials) == 6
    assert {event.actor for event in denials} == {"generic-approver", "director-1"}
    assert all(
        event.metadata["reason"] == "insufficient_exception_tier_entitlement" for event in denials
    )


@pytest.mark.parametrize(
    ("amount", "stored_level", "required_level"),
    [
        ("25000", ExceptionApprovalLevel.MANAGER, ExceptionApprovalLevel.BOARD),
        ("250", ExceptionApprovalLevel.DIRECTOR, ExceptionApprovalLevel.DIRECTOR),
    ],
)
def test_exception_approval_records_enforced_tier_after_restart(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    amount: str,
    stored_level: ExceptionApprovalLevel,
    required_level: ExceptionApprovalLevel,
) -> None:
    """Approval history retains both derived authority and stored escalation."""
    _set_bootstrap_runtime_env(monkeypatch)
    state_path = tmp_path / "approval-tier.sqlite3"
    store = PlannerProposalStore(state_path=state_path)
    client = TestClient(create_app(store))
    draft_id, _location = _create_portal_draft(client)
    creator = _bootstrap_auth_header(subject="traveler", permissions=(Permission.CREATE,))
    _seed_tiered_exception(
        client, draft_id, creator, exception_type="advance_booking", amount=amount
    )
    store.exception_requests_by_draft_id[draft_id][0].approval_level = stored_level
    _set_tier_entitlements(monkeypatch, {"entitled-approver": required_level.value})
    approver = _bootstrap_auth_header(
        subject="entitled-approver", permissions=(Permission.VIEW, Permission.APPROVE)
    )
    assert _decide_exception(client, draft_id, 0, approver, decision="approve").status_code == 303
    restored = PlannerProposalStore(state_path=state_path)
    approved = restored.list_exception_requests(draft_id)[0]
    assert approved.status is ExceptionStatus.APPROVED
    assert approved.approval_level is required_level
    assert approved.approval is not None
    assert approved.approval.level is required_level
    assert approved.approval.approver_id == "entitled-approver"


@pytest.mark.parametrize(
    "bad_value", ["{not-json", '["director"]', '{"director": "chief"}', '{"": "board"}']
)
def test_exception_decision_rejects_malformed_tier_entitlements(
    monkeypatch: pytest.MonkeyPatch, bad_value: str
) -> None:
    """Invalid entitlement settings fail closed without changing a request."""
    _set_bootstrap_runtime_env(monkeypatch)
    store = PlannerProposalStore()
    client = TestClient(create_app(store))
    draft_id, _location = _create_portal_draft(client)
    creator = _bootstrap_auth_header(subject="traveler", permissions=(Permission.CREATE,))
    _seed_tiered_exception(
        client, draft_id, creator, exception_type="advance_booking", amount="6000"
    )
    approver = _bootstrap_auth_header(
        subject="director", permissions=(Permission.VIEW, Permission.APPROVE)
    )
    monkeypatch.setenv(EXCEPTION_TIER_ENTITLEMENT_ENV_VAR, bad_value)
    assert _decide_exception(client, draft_id, 0, approver, decision="approve").status_code == 503
    stored = store.list_exception_requests(draft_id)[0]
    assert stored.status is ExceptionStatus.PENDING
    assert stored.approval is None


def test_exception_denial_audit_survives_restart(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A denied decision must reach storage even when no later write occurs."""
    _set_bootstrap_runtime_env(monkeypatch)
    monkeypatch.delenv(EXCEPTION_TIER_ENTITLEMENT_ENV_VAR, raising=False)
    state_path = tmp_path / "denial-state.sqlite3"
    store = PlannerProposalStore(state_path=state_path)
    client = TestClient(create_app(store))
    draft_id, _location = _create_portal_draft(client)
    creator = _bootstrap_auth_header(subject="traveler", permissions=(Permission.CREATE,))
    _seed_tiered_exception(
        client, draft_id, creator, exception_type="advance_booking", amount="25000"
    )
    approver = _bootstrap_auth_header(
        subject="generic", permissions=(Permission.VIEW, Permission.APPROVE)
    )
    assert _decide_exception(client, draft_id, 0, approver, decision="approve").status_code == 403
    restored = PlannerProposalStore(state_path=state_path)
    denials = [event for event in restored.list_audit_events() if event.outcome == "denied"]
    assert len(denials) == 1
    assert denials[0].actor == "generic"
    assert denials[0].metadata["required_level"] == "board"
    assert denials[0].metadata["reason"] == "insufficient_exception_tier_entitlement"
    stored = restored.list_exception_requests(draft_id)[0]
    assert stored.status is ExceptionStatus.PENDING
    assert stored.approval is None


@pytest.mark.parametrize("form_actor", ["forged-manager-id", None])
@pytest.mark.parametrize(
    ("route", "action"),
    [
        ("manager", "approve"),
        ("manager", "reject"),
        ("manager", "request_changes"),
        ("exception", "approve"),
        ("exception", "reject"),
    ],
)
def test_approval_actor_comes_from_token(
    monkeypatch, tmp_path: Path, route: str, action: str, form_actor: str | None
) -> None:
    _set_bootstrap_runtime_env(monkeypatch)
    # The seeded exception below routes to director (amount 6,000), so the
    # decision maker needs an explicit tier entitlement; this test is about
    # WHICH identity is recorded, not about tier authority.
    _set_tier_entitlements(monkeypatch, {"authenticated-approver": "director"})
    audit_path = tmp_path / "decision-audit.sqlite3"
    monkeypatch.setenv(audit.AUDIT_PATH_ENV_VAR, str(audit_path))
    state_path = tmp_path / "decision-state.sqlite3"
    store = PlannerProposalStore(state_path=state_path)
    client = TestClient(create_app(store))
    draft_id, _location = _create_portal_draft(client)
    creator = _bootstrap_auth_header(subject="traveler", permissions=(Permission.CREATE,))
    assert (
        client.post(
            f"/portal/review/{draft_id}/exceptions",
            headers=creator,
            data={
                "exception_type": "advance_booking",
                "amount": "6000",
                "justification": "Need to lock in the only compliant conference fare. " * 2,
                "supporting_doc": "docs/approval-workflow.md",
            },
            follow_redirects=False,
        ).status_code
        == 303
    )
    assert (
        client.post(
            f"/portal/review/{draft_id}/submit",
            headers=creator,
            follow_redirects=False,
        ).status_code
        == 200
    )
    review = store.lookup_manager_review_for_draft(draft_id)
    assert review is not None
    headers = _bootstrap_auth_header(
        subject="authenticated-approver",
        permissions=(Permission.VIEW, Permission.APPROVE),
    )
    for page in [f"/portal/manager/reviews/{review.review_id}", "/portal/admin"]:
        response = client.get(
            page,
            headers=_bootstrap_auth_header(
                subject="authenticated-approver",
                permissions=(Permission.VIEW, Permission.APPROVE, Permission.CONFIGURE),
            ),
        )
        assert response.status_code == 200
        assert 'name="actor_id"' not in response.text
        assert "Decisions are recorded under your authenticated identity." in response.text
    payload = {
        "action": action,
        "decision": action,
        "rationale": "Verified decision rationale.",
        "notes": "Verified decision notes.",
    }
    if form_actor is not None:
        payload["actor_id"] = form_actor
    url = (
        f"/portal/manager/reviews/{review.review_id}/decision"
        if route == "manager"
        else f"/portal/admin/exceptions/{draft_id}/0/decision"
    )
    assert (
        client.post(url, headers=headers, data=payload, follow_redirects=False).status_code == 303
    )
    reopened = PlannerProposalStore(state_path=state_path)
    expected_outcome = (
        action if route == "manager" else {"approve": "approved", "reject": "rejected"}[action]
    )
    event_type = AuditEventType.REVIEW if route == "manager" else AuditEventType.EXCEPTION
    events = [
        event
        for event in reopened.list_audit_events()
        if event.event_type == event_type and event.outcome == expected_outcome
    ]
    assert len(events) == 1
    assert events[0].actor == "authenticated-approver"
    if route == "manager":
        saved = reopened.lookup_manager_review(review.review_id)
        assert saved is not None
        assert saved.trip_plan.approval_history[-1].approver_id == "authenticated-approver"
        assert saved.history[-1].actor_id == "authenticated-approver"
        audit_store = audit.SQLiteAuditEventStore(audit_path)
        audit_store.initialize()
        try:
            rows = list(audit_store.query(event_type=audit.EVENT_PROPOSAL_STATUS_CHANGE))
        finally:
            audit_store.close()
        decision_events = [row for row in rows if row.target_id == review.review_id]
        assert len(decision_events) == 1
        assert decision_events[0].actor_subject == "authenticated-approver"
    else:
        saved_exception = reopened.list_exception_requests(draft_id)[0]
        assert saved_exception.status.value == expected_outcome
        if action == "approve":
            assert saved_exception.approval is not None
            assert saved_exception.approval.approver_id == "authenticated-approver"


def test_manager_review_routes_require_authorization(monkeypatch) -> None:
    _set_runtime_env(monkeypatch)
    store = PlannerProposalStore()
    client = TestClient(create_app(store))

    draft_id, _location = _create_portal_draft(client)
    client.post(
        f"/portal/review/{draft_id}/submit",
        headers=AUTH_HEADER,
        follow_redirects=True,
    )
    review = store.lookup_manager_review_for_draft(draft_id)
    assert review is not None

    missing_queue = client.get("/portal/manager/reviews")
    missing_detail = client.get(f"/portal/manager/reviews/{review.review_id}")
    missing_decision = client.post(
        f"/portal/manager/reviews/{review.review_id}/decision",
        data={
            "actor_id": "manager-17",
            "action": "approve",
            "rationale": "Looks good.",
        },
    )

    assert missing_queue.status_code == 401
    assert missing_detail.status_code == 401
    assert missing_decision.status_code == 401


def test_manager_review_decision_requires_approve_permission(monkeypatch) -> None:
    _set_bootstrap_runtime_env(monkeypatch)
    store = PlannerProposalStore()
    client = TestClient(create_app(store))

    draft_id, _location = _create_portal_draft(client)
    client.post(
        f"/portal/review/{draft_id}/submit",
        headers=_bootstrap_auth_header(
            subject="traveler",
            permissions=(Permission.CREATE,),
        ),
        follow_redirects=True,
    )
    review = store.lookup_manager_review_for_draft(draft_id)
    assert review is not None

    decision = client.post(
        f"/portal/manager/reviews/{review.review_id}/decision",
        headers=_bootstrap_auth_header(
            subject="viewer-only",
            permissions=(Permission.VIEW,),
        ),
        data={
            "actor_id": "manager-17",
            "action": "approve",
            "rationale": "Looks good.",
        },
    )

    assert decision.status_code == 403
    assert "does not grant 'approve'" in decision.json()["detail"]


def test_manager_review_detail_hides_decision_form_for_read_only_role(
    monkeypatch,
) -> None:
    _set_runtime_env(monkeypatch)
    store = PlannerProposalStore()
    client = TestClient(create_app(store))

    review = _seed_manager_review(store, status=http_service.ReviewStatus.PENDING_MANAGER_REVIEW)

    detail = client.get(
        f"/portal/manager/reviews/{review.review_id}?actor_role=traveler",
        headers=AUTH_HEADER,
    )

    assert detail.status_code == 200
    assert "Read-only role" in detail.text
    assert "Save manager decision" not in detail.text
    assert "Workflow event log" not in detail.text


def test_portal_admin_console_surfaces_permissions_runtime_and_audit_history(
    monkeypatch,
) -> None:
    _set_bootstrap_runtime_env(monkeypatch)
    store = PlannerProposalStore()
    client = TestClient(create_app(store))

    draft_id, _location = _create_portal_draft(client)
    client.post(
        f"/portal/review/{draft_id}/exceptions",
        headers=_bootstrap_auth_header(
            subject="exception-creator",
            permissions=(Permission.CREATE,),
        ),
        data={
            "exception_type": "advance_booking",
            "amount": "6000",
            "justification": ("Need to lock in the only compliant conference fare. " * 2),
            "supporting_doc": "docs/approval-workflow.md",
        },
        follow_redirects=False,
    )
    client.post(
        f"/portal/review/{draft_id}/submit",
        headers=_bootstrap_auth_header(
            subject="finance-admin",
            permissions=(Permission.VIEW, Permission.CREATE, Permission.CONFIGURE),
        ),
        follow_redirects=True,
    )
    review = store.lookup_manager_review_for_draft(draft_id)
    assert review is not None
    client.get(
        f"/portal/review/{draft_id}/artifacts/summary",
        headers=_bootstrap_auth_header(
            subject="finance-admin",
            permissions=(Permission.VIEW, Permission.CREATE, Permission.CONFIGURE),
        ),
    )

    console = client.get(
        "/portal/admin?actor_role=finance_admin",
        headers=_bootstrap_auth_header(
            subject="finance-admin",
            permissions=(Permission.VIEW, Permission.CONFIGURE),
        ),
    )

    assert console.status_code == 200
    assert "Portal admin console" in console.text
    assert "Role view simulation" in console.text
    assert "Authenticated token permissions" in console.text
    assert "finance_admin" in console.text
    assert "bootstrap-token" in console.text
    assert "advance_booking" in console.text
    assert "artifact_downloaded" in console.text


def test_portal_admin_console_requires_authenticated_admin_permission(
    monkeypatch,
) -> None:
    _set_bootstrap_runtime_env(monkeypatch)
    store = PlannerProposalStore()
    client = TestClient(create_app(store))

    forbidden = client.get(
        "/portal/admin?actor_role=finance_admin",
        headers=_bootstrap_auth_header(
            subject="viewer-only",
            permissions=(Permission.VIEW,),
        ),
    )

    assert forbidden.status_code == 403

    allowed = client.get(
        "/portal/admin?actor_role=traveler",
        headers=_bootstrap_auth_header(
            subject="configure-capable",
            permissions=(Permission.VIEW, Permission.CONFIGURE),
        ),
    )

    assert allowed.status_code == 200
    assert "traveler" in allowed.text


def test_manager_review_detail_uses_authenticated_permissions_for_actions(
    monkeypatch,
) -> None:
    _set_bootstrap_runtime_env(monkeypatch)
    store = PlannerProposalStore()
    client = TestClient(create_app(store))

    draft_id, _location = _create_portal_draft(client)
    client.post(
        f"/portal/review/{draft_id}/submit",
        headers=_bootstrap_auth_header(
            subject="traveler",
            permissions=(Permission.CREATE,),
        ),
        follow_redirects=True,
    )
    review = store.lookup_manager_review_for_draft(draft_id)
    assert review is not None

    detail = client.get(
        f"/portal/manager/reviews/{review.review_id}?actor_role=traveler",
        headers=_bootstrap_auth_header(
            subject="approver-8",
            permissions=(Permission.VIEW, Permission.APPROVE),
        ),
    )

    assert detail.status_code == 200
    assert "Save manager decision" in detail.text


def test_manager_review_detail_shows_debug_event_log_for_configure_permission(
    monkeypatch,
) -> None:
    _set_bootstrap_runtime_env(monkeypatch)
    store = PlannerProposalStore()
    client = TestClient(create_app(store))

    review = _seed_manager_review(store, status=http_service.ReviewStatus.PENDING_MANAGER_REVIEW)

    detail = client.get(
        f"/portal/manager/reviews/{review.review_id}",
        headers=_bootstrap_auth_header(
            subject="admin-debugger",
            permissions=(Permission.VIEW, Permission.CONFIGURE),
        ),
    )

    assert detail.status_code == 200
    assert "Workflow event log" in detail.text


@pytest.mark.parametrize(
    ("credential", "expected_status"),
    [
        ("anonymous", 401),
        ("viewer", 403),
        ("handoff", 401),
        ("expired", 403),
        ("creator", 303),
    ],
)
def test_exception_creation_requires_create_permission(
    monkeypatch, tmp_path: Path, credential: str, expected_status: int
) -> None:
    _set_bootstrap_runtime_env(monkeypatch)
    monkeypatch.setenv("TPP_HANDOFF_SIGNING_SECRET", "test-handoff-signing-secret")
    state_path = tmp_path / "portal-state.sqlite3"
    store = PlannerProposalStore(state_path=state_path)
    client = TestClient(create_app(store))
    draft_id, _location = _create_portal_draft(client)
    headers: dict[str, str] = {}
    if credential in {"viewer", "creator"}:
        headers = _bootstrap_auth_header(
            subject="authenticated-creator",
            permissions=((Permission.VIEW,) if credential == "viewer" else (Permission.CREATE,)),
        )
    elif credential == "expired":
        token = mint_bootstrap_token(
            subject="expired-creator",
            permissions=(Permission.CREATE,),
            provider="google",
            secret="bootstrap-secret-123",
            expires_in_seconds=600,
            now=datetime.now(UTC) - timedelta(hours=1),
        )
        headers = {"Authorization": f"Bearer {token}"}
    elif credential == "handoff":
        client.cookies.set(
            "tpp_portal_handoff",
            http_service.issue_handoff_token(draft_id, secret="test-handoff-signing-secret"),
        )
        assert client.get(f"/portal/review/{draft_id}").status_code == 200

    before = state_path.read_bytes()
    response = client.post(
        f"/portal/review/{draft_id}/exceptions",
        headers=headers,
        data={
            "exception_type": "advance_booking",
            "amount": "6000",
            "justification": "Need to lock in the only compliant conference fare. " * 2,
            "supporting_doc": "docs/approval-workflow.md",
            "requestor": "forged-requestor",
            "actor_id": "forged-actor",
        },
        follow_redirects=False,
    )
    assert response.status_code == expected_status
    reopened = PlannerProposalStore(state_path=state_path)
    if credential != "creator":
        assert store.list_exception_requests(draft_id) == []
        assert reopened.list_exception_requests(draft_id) == []
        assert state_path.read_bytes() == before
        assert not any(event.outcome == "requested" for event in store.list_audit_events())
        # Authorization must also precede draft lookup and malformed request parsing.
        assert (
            client.post(
                "/portal/review/missing-draft/exceptions",
                headers=headers,
                content=b"invalid",
            ).status_code
            == expected_status
        )
        return

    requests = reopened.list_exception_requests(draft_id)
    assert len(requests) == 1
    assert requests[0].requestor == "authenticated-creator"
    events = [event for event in reopened.list_audit_events() if event.outcome == "requested"]
    assert len(events) == 1
    assert events[0].actor == "authenticated-creator"
    assert events[0].subject == draft_id
    draft = reopened.lookup_portal_draft(draft_id)
    assert draft is not None
    assert draft.answers["traveler_name"] == _portal_form_payload()["traveler_name"]


def test_exception_decision_updates_review_detail_and_audit_log(monkeypatch) -> None:
    _set_bootstrap_runtime_env(monkeypatch)
    # Amount 6,000 routes to director; entitle the decision maker explicitly.
    _set_tier_entitlements(monkeypatch, {"approver-7": "director"})
    store = PlannerProposalStore()
    client = TestClient(create_app(store))

    draft_id, _location = _create_portal_draft(client)
    client.post(
        f"/portal/review/{draft_id}/exceptions",
        headers=_bootstrap_auth_header(
            subject="exception-creator",
            permissions=(Permission.CREATE,),
        ),
        data={
            "exception_type": "advance_booking",
            "amount": "6000",
            "justification": ("Need to lock in the only compliant conference fare. " * 2),
            "supporting_doc": "docs/approval-workflow.md",
        },
        follow_redirects=False,
    )
    client.post(
        f"/portal/review/{draft_id}/submit",
        headers=_bootstrap_auth_header(
            subject="traveler",
            permissions=(Permission.CREATE,),
        ),
        follow_redirects=True,
    )
    review = store.lookup_manager_review_for_draft(draft_id)
    assert review is not None

    decision = client.post(
        f"/portal/admin/exceptions/{draft_id}/0/decision?actor_role=approver",
        headers=_bootstrap_auth_header(
            subject="approver-7",
            permissions=(Permission.VIEW, Permission.APPROVE),
        ),
        data={
            "actor_id": "approver-7",
            "decision": "approve",
            "notes": "Conference booking window requires the exception.",
        },
        follow_redirects=True,
    )

    assert decision.status_code == 200
    assert "approved by approver-7" in decision.text
    assert "exception · approved by approver-7" in decision.text


_INVALID_PORTAL_EXCEPTION_DECISION_CASES = [
    pytest.param("missing", {"omit_decision": True}, id="missing"),
    pytest.param("blank", {"decision": ""}, id="blank"),
    pytest.param("whitespace", {"decision": " "}, id="whitespace"),
    pytest.param("typo", {"decision": "aprove"}, id="typo"),
    pytest.param(
        "conflicting",
        {
            "form_body": "decision=approve&decision=reject&notes=Tier+authority+check.",
        },
        id="conflicting",
    ),
]


def _assert_exception_pending_after_invalid_decision(
    store: PlannerProposalStore,
    state_path: Path,
    draft_id: str,
    audit_baseline: list,
) -> None:
    def _exception_audit_events(events):
        return [event for event in events if event.event_type is AuditEventType.EXCEPTION]

    def _exception_outcome_events(events):
        return [
            event
            for event in events
            if event.event_type is AuditEventType.EXCEPTION
            and event.outcome in {"approved", "rejected"}
        ]

    stored = store.lookup_exception_request(draft_id, exception_index=0)
    assert stored is not None
    assert stored.status is ExceptionStatus.PENDING
    assert store.list_audit_events() == audit_baseline
    assert _exception_audit_events(store.list_audit_events()) == _exception_audit_events(
        audit_baseline
    )
    assert _exception_outcome_events(store.list_audit_events()) == _exception_outcome_events(
        audit_baseline
    )
    reopened = PlannerProposalStore(state_path=state_path)
    try:
        persisted = reopened.lookup_exception_request(draft_id, exception_index=0)
        assert persisted is not None
        assert persisted.status is ExceptionStatus.PENDING
        assert reopened.list_audit_events() == audit_baseline
        assert _exception_audit_events(reopened.list_audit_events()) == _exception_audit_events(
            audit_baseline
        )
        assert _exception_outcome_events(reopened.list_audit_events()) == _exception_outcome_events(
            audit_baseline
        )
    finally:
        reopened.close()


def _seed_invalid_exception_decision_fixture(
    monkeypatch, tmp_path: Path
) -> tuple[PlannerProposalStore, TestClient, str, dict[str, str], list]:
    _set_bootstrap_runtime_env(monkeypatch)
    state_path = tmp_path / "invalid-decision.sqlite3"
    store = PlannerProposalStore(state_path=state_path)
    client = TestClient(create_app(store), raise_server_exceptions=False)
    draft_id, _location = _create_portal_draft(client)
    creator = _bootstrap_auth_header(subject="traveler", permissions=(Permission.CREATE,))
    _seed_tiered_exception(
        client, draft_id, creator, exception_type="advance_booking", amount="250"
    )
    approver = _bootstrap_auth_header(
        subject="entitled-approver", permissions=(Permission.APPROVE,)
    )
    return store, client, draft_id, approver, store.list_audit_events()


@pytest.mark.parametrize("case_id,kwargs", _INVALID_PORTAL_EXCEPTION_DECISION_CASES)
def test_exception_decision_rejects_invalid_input(
    monkeypatch, tmp_path: Path, case_id: str, kwargs: dict[str, object]
) -> None:
    store, client, draft_id, approver, audit_baseline = _seed_invalid_exception_decision_fixture(
        monkeypatch, tmp_path
    )
    response = _decide_exception(client, draft_id, 0, approver, **kwargs)
    assert response.status_code == 422, f"{case_id}: {response.text}"
    _assert_exception_pending_after_invalid_decision(
        store, tmp_path / "invalid-decision.sqlite3", draft_id, audit_baseline
    )


def test_exception_decision_explicit_approve_after_invalid_inputs(
    monkeypatch, tmp_path: Path
) -> None:
    store, client, draft_id, approver, audit_baseline = _seed_invalid_exception_decision_fixture(
        monkeypatch, tmp_path
    )
    state_path = tmp_path / "invalid-decision.sqlite3"
    for case in _INVALID_PORTAL_EXCEPTION_DECISION_CASES:
        case_id, kwargs = case.values
        response = _decide_exception(client, draft_id, 0, approver, **kwargs)
        assert response.status_code == 422, f"{case_id}: {response.text}"
        _assert_exception_pending_after_invalid_decision(
            store, state_path, draft_id, audit_baseline
        )

    approved = _decide_exception(client, draft_id, 0, approver, decision="approve")
    assert approved.status_code == 303
    final = store.lookup_exception_request(draft_id, exception_index=0)
    assert final is not None
    assert final.status is ExceptionStatus.APPROVED
    assert final.approval is not None
    assert final.approval.approver_id == "entitled-approver"


@pytest.mark.parametrize("first_decision", ["approve", "reject"])
@pytest.mark.parametrize("second_decision", ["approve", "reject"])
def test_exception_decision_is_terminal(
    monkeypatch, tmp_path: Path, first_decision: str, second_decision: str
) -> None:
    _set_bootstrap_runtime_env(monkeypatch)
    state_path = tmp_path / "terminal-exception.sqlite3"
    store = PlannerProposalStore(state_path=state_path)
    client = TestClient(create_app(store), raise_server_exceptions=False)
    draft_id, _location = _create_portal_draft(client)
    creator = _bootstrap_auth_header(subject="traveler", permissions=(Permission.CREATE,))
    _seed_tiered_exception(
        client, draft_id, creator, exception_type="advance_booking", amount="250"
    )
    first_approver = _bootstrap_auth_header(
        subject="first-approver", permissions=(Permission.APPROVE,)
    )
    assert (
        _decide_exception(client, draft_id, 0, first_approver, decision=first_decision).status_code
        == 303
    )
    before = store.lookup_exception_request(draft_id, exception_index=0).model_dump(mode="json")
    assert before["status"] == ("approved" if first_decision == "approve" else "rejected")
    if first_decision == "approve":
        assert before["approval"]["approver_id"] == "first-approver"
    else:
        assert before["approval"] is None
    audit_before = store.list_audit_events()
    reopened = PlannerProposalStore(state_path=state_path)
    assert (
        reopened.lookup_exception_request(draft_id, exception_index=0).model_dump(mode="json")
        == before
    )
    persisted_audit_before = reopened.list_audit_events()

    def forbidden_model_decision(*_args, **_kwargs):
        raise AssertionError("Store must reject finalized requests before calling approve/reject")

    monkeypatch.setattr(http_service.ExceptionRequest, "approve", forbidden_model_decision)
    monkeypatch.setattr(http_service.ExceptionRequest, "reject", forbidden_model_decision)
    second_approver = _bootstrap_auth_header(
        subject="second-approver", permissions=(Permission.APPROVE,)
    )
    response = _decide_exception(client, draft_id, 0, second_approver, decision=second_decision)
    assert response.status_code == 409
    assert "finalized exceptions cannot be changed" in response.json()["detail"]
    assert (
        store.lookup_exception_request(draft_id, exception_index=0).model_dump(mode="json")
        == before
    )
    assert store.list_audit_events() == audit_before
    reopened = PlannerProposalStore(state_path=state_path)
    assert (
        reopened.lookup_exception_request(draft_id, exception_index=0).model_dump(mode="json")
        == before
    )
    assert reopened.list_audit_events() == persisted_audit_before


def test_exception_rejection_keeps_notes_in_audit_log(monkeypatch) -> None:
    _set_bootstrap_runtime_env(monkeypatch)
    # Amount 6,000 routes to director; entitle the decision maker explicitly.
    _set_tier_entitlements(monkeypatch, {"approver-9": "director"})
    store = PlannerProposalStore()
    client = TestClient(create_app(store))

    draft_id, _location = _create_portal_draft(client)
    client.post(
        f"/portal/review/{draft_id}/exceptions",
        headers=_bootstrap_auth_header(
            subject="exception-creator",
            permissions=(Permission.CREATE,),
        ),
        data={
            "exception_type": "advance_booking",
            "amount": "6000",
            "justification": ("Need to lock in the only compliant conference fare. " * 2),
            "supporting_doc": "docs/approval-workflow.md",
        },
        follow_redirects=False,
    )

    decision = client.post(
        f"/portal/admin/exceptions/{draft_id}/0/decision?actor_role=approver",
        headers=_bootstrap_auth_header(
            subject="approver-9",
            permissions=(Permission.VIEW, Permission.APPROVE),
        ),
        data={
            "actor_id": "approver-9",
            "decision": "reject",
            "notes": "Missing conference justification and fare documentation.",
        },
        follow_redirects=False,
    )

    assert decision.status_code == 303
    assert any(
        event.outcome == "rejected"
        and event.metadata
        and event.metadata.get("notes")
        == "Missing conference justification and fare documentation."
        for event in store.list_audit_events()
    )


def test_portal_submit_exception_request_returns_400_for_invalid_payload(
    monkeypatch,
) -> None:
    _set_bootstrap_runtime_env(monkeypatch)
    client = TestClient(create_app(PlannerProposalStore()), raise_server_exceptions=False)

    draft_id, _location = _create_portal_draft(client)

    response = client.post(
        f"/portal/review/{draft_id}/exceptions",
        headers=_bootstrap_auth_header(
            subject="exception-creator",
            permissions=(Permission.CREATE,),
        ),
        data={
            "exception_type": "advance_booking",
            "amount": "-5",
            "justification": "too short",
        },
        follow_redirects=True,
    )

    assert response.status_code == 400
    assert "Exception request error" in response.text
    assert "greater than or equal to 0" in response.text


def test_portal_exception_decision_returns_404_for_missing_request(monkeypatch) -> None:
    _set_bootstrap_runtime_env(monkeypatch)
    client = TestClient(create_app(PlannerProposalStore()))

    response = client.post(
        "/portal/admin/exceptions/missing-draft/0/decision?actor_role=approver",
        headers={
            "Authorization": "Bearer "
            + mint_bootstrap_token(
                subject="approver-7",
                permissions=(Permission.VIEW, Permission.APPROVE),
                provider="google",
                secret="bootstrap-secret-123",
                expires_in_seconds=600,
            )
        },
        data={
            "actor_id": "approver-7",
            "decision": "approve",
            "notes": "No matching request.",
        },
        follow_redirects=False,
    )

    assert response.status_code == 404
    assert response.json()["detail"] == "Exception request not found."


def test_save_portal_draft_evicts_exception_state_with_oldest_draft(tmp_path) -> None:
    state_path = tmp_path / "portal-runtime-state.sqlite3"
    store = PlannerProposalStore(state_path=state_path)
    old_draft = store.save_portal_draft({"traveler_name": "First"})
    store.create_exception_request(
        old_draft.draft_id,
        http_service.ExceptionRequest(
            type=http_service.ExceptionType.ADVANCE_BOOKING,
            justification="Need to keep the first bounded exception state attached. " * 2,
            requestor="traveler-1",
            amount="100",
        ),
    )

    for index in range(1, http_service._PORTAL_MAX_DRAFTS + 1):
        store.save_portal_draft({"traveler_name": f"Traveler {index}"})

    assert old_draft.draft_id not in store.portal_drafts_by_id
    assert old_draft.draft_id not in store.exception_requests_by_draft_id

    reopened = PlannerProposalStore(state_path=state_path)
    assert old_draft.draft_id not in reopened.portal_drafts_by_id
    assert old_draft.draft_id not in reopened.exception_requests_by_draft_id


def test_manager_review_store_returns_copies() -> None:
    store = PlannerProposalStore()
    fixture = _load_fixture("proposal_submission.json")
    trip_plan = http_service.TripPlan.model_validate(fixture)
    snapshot = http_service.get_policy_snapshot(trip_plan)
    result = http_service.check_trip_plan(trip_plan)

    created = store.manager_reviews.create_or_get(
        draft_id="draft-123",
        trip_plan=trip_plan,
        policy_snapshot=snapshot,
        policy_result=result,
    )
    created.trip_plan.traveler_name = "Mutated"

    listed = store.manager_reviews.list_reviews()
    listed[0].trip_plan.traveler_name = "Mutated Again"

    lookup = store.lookup_manager_review(created.review_id)
    assert lookup is not None
    assert lookup.trip_plan.traveler_name == fixture["traveler_name"]


def test_portal_artifact_downloads_use_cached_review_artifacts(monkeypatch) -> None:
    _set_runtime_env(monkeypatch)
    client = TestClient(create_app(PlannerProposalStore()))

    draft_id, _location = _create_portal_draft(client)
    response = _get_portal_review(client, draft_id)
    assert response.status_code == 200

    def fail_render(*_args, **_kwargs):
        raise AssertionError("artifact download should use cached payloads")

    monkeypatch.setattr(portal_review, "render_travel_spreadsheet_bytes", fail_render)
    monkeypatch.setattr(portal_review, "build_output_bundle", fail_render)

    itinerary = client.get(
        f"/portal/review/{draft_id}/artifacts/itinerary",
        headers=AUTH_HEADER,
    )
    summary = client.get(
        f"/portal/review/{draft_id}/artifacts/summary",
        headers=AUTH_HEADER,
    )

    assert itinerary.status_code == 200
    assert itinerary.content.startswith(b"PK")
    assert summary.status_code == 200
    assert summary.content


def test_portal_submit_requires_bearer_token(monkeypatch) -> None:
    _set_runtime_env(monkeypatch)
    client = TestClient(create_app(PlannerProposalStore()))

    draft_id, _location = _create_portal_draft(client)

    submit = client.post(
        f"/portal/review/{draft_id}/submit",
        follow_redirects=True,
    )

    assert submit.status_code == 401
    assert submit.json()["detail"] == "Missing bearer token."


def test_portal_review_surface_requires_bearer_or_scoped_session(monkeypatch) -> None:
    _set_bootstrap_runtime_env(monkeypatch)
    client = TestClient(create_app(PlannerProposalStore()))

    draft_id, _location = _create_portal_draft(client)
    # Model an unrelated browser without the creator's scoped view session.
    client.cookies.clear()
    review = client.get(f"/portal/review/{draft_id}")

    assert review.status_code == 401
    assert review.json()["detail"] == "Missing bearer token."


def test_portal_review_state_survives_restart(monkeypatch, tmp_path) -> None:
    _set_runtime_env(monkeypatch)
    state_path = tmp_path / "portal-runtime-state.sqlite3"

    first_client = TestClient(create_app(PlannerProposalStore(state_path=state_path)))
    draft_id, _location = _create_portal_draft(first_client)
    response = _get_portal_review(first_client, draft_id)

    assert response.status_code == 200
    assert state_path.exists()

    second_client = TestClient(create_app(PlannerProposalStore(state_path=state_path)))
    restored = second_client.get(f"/portal/review/{draft_id}", headers=AUTH_HEADER)

    assert restored.status_code == 200
    assert 'data-template="review-summary"' in restored.text
    assert f"Draft {draft_id}" in restored.text
    assert "Generated artifacts" in restored.text


def test_expense_review_state_survives_restart(expense_auth_header, tmp_path) -> None:
    state_path = tmp_path / "portal-runtime-state.sqlite3"
    store = PlannerProposalStore(state_path=state_path)
    _seed_manager_review(store)

    first_client = TestClient(create_app(store), headers=expense_auth_header)
    review = first_client.post(
        "/portal/expenses/review",
        data=_expense_form_payload(),
        follow_redirects=True,
    )

    assert review.status_code == 200
    match = re.search(r"/portal/expenses/([^/]+)/artifacts/expense-csv", review.text)
    assert match is not None
    draft_id = match.group(1)

    second_client = TestClient(
        create_app(PlannerProposalStore(state_path=state_path)),
        headers=expense_auth_header,
    )
    restored = second_client.get(f"/portal/expenses/{draft_id}")
    csv_export = second_client.get(f"/portal/expenses/{draft_id}/artifacts/expense-csv")
    excel_export = second_client.get(f"/portal/expenses/{draft_id}/artifacts/expense-xlsx")

    assert restored.status_code == 200
    assert f"Expense draft {draft_id}" in restored.text
    assert "Download CSV" in restored.text
    assert csv_export.status_code == 200
    assert f"{draft_id}.csv" in csv_export.headers["content-disposition"]
    assert b"date,vendor,amount,category,cost_center,receipt_link" in csv_export.content
    assert excel_export.status_code == 200
    assert f"{draft_id}.xlsx" in excel_export.headers["content-disposition"]
    assert excel_export.content.startswith(b"PK")


def test_expense_drafts_round_trip_serialize_and_load(tmp_path) -> None:
    state_path = tmp_path / "portal-runtime-state.sqlite3"
    first_store = PlannerProposalStore(state_path=state_path)
    verified_owner = http_service.PortalDraftOwner(
        owner_mode="bootstrap-token",
        owner_provider="google",
        owner_subject="traveler-a",
        owner_namespace="google",
    )
    draft = first_store.save_expense_draft(_expense_form_payload(), owner=verified_owner)
    first_store.cache_expense_artifacts(
        draft.draft_id,
        {
            "expense-csv": PortalArtifact(
                filename=f"{draft.draft_id}.csv",
                content=b"date,vendor,amount\n2026-01-15,Riverfront Hotel,249.00\n",
                media_type="text/csv",
            )
        },
    )

    restored_store = PlannerProposalStore(state_path=state_path)
    assert (
        restored_store._serialize_state()["expense_drafts_by_id"]
        == first_store._serialize_state()["expense_drafts_by_id"]
    )
    reloaded = restored_store.lookup_expense_draft(draft.draft_id)
    assert reloaded is not None
    assert reloaded.owner == verified_owner


@pytest.fixture(
    params=[
        ("travel", "itinerary"),
        ("travel", "summary"),
        ("expense", "expense-csv"),
        ("expense", "expense-xlsx"),
    ]
)
def artifact_audit_download(request, tmp_path):
    request.getfixturevalue("expense_auth_header")
    kind, artifact_name = request.param
    state_path = tmp_path / "download-state.sqlite3"
    store = PlannerProposalStore(state_path=state_path)
    headers = _bootstrap_auth_header(subject="artifact-downloader", permissions=tuple(Permission))
    client = TestClient(create_app(store), headers=headers)
    if kind == "travel":
        draft_id, _ = _create_portal_draft(client)
        assert client.get(f"/portal/review/{draft_id}").status_code == 200
        draft = store.lookup_portal_draft(draft_id)
        path = f"/portal/review/{draft_id}/artifacts/{artifact_name}"
    else:
        _seed_manager_review(store)
        response = client.post("/portal/expenses/review", data=_expense_form_payload())
        assert response.status_code == 200
        match = re.search(r"/portal/expenses/([^/]+)/artifacts/expense-csv", response.text)
        assert match is not None
        draft_id = match.group(1)
        draft = store.lookup_expense_draft(draft_id)
        path = f"/portal/expenses/{draft_id}/artifacts/{artifact_name}"
    assert draft is not None
    assert artifact_name in draft.cached_artifacts
    yield client, store, path, state_path, draft, artifact_name
    store.close()


def test_artifact_download_audit_survives_immediate_restart(artifact_audit_download, monkeypatch):
    client, store, path, state_path, draft, artifact_name = artifact_audit_download
    generated = {}
    real_export = http_service._expense_export_artifacts

    def capture_current_artifacts(*args, **kwargs):
        artifacts = real_export(*args, **kwargs)
        generated.update(artifacts)
        return artifacts

    # Expense downloads already regenerate exports; ZIP timestamps may differ
    # from the earlier review cache. Compare the real output for this request.
    monkeypatch.setattr(http_service, "_expense_export_artifacts", capture_current_artifacts)
    response = client.get(path)
    expected = generated.get(artifact_name, draft.cached_artifacts[artifact_name])
    assert response.status_code == 200
    assert response.content == expected.content
    assert response.headers["content-disposition"] == f'attachment; filename="{expected.filename}"'
    store.close()
    restored = PlannerProposalStore(state_path=state_path)
    try:
        events = [
            event
            for event in restored.list_audit_events()
            if event.outcome == "artifact_downloaded"
        ]
        assert len(events) == 1
        event = events[0]
        assert event.event_type == AuditEventType.EXPORT
        assert event.actor == "artifact-downloader"
        assert event.subject == draft.draft_id
        assert event.metadata == {
            "artifact": artifact_name,
            "provider": "google",
            "permissions": sorted(permission.value for permission in Permission),
        }
        console = TestClient(create_app(restored)).get(
            "/portal/admin",
            headers=_bootstrap_auth_header(
                subject="audit-admin",
                permissions=(Permission.CONFIGURE, Permission.VIEW),
            ),
        )
        assert console.status_code == 200
        assert "artifact_downloaded" in console.text
        assert "artifact-downloader" in console.text
        assert draft.draft_id in console.text
    finally:
        restored.close()


def test_cached_artifact_downloads_each_commit_audit_event(artifact_audit_download):
    client, store, path, state_path, draft, _ = artifact_audit_download
    cached = dict(draft.cached_artifacts)
    for expected_count in (1, 2):
        assert client.get(path).status_code == 200
        restored = PlannerProposalStore(state_path=state_path)
        try:
            events = [
                event
                for event in restored.list_audit_events()
                if event.outcome == "artifact_downloaded"
            ]
            assert len(events) == expected_count
        finally:
            restored.close()
    assert draft.cached_artifacts == cached


def test_artifact_download_audit_failure_rolls_back_and_returns_503(
    artifact_audit_download, monkeypatch
):
    client, store, path, state_path, _, _ = artifact_audit_download
    before = list(store.security.audit_log.events)
    persisted_before = store.store.load_snapshot()
    attempted = []

    def fail_save(snapshot, **_kwargs):
        attempted.append(snapshot)
        raise OSError("synthetic snapshot write failure")

    with monkeypatch.context() as failure:
        failure.setattr(store.store, "save_snapshot", fail_save)
        response = client.get(path)
    assert response.status_code == 503
    assert (
        response.json()["detail"]
        == "Artifact download audit could not be persisted. Retry the download."
    )
    assert len(attempted) == 1
    assert store.security.audit_log.events == before
    assert store.store.load_snapshot() == persisted_before
    restored = PlannerProposalStore(state_path=state_path)
    try:
        assert not any(
            event.outcome == "artifact_downloaded" for event in restored.list_audit_events()
        )
    finally:
        restored.close()
    assert client.get(path).status_code == 200


def test_artifact_download_keeps_committed_event_when_refresh_would_fail(
    artifact_audit_download, monkeypatch
):
    client, store, path, state_path, _, _ = artifact_audit_download
    original_save = store.store.save_snapshot
    original_load = store.store.load_snapshot
    committed = False

    def save_then_lose_read_access(*args, **kwargs):
        nonlocal committed
        original_save(*args, **kwargs)
        committed = True

    def fail_post_commit_load():
        if committed:
            raise OSError("synthetic post-commit read failure")
        return original_load()

    with monkeypatch.context() as failure:
        failure.setattr(store.store, "save_snapshot", save_then_lose_read_access)
        failure.setattr(store.store, "load_snapshot", fail_post_commit_load)
        response = client.get(path)
    assert committed
    assert response.status_code == 200
    assert (
        len(
            [
                event
                for event in store.security.audit_log.events
                if event.outcome == "artifact_downloaded"
            ]
        )
        == 1
    )
    restored = PlannerProposalStore(state_path=state_path)
    try:
        assert (
            len(
                [
                    event
                    for event in restored.list_audit_events()
                    if event.outcome == "artifact_downloaded"
                ]
            )
            == 1
        )
    finally:
        restored.close()


def test_in_process_audit_log_survives_restart(tmp_path) -> None:
    state_path = tmp_path / "portal-runtime-state.sqlite3"
    first_store = PlannerProposalStore(state_path=state_path)
    first_store.security.audit_log.record(
        event_type=AuditEventType.AUTHENTICATION,
        actor="static-token",
        subject="planner-admin",
        outcome="success",
        metadata={"provider": "static-token"},
    )
    first_store.security.audit_log.record(
        event_type=AuditEventType.REVIEW,
        actor="workflow-portal",
        subject="review-123",
        outcome="proposal_status_change",
        metadata={
            "proposal_id": "prop-123",
            "from_status": "submitted",
            "to_status": "approved",
        },
    )
    first_store.save_expense_draft(_expense_form_payload())

    restored_store = PlannerProposalStore(state_path=state_path)
    restored_events = restored_store.list_audit_events()
    assert len(restored_events) >= 2
    assert {(event.event_type, event.outcome) for event in restored_events}.issuperset(
        {
            (AuditEventType.AUTHENTICATION, "success"),
            (AuditEventType.REVIEW, "proposal_status_change"),
        }
    )

    assert any(
        event.event_type == AuditEventType.AUTHENTICATION
        and event.actor == "static-token"
        and event.subject == "planner-admin"
        and event.outcome == "success"
        and event.metadata == {"provider": "static-token"}
        for event in restored_events
    )
    assert any(
        event.event_type == AuditEventType.REVIEW
        and event.actor == "workflow-portal"
        and event.subject == "review-123"
        and event.outcome == "proposal_status_change"
        and event.metadata
        == {
            "proposal_id": "prop-123",
            "from_status": "submitted",
            "to_status": "approved",
        }
        for event in restored_events
    )


def test_audit_events_queryable_after_restart_for_auth_and_status_change(
    tmp_path,
) -> None:
    state_path = tmp_path / "portal-runtime-state.sqlite3"

    first_store = PlannerProposalStore(state_path=state_path)
    first_store.security.audit_log.record(
        event_type=AuditEventType.AUTHENTICATION,
        actor="static-token",
        subject="planner-admin",
        outcome="success",
        metadata={"provider": "static-token"},
    )
    first_store.security.audit_log.record(
        event_type=AuditEventType.REVIEW,
        actor="workflow-portal",
        subject="review-123",
        outcome="proposal_status_change",
        metadata={
            "proposal_id": "prop-123",
            "from_status": "submitted",
            "to_status": "approved",
        },
    )
    first_store.store.save_snapshot(first_store._serialize_state())

    second_store = PlannerProposalStore(state_path=state_path)
    restored = second_store.list_audit_events()
    assert any(
        event.event_type == AuditEventType.AUTHENTICATION
        and event.outcome == "success"
        and event.actor == "static-token"
        and event.subject == "planner-admin"
        and event.metadata == {"provider": "static-token"}
        for event in restored
    )
    assert any(
        event.event_type == AuditEventType.REVIEW
        and event.outcome == "proposal_status_change"
        and event.actor == "workflow-portal"
        and event.subject == "review-123"
        and event.metadata
        == {
            "proposal_id": "prop-123",
            "from_status": "submitted",
            "to_status": "approved",
        }
        for event in restored
    )


def test_audit_events_queryable_from_admin_after_restart(monkeypatch, tmp_path) -> None:
    _set_bootstrap_runtime_env(monkeypatch)
    state_path = tmp_path / "portal-runtime-state.sqlite3"

    first_store = PlannerProposalStore(state_path=state_path)
    first_store.security.audit_log.record(
        event_type=AuditEventType.AUTHENTICATION,
        actor="static-token",
        subject="planner-admin",
        outcome="success",
        metadata={"provider": "static-token"},
    )
    first_store.security.audit_log.record(
        event_type=AuditEventType.REVIEW,
        actor="workflow-portal",
        subject="review-123",
        outcome="proposal_status_change",
        metadata={
            "proposal_id": "prop-123",
            "from_status": "submitted",
            "to_status": "approved",
        },
    )
    first_store.store.save_snapshot(first_store._serialize_state())

    restarted = PlannerProposalStore(state_path=state_path)
    client = TestClient(create_app(restarted))
    response = client.get(
        "/portal/admin",
        headers=_bootstrap_auth_header(
            subject="planner-admin",
            permissions=(Permission.VIEW, Permission.CONFIGURE),
        ),
    )

    assert response.status_code == 200
    assert "static-token" in response.text
    assert "planner-admin" in response.text
    assert "workflow-portal" in response.text
    assert "review-123" in response.text
    assert "proposal_status_change" in response.text
    assert "prop-123" in response.text


def test_audit_events_round_trip_serialize_and_load(tmp_path) -> None:
    state_path = tmp_path / "portal-runtime-state.sqlite3"
    first_store = PlannerProposalStore(state_path=state_path)
    first_store.security.audit_log.record(
        event_type=AuditEventType.AUTHENTICATION,
        actor="static-token",
        subject="planner-admin",
        outcome="success",
        metadata={"provider": "static-token"},
    )
    first_store.security.audit_log.record(
        event_type=AuditEventType.REVIEW,
        actor="workflow-portal",
        subject="review-123",
        outcome="proposal_status_change",
        metadata={
            "proposal_id": "prop-123",
            "from_status": "submitted",
            "to_status": "approved",
        },
    )
    first_store.store.save_snapshot(first_store._serialize_state())

    restored_store = PlannerProposalStore(state_path=state_path)
    assert (
        restored_store._serialize_state()["audit_events"]
        == first_store._serialize_state()["audit_events"]
    )


def test_serialize_state_uses_security_audit_log_events(tmp_path) -> None:
    state_path = tmp_path / "portal-runtime-state.sqlite3"
    store = PlannerProposalStore(state_path=state_path)
    store.security.audit_log.record(
        event_type=AuditEventType.AUTHENTICATION,
        actor="static-token",
        subject="planner-admin",
        outcome="success",
        metadata={"provider": "static-token"},
    )
    store.security.audit_log.record(
        event_type=AuditEventType.REVIEW,
        actor="workflow-portal",
        subject="review-123",
        outcome="proposal_status_change",
        metadata={"proposal_id": "prop-123"},
    )

    serialized = store._serialize_state()
    serialized_events = serialized["audit_events"]

    assert hasattr(store, "security")
    assert hasattr(store.security, "audit_log")
    assert len(serialized_events) == len(store.security.audit_log.events)
    assert [(event["event_type"], event["outcome"]) for event in serialized_events] == [
        ("authentication", "success"),
        ("review", "proposal_status_change"),
    ]
    assert serialized_events[0]["metadata"] == {"provider": "static-token"}
    assert serialized_events[1]["metadata"] == {"proposal_id": "prop-123"}


def test_portal_submission_result_survives_restart(monkeypatch, tmp_path) -> None:
    _set_runtime_env(monkeypatch)
    state_path = tmp_path / "portal-runtime-state.sqlite3"

    first_client = TestClient(create_app(PlannerProposalStore(state_path=state_path)))
    draft_id, _location = _create_portal_draft(first_client)
    submit = first_client.post(
        f"/portal/review/{draft_id}/submit",
        headers=AUTH_HEADER,
        follow_redirects=True,
    )

    assert submit.status_code == 200
    assert "Submission result" in submit.text
    assert "Your travel request was submitted successfully." in submit.text
    for jargon in _REVIEW_SUMMARY_INTERNAL_JARGON:
        assert jargon not in submit.text

    second_client = TestClient(create_app(PlannerProposalStore(state_path=state_path)))
    restored = second_client.get(f"/portal/review/{draft_id}", headers=AUTH_HEADER)

    assert restored.status_code == 200
    assert "Submission result" in restored.text
    assert "Open manager review" in restored.text


def test_submission_status_lookup_survives_restart(monkeypatch, tmp_path) -> None:
    _set_runtime_env(monkeypatch, provider="okta")
    state_path = tmp_path / "portal-runtime-state.sqlite3"
    first_client = TestClient(create_app(PlannerProposalStore(state_path=state_path)))
    trip_plan = _load_fixture("proposal_submission.json")
    trip_plan["status"] = "approved"
    trip_plan["approval_history"] = [
        {
            "approver_id": "manager-001",
            "level": "manager",
            "outcome": "approved",
            "timestamp": "2026-04-11T06:10:00Z",
            "justification": None,
            "previous_status": "submitted",
            "new_status": "approved",
        }
    ]
    request_payload = {
        "trip_id": trip_plan["trip_id"],
        "proposal_id": "proposal-123",
        "proposal_version": "proposal-v1",
        "payload": {"selected_options": ["flight-1", "hotel-3"]},
    }

    submit_response = first_client.post(
        "/api/planner/proposals",
        headers=AUTH_HEADER,
        json={"trip_plan": trip_plan, "request": request_payload},
    )

    assert submit_response.status_code == 200
    execution_id = str(submit_response.json()["result_payload"]["execution_id"])

    second_client = TestClient(create_app(PlannerProposalStore(state_path=state_path)))
    status_response = second_client.get(
        f"/api/planner/proposals/proposal-123/executions/{execution_id}",
        headers=AUTH_HEADER,
    )
    evaluation_response = second_client.get(
        f"/api/planner/executions/{execution_id}/evaluation-result",
        headers=AUTH_HEADER,
    )

    assert status_response.status_code == 200
    status_payload = status_response.json()
    assert status_payload["operation"] == "poll_execution_status"
    assert status_payload["submission_status"] == "succeeded"
    assert status_payload["proposal_status"]["status"] == "approved"
    assert status_payload["proposal_status"]["approval_history"][0]["new_status"] == "approved"
    assert status_payload["proposal_status"]["validation_results"] == []
    assert status_payload["proposal_status"]["exception_requests"] == []
    assert evaluation_response.status_code == 200


def test_portal_artifact_download_requires_view_permission(monkeypatch) -> None:
    _set_bootstrap_runtime_env(monkeypatch)
    client = TestClient(create_app(PlannerProposalStore()))

    draft_id, _location = _create_portal_draft(client)
    # Model an unrelated browser without the creator's scoped view session.
    client.cookies.clear()
    artifact = client.get(f"/portal/review/{draft_id}/artifacts/itinerary")
    create_only_token = mint_bootstrap_token(
        subject="portal-submit-only",
        permissions=(Permission.CREATE,),
        provider="google",
        secret="bootstrap-secret-123",
        expires_in_seconds=600,
    )
    forbidden = client.get(
        f"/portal/review/{draft_id}/artifacts/itinerary",
        headers={"Authorization": f"Bearer {create_only_token}"},
    )

    assert artifact.status_code == 401
    assert artifact.json()["detail"] == "Missing bearer token."
    assert forbidden.status_code == 403
    assert forbidden.json()["detail"] == "Bootstrap token does not grant 'view'."


def test_portal_review_shows_auth_posture_and_hides_submit_for_view_only(
    monkeypatch,
) -> None:
    _set_bootstrap_runtime_env(monkeypatch)
    client = TestClient(create_app(PlannerProposalStore()))

    draft_id, _location = _create_portal_draft(client)
    view_only = _get_portal_review(
        client,
        draft_id,
        headers=_bootstrap_auth_header(
            subject="planner-reviewer",
            permissions=(Permission.VIEW,),
        ),
    )
    creator = _get_portal_review(
        client,
        draft_id,
        headers=_bootstrap_auth_header(
            subject="planner-author",
            permissions=(Permission.VIEW, Permission.CREATE),
        ),
    )

    assert view_only.status_code == 200
    assert "planner-reviewer" in view_only.text
    assert "Signed in via Google portal access" in view_only.text
    assert "Your permissions:" in view_only.text
    assert "Submit request" not in view_only.text
    assert (
        "Submit stays hidden until your account has permission to create travel requests."
        in view_only.text
    )
    assert creator.status_code == 200
    assert "planner-author" in creator.text
    assert "Submit request" in creator.text


def test_review_summary_uses_plain_language_without_internal_jargon(
    monkeypatch,
) -> None:
    """Issue #1861: review summary HTML uses plain-language labels for travelers and reviewers."""
    _set_bootstrap_runtime_env(monkeypatch)
    store = PlannerProposalStore()
    client = TestClient(create_app(store))

    traveler_headers = _bootstrap_auth_header(
        subject="traveler-alex",
        permissions=tuple(
            sorted(
                DEFAULT_ROLES[RoleName.TRAVELER].permissions,
                key=lambda permission: permission.value,
            )
        ),
    )
    view_only_headers = _bootstrap_auth_header(
        subject="planner-reviewer",
        permissions=(Permission.VIEW,),
    )

    passing_draft_id, _ = _create_portal_draft(client)
    failing_draft_id, _ = _create_portal_draft(
        client,
        payload=_short_notice_portal_payload("Seattle, WA", 3),
    )

    scenarios = (
        (
            "passing traveler",
            passing_draft_id,
            traveler_headers,
            "Passed",
            "Needs attention",
        ),
        (
            "passing view-only reviewer",
            passing_draft_id,
            view_only_headers,
            "Passed",
            "Needs attention",
        ),
        (
            "failing traveler",
            failing_draft_id,
            traveler_headers,
            "Needs attention",
            "Passed",
        ),
        (
            "failing view-only reviewer",
            failing_draft_id,
            view_only_headers,
            "Needs attention",
            "Passed",
        ),
    )

    for label, draft_id, headers, expected_status, unexpected_status in scenarios:
        response = _get_portal_review(client, draft_id, headers=headers)
        assert response.status_code == 200, label
        assert "Policy check" in response.text, label
        assert "Your access" in response.text, label
        assert "What you can do here" in response.text, label
        assert "Trip details summary" in response.text, label
        assert "Trip details complete" in response.text, label
        assert "Signed in via Google portal access" in response.text, label
        assert "Your permissions:" in response.text, label
        if "view-only" in label:
            assert (
                "You can review this draft, but submitting requires permission to create travel requests."
                in response.text
            ), label
            assert "Submit request" not in response.text, label
        else:
            assert "You can submit this travel request when you are ready." in response.text, label
        if expected_status == "Passed":
            assert "Ready to submit" in response.text, label
            assert (
                "Submitting sends this draft for review and saves the submission outcome with your"
                in response.text
            ), label
            if "view-only" in label:
                assert (
                    "Submit stays hidden until your account has permission to create travel requests."
                    in response.text
                ), label
            else:
                assert "Submit request" in response.text, label
        assert expected_status in response.text, label
        assert unexpected_status not in response.text, label
        for jargon in _REVIEW_SUMMARY_INTERNAL_JARGON:
            assert jargon not in response.text, f"{label}: found {jargon!r}"

    approver_headers = _bootstrap_auth_header(
        subject="manager-pat",
        permissions=(Permission.VIEW, Permission.APPROVE),
    )
    approver_response = _get_portal_review(client, passing_draft_id, headers=approver_headers)
    assert approver_response.status_code == 200
    assert (
        "You can open manager review tools from this page when approvals are needed."
        in approver_response.text
    )
    for jargon in _REVIEW_SUMMARY_INTERNAL_JARGON:
        assert jargon not in approver_response.text

    incomplete_payload = _portal_form_payload()
    incomplete_payload.pop("destination_zip")
    incomplete_draft = store.save_portal_draft(incomplete_payload)
    incomplete_response = _get_portal_review(
        client, incomplete_draft.draft_id, headers=traveler_headers
    )
    assert incomplete_response.status_code == 200
    assert "Missing required inputs" in incomplete_response.text
    assert "Follow-up questions" in incomplete_response.text
    for jargon in _REVIEW_SUMMARY_INTERNAL_JARGON:
        assert jargon not in incomplete_response.text

    monkeypatch.setenv("TPP_OIDC_PROVIDER", "azure_ad")
    azure_client = TestClient(create_app(PlannerProposalStore()))
    azure_headers = _bootstrap_auth_header(
        subject="traveler-azure",
        permissions=tuple(
            sorted(
                DEFAULT_ROLES[RoleName.TRAVELER].permissions,
                key=lambda permission: permission.value,
            )
        ),
        provider="azure_ad",
    )
    azure_draft_id, _ = _create_portal_draft(azure_client, headers=azure_headers)
    azure_response = _get_portal_review(azure_client, azure_draft_id, headers=azure_headers)
    assert azure_response.status_code == 200
    assert "Signed in via Azure AD portal access" in azure_response.text
    assert "Azure_ad" not in azure_response.text
    for jargon in _REVIEW_SUMMARY_INTERNAL_JARGON:
        assert jargon not in azure_response.text

    _set_oidc_runtime_env(monkeypatch)
    oidc_client = TestClient(create_app(PlannerProposalStore()))
    oidc_headers = _oidc_auth_header(monkeypatch)
    oidc_draft_id, _ = _create_portal_draft(oidc_client, headers=oidc_headers)
    oidc_response = _get_portal_review(oidc_client, oidc_draft_id, headers=oidc_headers)
    assert oidc_response.status_code == 200
    assert "Signed in with Google single sign-on" in oidc_response.text
    assert "Policy check" in oidc_response.text
    assert "Passed" in oidc_response.text
    for jargon in _REVIEW_SUMMARY_INTERNAL_JARGON:
        assert jargon not in oidc_response.text


def test_portal_review_detail_and_artifacts_require_view_permission(
    monkeypatch,
) -> None:
    _set_bootstrap_runtime_env(monkeypatch)
    client = TestClient(create_app(PlannerProposalStore()))
    draft_id, _location = _create_portal_draft(client)
    # Model an unrelated browser without the creator's scoped view session.
    client.cookies.clear()

    missing_detail = client.get(f"/portal/review/{draft_id}")
    missing_artifact = client.get(f"/portal/review/{draft_id}/artifacts/summary")
    create_only_header = _bootstrap_auth_header(
        subject="submit-only",
        permissions=(Permission.CREATE,),
    )
    forbidden_detail = client.get(
        f"/portal/review/{draft_id}",
        headers=create_only_header,
    )
    forbidden_artifact = client.get(
        f"/portal/review/{draft_id}/artifacts/summary",
        headers=create_only_header,
    )

    assert missing_detail.status_code == 401
    assert missing_artifact.status_code == 401
    assert forbidden_detail.status_code == 403
    assert forbidden_artifact.status_code == 403


def test_portal_routes_do_not_leave_legacy_request_paths_active() -> None:
    app = create_app()
    paths = {route.path for route in app.routes}

    assert "/portal/draft/new" in paths
    assert "/portal/draft" in paths
    assert "/portal/review/{draft_id}" in paths
    assert "/portal/expenses/new" in paths
    assert "/portal/expenses/review" in paths
    assert "/portal/expenses/{draft_id}" in paths
    assert all(not path.startswith("/portal/requests") for path in paths)


_SECURITY_MODEL_DOC = Path(__file__).resolve().parents[2] / "docs" / "security-model.md"
_MARKDOWN_HEADING_RE = re.compile(r"^(#{2,6})\s+(.+?)\s*$", re.MULTILINE)
_PERMISSION_TABLE_PATH_RE = re.compile(
    r"^\|\s*`(?:GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS)\s+(/[^`]+)`",
    re.MULTILINE,
)
_HTTP_METHODS = {"get", "post", "put", "patch", "delete", "head", "options"}
_LEGACY_UNWIRED_PREFIXES = (
    "/api/itineraries",
    "/api/approvals",
    "/api/exports",
    "/api/policy",
)


def _security_model_text() -> str:
    return _SECURITY_MODEL_DOC.read_text(encoding="utf-8")


def _markdown_sections(text: str) -> list[tuple[str, str]]:
    matches = list(_MARKDOWN_HEADING_RE.finditer(text))
    sections: list[tuple[str, str]] = []
    for index, match in enumerate(matches):
        level = len(match.group(1))
        end = len(text)
        for later in matches[index + 1 :]:
            if len(later.group(1)) <= level:
                end = later.start()
                break
        sections.append((match.group(2).strip(), text[match.end() : end]))
    return sections


def _is_implemented_permission_heading(title: str) -> bool:
    folded = title.casefold()
    return "implemented" in folded and "not implemented" not in folded and "planned" not in folded


def _implemented_permission_text(text: str) -> str:
    sections = [
        body
        for title, body in _markdown_sections(text)
        if _is_implemented_permission_heading(title)
    ]
    assert sections, "docs/security-model.md needs an implemented permission heading"
    return "\n".join(sections)


def _permission_table_paths(section: str) -> set[str]:
    return set(_PERMISSION_TABLE_PATH_RE.findall(section))


def _registered_openapi_paths() -> dict[str, set[str]]:
    spec = create_app().openapi()["paths"]
    return {
        path: {method.upper() for method in methods if method.lower() in _HTTP_METHODS}
        for path, methods in spec.items()
    }


def _assert_documented_paths_are_registered(section: str, registered: set[str]) -> None:
    listed = _permission_table_paths(section)
    assert listed, "implemented permission table must list routes"
    unwired = sorted(listed - registered)
    assert not unwired, f"implemented permission table lists unregistered paths: {unwired}"


def test_security_model_doc_lists_only_registered_api_routes() -> None:
    """Implemented permission rows must be routes create_app() actually registers."""

    registered = set(_registered_openapi_paths())
    text = _security_model_text()
    implemented = _implemented_permission_text(text)
    listed = _permission_table_paths(implemented)
    scoped = {
        path
        for path in registered
        if path.startswith("/portal") or path.startswith("/api/planner/")
    }
    _assert_documented_paths_are_registered(implemented, registered)
    assert listed == scoped
    for legacy in _LEGACY_UNWIRED_PREFIXES:
        assert legacy not in implemented

    planned = [
        body
        for title, body in _markdown_sections(text)
        if "planned" in title.casefold() and "not implemented" in title.casefold()
    ]
    assert planned, "legacy routes must sit under a planned / not implemented heading"
    planned_text = "\n".join(planned)
    for legacy in _LEGACY_UNWIRED_PREFIXES:
        assert legacy in planned_text


def test_security_model_doc_rejects_unregistered_itineraries_row() -> None:
    registered = set(_registered_openapi_paths())
    broken = _implemented_permission_text(_security_model_text())
    broken += "| `GET /api/itineraries` | `view` |\n"

    with pytest.raises(AssertionError, match="/api/itineraries"):
        _assert_documented_paths_are_registered(broken, registered)


def test_api_endpoint_permissions_reference_only_registered_routes() -> None:
    registered = _registered_openapi_paths()

    assert API_ENDPOINT_PERMISSIONS
    for endpoint in API_ENDPOINT_PERMISSIONS:
        method, path = endpoint.split(" ", 1)
        assert path in registered, endpoint
        assert method in registered[path], endpoint
        assert not any(path.startswith(legacy) for legacy in _LEGACY_UNWIRED_PREFIXES)

    for endpoint in PLANNED_ENDPOINT_PERMISSIONS:
        _method, path = endpoint.split(" ", 1)
        assert path not in registered
        assert endpoint not in API_ENDPOINT_PERMISSIONS


def test_operator_docs_do_not_reference_legacy_portal_requests_paths() -> None:
    """Operator docs must cite registered portal routes, not removed /portal/requests/*."""
    repo_root = Path(__file__).resolve().parents[2]
    readme = (repo_root / "README.md").read_text(encoding="utf-8")
    local_plan = (repo_root / "docs" / "local-testing-plan.md").read_text(encoding="utf-8")
    for label, text in (
        ("README.md", readme),
        ("docs/local-testing-plan.md", local_plan),
    ):
        assert (
            "/portal/requests" not in text
        ), f"{label} still references removed /portal/requests paths"
        assert (
            "/portal/draft/new" in text
        ), f"{label} must document /portal/draft/new for draft creation"
        assert (
            "/portal/review/{draft_id}" in text
        ), f"{label} must document /portal/review/{{draft_id}} for review"


def test_portal_artifacts_raise_runtime_error_without_bundle_mappings(
    monkeypatch,
) -> None:
    _set_runtime_env(monkeypatch)
    client = TestClient(create_app(PlannerProposalStore()), raise_server_exceptions=False)

    def invalid_bundle(**_kwargs):
        return {"itinerary_excel": "bad", "summary_pdf": "bad"}

    monkeypatch.setattr(portal_review, "build_output_bundle", invalid_bundle)

    draft_id, _location = _create_portal_draft(client)
    response = client.get(
        f"/portal/review/{draft_id}",
        headers=AUTH_HEADER,
    )

    assert response.status_code == 500


def test_portal_artifacts_runtime_error_survives_python_optimized_mode() -> None:
    project_root = Path(__file__).resolve().parents[2]
    script = """
import sys
from pathlib import Path

sys.path.insert(0, str(Path.cwd() / "src"))

import travel_plan_permission.portal_review as portal_review

portal_review.render_travel_spreadsheet_bytes = lambda *args, **kwargs: b"x"
portal_review.build_output_bundle = (
    lambda **kwargs: {"itinerary_excel": "bad", "summary_pdf": "bad"}
)

try:
    portal_review._portal_artifacts(canonical=object(), plan=object(), answers={})
except RuntimeError:
    raise SystemExit(0)
except Exception as exc:
    print(type(exc).__name__, exc)
    raise SystemExit(2)

raise SystemExit(1)
"""

    result = subprocess.run(
        [sys.executable, "-O", "-c", script],
        cwd=project_root,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr or result.stdout


def _set_demo_runtime_env(monkeypatch) -> None:
    """Bootstrap-token runtime config + demo mode for the synthetic demo path."""

    monkeypatch.setenv("TPP_BASE_URL", "http://127.0.0.1:8000")
    monkeypatch.setenv("TPP_OIDC_PROVIDER", "google")
    monkeypatch.setenv("TPP_AUTH_MODE", "bootstrap-token")
    monkeypatch.setenv("TPP_BOOTSTRAP_SIGNING_SECRET", "bootstrap-secret-123")
    monkeypatch.setenv("TPP_DEMO_MODE", "1")
    monkeypatch.delenv("TPP_PORTAL_DATABASE_URL", raising=False)


def test_demo_mode_seeds_reviewable_queue(monkeypatch) -> None:
    # Demo mode OFF: the gate still holds for the proprietary zone (no token -> 401).
    monkeypatch.delenv("TPP_DEMO_MODE", raising=False)
    _set_bootstrap_runtime_env(monkeypatch)
    gated_client = TestClient(create_app(PlannerProposalStore()))
    gated = gated_client.get("/portal/manager/reviews")
    assert gated.status_code == 401

    # Demo mode ON: the queue is seeded from fixtures and reachable with the token.
    _set_demo_runtime_env(monkeypatch)
    client = TestClient(create_app(PlannerProposalStore()))
    token = mint_bootstrap_token(
        subject="tpp-demo-reviewer",
        permissions=(Permission.VIEW,),
        provider="google",
        secret="bootstrap-secret-123",
        expires_in_seconds=600,
    )
    response = client.get(
        "/portal/manager/reviews",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert response.status_code == 200
    # At least one seeded review row is rendered in the queue.
    assert "review" in response.text.lower()
    assert "/portal/manager/reviews/" in response.text


def test_demo_seed_values_originate_from_fixtures(monkeypatch) -> None:
    _set_demo_runtime_env(monkeypatch)
    client = TestClient(create_app(PlannerProposalStore()))
    token = mint_bootstrap_token(
        subject="tpp-demo-reviewer",
        permissions=(Permission.VIEW,),
        provider="google",
        secret="bootstrap-secret-123",
        expires_in_seconds=600,
    )
    response = client.get(
        "/portal/manager/reviews",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert response.status_code == 200

    # The rendered queue must carry a value taken directly from the repo fixture,
    # proving the seed is synthetic (no hand-typed / real data).
    fixture_path = (
        Path(http_service.__file__).resolve().parents[2]
        / "tests"
        / "fixtures"
        / "canonical_trip_plan_realistic.json"
    )
    fixture = json.loads(fixture_path.read_text(encoding="utf-8"))
    fixture_traveler = fixture["traveler_name"]
    assert fixture_traveler in html.unescape(response.text)


def test_demo_mode_off_does_not_seed(monkeypatch) -> None:
    _set_bootstrap_runtime_env(monkeypatch)
    monkeypatch.delenv("TPP_DEMO_MODE", raising=False)
    store = PlannerProposalStore()
    create_app(store)
    assert store.list_manager_reviews() == []


def test_demo_mode_refused_for_real_postgres_backend(monkeypatch) -> None:
    _set_demo_runtime_env(monkeypatch)
    monkeypatch.setenv("TPP_PORTAL_DATABASE_URL", "postgresql://user:pw@db.internal/tpp")
    store = PlannerProposalStore()
    create_app(store)
    # Synthetic seeding must never write into a proprietary-data store.
    assert store.list_manager_reviews() == []


_EPHEMERAL_BANNER_MARKER = 'data-testid="ephemeral-state-banner"'


def test_portal_home_warns_when_state_ephemeral(monkeypatch) -> None:
    # /tmp-backed state (the render.yaml synthetic-demo default) does not
    # survive restarts/redeploys, so the portal home must warn testers.
    _set_runtime_env(monkeypatch)
    monkeypatch.delenv("TPP_PORTAL_DATABASE_URL", raising=False)
    monkeypatch.setenv("TPP_PORTAL_STATE_PATH", "/tmp/tpp/portal-runtime-state.sqlite3")

    client = TestClient(create_app(PlannerProposalStore()))

    response = client.get("/portal")

    assert response.status_code == 200
    assert _EPHEMERAL_BANNER_MARKER in response.text
    assert "submissions are not retained" in response.text


def test_portal_home_omits_warning_when_state_durable(monkeypatch) -> None:
    # A configured Postgres backend is durable, so the warning must be absent.
    _set_runtime_env(monkeypatch)
    monkeypatch.setenv("TPP_PORTAL_DATABASE_URL", "postgresql://user:pw@db.internal/tpp")

    client = TestClient(create_app(PlannerProposalStore()))

    response = client.get("/portal")

    assert response.status_code == 200
    assert _EPHEMERAL_BANNER_MARKER not in response.text


def test_portal_state_is_ephemeral_classification(monkeypatch, tmp_path) -> None:
    monkeypatch.delenv("TPP_PORTAL_DATABASE_URL", raising=False)

    monkeypatch.setenv("TPP_PORTAL_STATE_PATH", "/tmp/tpp/portal-runtime-state.sqlite3")
    assert http_service._portal_state_is_ephemeral() is True

    durable_alias = tmp_path / "durable-alias"
    durable_alias.symlink_to(Path(tempfile.gettempdir()), target_is_directory=True)
    monkeypatch.setenv("TPP_PORTAL_STATE_PATH", str(durable_alias / "portal-runtime-state.sqlite3"))
    assert http_service._portal_state_is_ephemeral() is True

    # A persistent, non-temp path is treated as durable.
    monkeypatch.setenv("TPP_PORTAL_STATE_PATH", "/srv/tpp/portal-runtime-state.sqlite3")
    assert http_service._portal_state_is_ephemeral() is False

    # An explicit Postgres backend is always durable regardless of state path.
    monkeypatch.setenv("TPP_PORTAL_STATE_PATH", "/tmp/tpp/portal-runtime-state.sqlite3")
    monkeypatch.setenv("TPP_PORTAL_DATABASE_URL", "postgresql://user:pw@db.internal/tpp")
    assert http_service._portal_state_is_ephemeral() is False


def test_portal_receipt_delivery_configuration(
    expense_auth_header, tmp_path, monkeypatch, receipt_hosted_delivery
) -> None:
    import csv
    from io import StringIO
    from pathlib import Path
    from urllib.parse import parse_qs, unquote, urlsplit

    from travel_plan_permission.export import ExportService

    store = PlannerProposalStore()
    _seed_manager_review(store)
    client = TestClient(create_app(store), headers=expense_auth_header)
    response = client.post("/portal/expenses/review", data=_expense_form_payload())
    assert response.status_code == 200
    draft_id = re.search(r"/portal/expenses/([^/]+)/artifacts/expense-csv", response.text).group(1)
    route = f"/portal/expenses/{draft_id}/artifacts/expense-csv"
    exported = client.get(route)
    assert exported.status_code == 200
    local = next(csv.DictReader(StringIO(exported.text)))["receipt_link"]
    assert Path(unquote(urlsplit(local).path)).read_bytes() == b"fixture receipt"
    assert "expires" not in local

    hosted = TestClient(
        create_app(
            store,
            export_service=ExportService(receipt_delivery=receipt_hosted_delivery),
        ),
        headers=expense_auth_header,
    )
    hosted_review = hosted.post("/portal/expenses/review", data=_expense_form_payload())
    assert hosted_review.status_code == 200
    exported = hosted.get(route)
    assert exported.status_code == 200
    signed = next(csv.DictReader(StringIO(exported.text)))["receipt_link"]
    expiry = datetime.fromtimestamp(int(parse_qs(urlsplit(signed).query)["expires"][0]), UTC)
    verify = receipt_hosted_delivery.verifier
    assert verify(signed, "receipts/hotel-folio.pdf", expiry, datetime.now(UTC))
    assert not verify(signed, "receipts/hotel-folio.pdf", expiry, expiry)
    assert not verify(signed + "x", "receipts/hotel-folio.pdf", expiry, datetime.now(UTC))

    # Reconfiguration cannot serve obsolete cached local or placeholder exports.
    monkeypatch.delenv("TPP_RECEIPT_MODE")
    unconfigured = TestClient(create_app(store), headers=expense_auth_header)
    failed = unconfigured.get(route)
    assert failed.status_code == 400
    assert "Receipt delivery is not configured" in failed.text
    assert "receipts.example.com" not in failed.text
    failed = unconfigured.post("/portal/expenses/review", data=_expense_form_payload())
    assert failed.status_code == 400
    assert "TPP_RECEIPT_ROOT" in failed.text
    (tmp_path / "receipts" / "hotel-folio.pdf").unlink()
    failed = client.get(route)
    assert failed.status_code == 400
    assert "readable file" in failed.text


@pytest.mark.parametrize("final_action", ["approve", "reject"])
@pytest.mark.parametrize("action", ["approve", "reject", "request_changes"])
@pytest.mark.parametrize(
    ("rationale", "expected_status", "expected_error"),
    [
        ("Repeated decision.", 409, "finalized reviews cannot be changed"),
        ("", 400, "require rationale text"),
        (" \t\n", 400, "require rationale text"),
    ],
)
def test_finalized_manager_review_conflict_preserves_persisted_state(
    monkeypatch,
    tmp_path: Path,
    final_action: str,
    action: str,
    rationale: str,
    expected_status: int,
    expected_error: str,
) -> None:
    _set_bootstrap_runtime_env(monkeypatch)
    audit_path = tmp_path / "finalized-audit.sqlite3"
    monkeypatch.setenv(audit.AUDIT_PATH_ENV_VAR, str(audit_path))
    state_path = tmp_path / "finalized-state.sqlite3"
    store = PlannerProposalStore(state_path=state_path)
    review = _seed_manager_review(store, status=http_service.ReviewStatus.PENDING_MANAGER_REVIEW)
    client = TestClient(create_app(store))
    headers = _bootstrap_auth_header(
        subject="manager", permissions=(Permission.VIEW, Permission.APPROVE)
    )
    url = f"/portal/manager/reviews/{review.review_id}/decision"
    response = client.post(
        url,
        headers=headers,
        data={"action": final_action, "rationale": "Final decision."},
        follow_redirects=False,
    )
    assert response.status_code == 303
    before = store.lookup_manager_review(review.review_id)
    before_events = store.list_audit_events()
    before_pending = list(store.pending_audit_events)
    # The guard must also apply to state restored from durable storage.
    reopened = PlannerProposalStore(state_path=state_path)
    client = TestClient(create_app(reopened))

    response = client.post(
        url,
        headers=headers,
        data={"action": action, "rationale": rationale},
        follow_redirects=False,
    )

    assert response.status_code == expected_status
    assert expected_error in response.text
    assert reopened.lookup_manager_review(review.review_id) == before
    assert reopened.list_audit_events() == before_events
    assert reopened.pending_audit_events == before_pending
    restored = PlannerProposalStore(state_path=state_path)
    assert restored.lookup_manager_review(review.review_id) == before
    assert restored.list_audit_events() == before_events
    audit_store = audit.SQLiteAuditEventStore(audit_path)
    audit_store.initialize()
    try:
        decisions = [
            event
            for event in audit_store.query(event_type=audit.EVENT_PROPOSAL_STATUS_CHANGE)
            if event.target_id == review.review_id
        ]
    finally:
        audit_store.close()
    assert len(decisions) == 1
    assert decisions[0].metadata["action"] == final_action


@pytest.mark.parametrize(
    ("action", "rationale"), [("not-an-action", "Valid rationale."), ("approve", " ")]
)
def test_manager_review_bad_input_remains_bad_request(
    monkeypatch, action: str, rationale: str
) -> None:
    _set_bootstrap_runtime_env(monkeypatch)
    store = PlannerProposalStore()
    review = _seed_manager_review(store, status=http_service.ReviewStatus.PENDING_MANAGER_REVIEW)
    client = TestClient(create_app(store))
    response = client.post(
        f"/portal/manager/reviews/{review.review_id}/decision",
        headers=_bootstrap_auth_header(
            subject="manager", permissions=(Permission.VIEW, Permission.APPROVE)
        ),
        data={"action": action, "rationale": rationale},
        follow_redirects=False,
    )

    assert response.status_code == 400
    assert store.lookup_manager_review(review.review_id) == review


def _workbook_xml_text(content: bytes) -> str:
    with zipfile.ZipFile(io.BytesIO(content)) as archive:
        return "\n".join(
            archive.read(name).decode("utf-8", errors="ignore")
            for name in archive.namelist()
            if name.endswith(".xml")
        )


def test_manager_review_resubmit_refreshes_trip_plan(monkeypatch, tmp_path) -> None:
    _set_bootstrap_runtime_env(monkeypatch)
    state_path = tmp_path / "resubmitted.sqlite3"
    store = PlannerProposalStore(state_path=state_path)
    client = TestClient(create_app(store))
    traveler = _bootstrap_auth_header(
        subject="traveler", permissions=(Permission.VIEW, Permission.CREATE)
    )
    manager = _bootstrap_auth_header(
        subject="manager", permissions=(Permission.VIEW, Permission.APPROVE)
    )
    initial_payload = _portal_form_payload()
    draft_id, _ = _create_portal_draft(client, payload=initial_payload, headers=traveler)
    persisted_draft = store.lookup_portal_draft(draft_id)
    assert persisted_draft is not None
    assert persisted_draft.receipt_binding is None
    assert persisted_draft.owner is not None
    assert (
        persisted_draft.owner.owner_mode,
        persisted_draft.owner.owner_provider,
        persisted_draft.owner.owner_subject,
        persisted_draft.owner.owner_namespace,
    ) == ("bootstrap-token", "google", "traveler", "google")

    # Populate cached artifacts before correction and verify no edit link before request_changes.
    pre_review = client.get(f"/portal/review/{draft_id}", headers=traveler)
    assert pre_review.status_code == 200
    assert f"/portal/draft/{draft_id}/edit" not in pre_review.text
    pre_summary = client.get(f"/portal/review/{draft_id}/artifacts/summary", headers=traveler)
    assert pre_summary.status_code == 200
    assert pre_summary.content.startswith(b"%PDF")
    pre_itinerary = client.get(f"/portal/review/{draft_id}/artifacts/itinerary", headers=traveler)
    assert pre_itinerary.status_code == 200
    assert "Alex Rivera" in _workbook_xml_text(pre_itinerary.content)
    assert store.lookup_portal_draft(draft_id).cached_artifacts

    submit_url = f"/portal/review/{draft_id}/submit"
    assert client.post(submit_url, headers=traveler).status_code == 200
    first = store.lookup_manager_review_for_draft(draft_id)
    assert first is not None
    pending_review = client.get(f"/portal/review/{draft_id}", headers=traveler)
    assert pending_review.status_code == 200
    assert f"/portal/draft/{draft_id}/edit" not in pending_review.text

    decision = client.post(
        f"/portal/manager/reviews/{first.review_id}/decision",
        headers=manager,
        data={"action": "request_changes", "rationale": "Correct the traveler name."},
        follow_redirects=False,
    )
    assert decision.status_code == 303
    requested = store.lookup_manager_review_for_draft(draft_id)
    assert requested is not None
    assert requested.trip_plan.approval_history[-1].justification == "Correct the traveler name."

    # Review page surfaces the correction link only to the eligible owner.
    changes_review = client.get(f"/portal/review/{draft_id}", headers=traveler)
    assert changes_review.status_code == 200
    assert f"/portal/draft/{draft_id}/edit" in changes_review.text
    view_only = _bootstrap_auth_header(subject="traveler", permissions=(Permission.VIEW,))
    assert f"/portal/draft/{draft_id}/edit" not in (
        client.get(f"/portal/review/{draft_id}", headers=view_only).text
    )
    assert f"/portal/draft/{draft_id}/edit" not in (
        client.get(f"/portal/review/{draft_id}", headers=manager).text
    )

    # Reload after request_changes so correction runs against persisted CHANGES_REQUESTED state.
    store.close()
    store = PlannerProposalStore(state_path=state_path)
    client = TestClient(create_app(store))
    reloaded_review = store.lookup_manager_review_for_draft(draft_id)
    assert reloaded_review is not None
    assert reloaded_review.review_id == first.review_id
    assert reloaded_review.status is http_service.ReviewStatus.CHANGES_REQUESTED
    assert (
        reloaded_review.trip_plan.approval_history[-1].justification == "Correct the traveler name."
    )

    # Prefilled GET correction route renders current answers and manager rationale.
    edit_url = f"/portal/draft/{draft_id}/edit"
    edit_form = client.get(edit_url, headers=traveler)
    assert edit_form.status_code == 200
    assert edit_form.headers["cache-control"] == "no-store"
    assert f'action="{edit_url}"' in edit_form.text
    assert 'value="Alex Rivera"' in edit_form.text
    assert "Correct the traveler name." in edit_form.text

    # Invalid correction is rejected with 400 without mutating stored answers or artifacts.
    before_invalid = store._serialize_state()
    invalid_payload = {**initial_payload, "destination_zip": "98A01"}
    invalid_edit = client.post(
        edit_url,
        headers=traveler,
        data=invalid_payload,
        follow_redirects=False,
    )
    assert invalid_edit.status_code == 400
    assert 'data-template="validation-feedback"' in invalid_edit.text
    assert f'action="{edit_url}"' in invalid_edit.text
    assert store._serialize_state() == before_invalid

    # Valid HTTP correction updates the persisted draft and invalidates stale cached artifacts.
    corrected_payload = {**initial_payload, "traveler_name": "CHANGED-TRAVELER"}
    edited = client.post(
        edit_url,
        headers=traveler,
        data=corrected_payload,
        follow_redirects=False,
    )
    assert edited.status_code == 303
    assert edited.headers["location"].endswith(f"/portal/review/{draft_id}")
    after_edit_draft = store.lookup_portal_draft(draft_id)
    assert after_edit_draft is not None
    assert after_edit_draft.answers["traveler_name"] == "CHANGED-TRAVELER"
    assert after_edit_draft.owner == persisted_draft.owner
    assert after_edit_draft.cached_artifacts == {}

    # Derived artifacts regenerate from the corrected answers rather than serving stale cache.
    refreshed_summary = client.get(f"/portal/review/{draft_id}/artifacts/summary", headers=traveler)
    assert refreshed_summary.status_code == 200
    assert refreshed_summary.content.startswith(b"%PDF")
    assert refreshed_summary.content != pre_summary.content
    refreshed_itinerary = client.get(
        f"/portal/review/{draft_id}/artifacts/itinerary", headers=traveler
    )
    assert refreshed_itinerary.status_code == 200
    assert refreshed_itinerary.content.startswith(b"PK")
    refreshed_xml = _workbook_xml_text(refreshed_itinerary.content)
    assert "CHANGED-TRAVELER" in refreshed_xml
    assert "Alex Rivera" not in refreshed_xml

    # Reload from SQLite before resubmission to confirm corrected answers and owner persist.
    store.close()
    store = PlannerProposalStore(state_path=state_path)
    client = TestClient(create_app(store))
    reloaded_draft = store.lookup_portal_draft(draft_id)
    assert reloaded_draft is not None
    assert reloaded_draft.answers["traveler_name"] == "CHANGED-TRAVELER"
    assert reloaded_draft.owner == persisted_draft.owner

    current_states = []
    original = http_service.portal_review_state_for_persisted_draft

    def capture_review(*args, **kwargs):
        result = original(*args, **kwargs)
        current_states.append(result)
        return result

    monkeypatch.setattr(
        http_service,
        "portal_review_state_for_persisted_draft",
        capture_review,
    )
    assert client.post(submit_url, headers=traveler).status_code == 200
    refreshed = store.lookup_manager_review_for_draft(draft_id)
    assert refreshed is not None
    assert refreshed.review_id == first.review_id
    assert refreshed.trip_plan.traveler_name == "CHANGED-TRAVELER"
    assert refreshed.policy_snapshot == current_states[0].policy_snapshot
    assert refreshed.policy_snapshot != first.policy_snapshot
    assert refreshed.policy_result == current_states[0].policy_result
    assert refreshed.status is http_service.ReviewStatus.PENDING_MANAGER_REVIEW
    assert refreshed.trip_plan.status.value == "submitted"
    assert refreshed.submitted_at == first.submitted_at
    assert refreshed.updated_at > requested.updated_at
    assert refreshed.trip_plan.approval_history == requested.trip_plan.approval_history
    assert refreshed.history[:-1] == requested.history
    assert [e.event_type for e in refreshed.history].count("resubmitted") == 1
    assert refreshed.history[-1].event_type == "resubmitted"
    reloaded = PlannerProposalStore(state_path=state_path)
    try:
        persisted_after_resubmit = reloaded.lookup_manager_review_for_draft(draft_id)
        assert persisted_after_resubmit == refreshed
        assert persisted_after_resubmit is not None
        assert persisted_after_resubmit.status is http_service.ReviewStatus.PENDING_MANAGER_REVIEW
        assert [event.event_type for event in persisted_after_resubmit.history].count(
            "resubmitted"
        ) == 1
        assert persisted_after_resubmit.review_id == first.review_id
        assert (
            persisted_after_resubmit.trip_plan.approval_history
            == requested.trip_plan.approval_history
        )
        reloaded.close()
        after_resubmit_reload = PlannerProposalStore(state_path=state_path)
        try:
            survived_reload = after_resubmit_reload.lookup_manager_review_for_draft(draft_id)
            assert survived_reload is not None
            assert survived_reload.review_id == first.review_id
            assert survived_reload.status is http_service.ReviewStatus.PENDING_MANAGER_REVIEW
            assert (
                survived_reload.trip_plan.approval_history == requested.trip_plan.approval_history
            )
            assert [event.event_type for event in survived_reload.history].count("resubmitted") == 1
        finally:
            after_resubmit_reload.close()
        reloaded = PlannerProposalStore(state_path=state_path)
        restarted = TestClient(create_app(reloaded))
        for url in [
            "/portal/manager/reviews",
            f"/portal/manager/reviews/{first.review_id}",
        ]:
            response = restarted.get(url, headers=manager)
            assert response.status_code == 200
            assert "CHANGED-TRAVELER" in response.text
            if url.endswith(first.review_id):
                approval_history = response.text.split("<h3>Approval history</h3>", 1)[1]
                assert "Correct the traveler name." in approval_history
    finally:
        reloaded.close()
    # Duplicate submission while pending must not add history or replace the snapshot.
    assert client.post(submit_url, headers=traveler).status_code == 200
    assert store.lookup_manager_review_for_draft(draft_id) == refreshed
    store.close()


def test_draft_correction_policy_blocking_change_invalidates_stale_artifacts(
    monkeypatch, tmp_path
) -> None:
    """Correcting a draft into a policy-blocking state must block downloads and submit."""
    _set_bootstrap_runtime_env(monkeypatch)
    store = PlannerProposalStore(state_path=tmp_path / "blocking-edit.sqlite3")
    client = TestClient(create_app(store))
    traveler = _bootstrap_auth_header(
        subject="traveler", permissions=(Permission.VIEW, Permission.CREATE)
    )
    manager = _bootstrap_auth_header(
        subject="manager", permissions=(Permission.VIEW, Permission.APPROVE)
    )
    payload = _portal_form_payload()
    draft_id, _ = _create_portal_draft(client, payload=payload, headers=traveler)
    assert (
        client.get(f"/portal/review/{draft_id}/artifacts/summary", headers=traveler).status_code
        == 200
    )
    assert store.lookup_portal_draft(draft_id).cached_artifacts
    assert client.post(f"/portal/review/{draft_id}/submit", headers=traveler).status_code == 200
    review = store.lookup_manager_review_for_draft(draft_id)
    assert review is not None
    assert (
        client.post(
            f"/portal/manager/reviews/{review.review_id}/decision",
            headers=manager,
            data={"action": "request_changes", "rationale": "Update fare details."},
            follow_redirects=False,
        ).status_code
        == 303
    )

    blocking_payload = {
        **payload,
        "flight_pref_outbound.roundtrip_cost": "900.00",
        "lowest_cost_roundtrip": "300.00",
        "fare_evidence_attached": "false",
    }
    blocking_payload.pop("selected_fare", None)
    blocking_payload.pop("lowest_fare", None)
    edited = client.post(
        f"/portal/draft/{draft_id}/edit",
        headers=traveler,
        data=blocking_payload,
        follow_redirects=False,
    )
    assert edited.status_code == 303
    assert store.lookup_portal_draft(draft_id).cached_artifacts == {}
    assert (
        client.get(f"/portal/review/{draft_id}/artifacts/summary", headers=traveler).status_code
        == 403
    )
    assert client.post(f"/portal/review/{draft_id}/submit", headers=traveler).status_code == 409
    store.close()


def test_draft_correction_rejects_invalid_policy_field_answers(monkeypatch, tmp_path) -> None:
    """POST correction revalidates merged policy answers and rejects schema violations."""
    _set_bootstrap_runtime_env(monkeypatch)
    store = PlannerProposalStore(state_path=tmp_path / "policy-field-edit.sqlite3")
    client = TestClient(create_app(store))
    traveler = _bootstrap_auth_header(
        subject="traveler", permissions=(Permission.VIEW, Permission.CREATE)
    )
    manager = _bootstrap_auth_header(
        subject="manager", permissions=(Permission.VIEW, Permission.APPROVE)
    )
    payload = _portal_form_payload()
    draft_id, _ = _create_portal_draft(client, payload=payload, headers=traveler)
    assert client.post(f"/portal/review/{draft_id}/submit", headers=traveler).status_code == 200
    review = store.lookup_manager_review_for_draft(draft_id)
    assert review is not None
    assert (
        client.post(
            f"/portal/manager/reviews/{review.review_id}/decision",
            headers=manager,
            data={"action": "request_changes", "rationale": "Fix duration."},
            follow_redirects=False,
        ).status_code
        == 303
    )

    edit_url = f"/portal/draft/{draft_id}/edit"
    before_state = store._serialize_state()
    invalid_policy_payload = {**payload, "flight_duration_hours": "not-a-number"}
    response = client.post(
        edit_url,
        headers=traveler,
        data=invalid_policy_payload,
        follow_redirects=False,
    )
    assert response.status_code == 400
    assert 'data-template="validation-feedback"' in response.text
    assert "flight_duration_hours" in response.text
    assert store._serialize_state() == before_state
    store.close()


def _draft_in_changes_requested(client, store, payload, traveler, manager) -> str:
    draft_id, _ = _create_portal_draft(client, payload=payload, headers=traveler)
    assert client.post(f"/portal/review/{draft_id}/submit", headers=traveler).status_code == 200
    review = store.lookup_manager_review_for_draft(draft_id)
    assert review is not None
    assert (
        client.post(
            f"/portal/manager/reviews/{review.review_id}/decision",
            headers=manager,
            data={"action": "request_changes", "rationale": "Correct the request."},
            follow_redirects=False,
        ).status_code
        == 303
    )
    return draft_id


def test_draft_correction_submit_rejects_answers_changed_at_boundary(monkeypatch, tmp_path) -> None:
    """A correction committed after submit built its review must not resubmit stale answers."""
    _set_bootstrap_runtime_env(monkeypatch)
    store = PlannerProposalStore(state_path=tmp_path / "boundary.sqlite3")
    client = TestClient(create_app(store))
    traveler = _bootstrap_auth_header(
        subject="traveler", permissions=(Permission.VIEW, Permission.CREATE)
    )
    manager = _bootstrap_auth_header(
        subject="manager", permissions=(Permission.VIEW, Permission.APPROVE)
    )
    payload = _portal_form_payload()
    draft_id = _draft_in_changes_requested(client, store, payload, traveler, manager)
    requested = store.lookup_manager_review_for_draft(draft_id)
    assert requested is not None
    traveler_context = http_service._authorize_request(
        traveler["Authorization"], required_permission=Permission.CREATE, route="test"
    )

    original = http_service.portal_review_state_for_persisted_draft
    calls = []

    def correct_after_review_built(*args, **kwargs):
        result = original(*args, **kwargs)
        if not calls:
            # Runs between portal_review_state_for_persisted_draft and
            # complete_portal_submission in the submit route.
            store.update_portal_draft_for_changes_requested(
                draft_id,
                {**result.answers, "traveler_name": "BOUNDARY-TRAVELER"},
                auth_context=traveler_context,
            )
        calls.append(result)
        return result

    monkeypatch.setattr(
        http_service,
        "portal_review_state_for_persisted_draft",
        correct_after_review_built,
    )
    response = client.post(f"/portal/review/{draft_id}/submit", headers=traveler)

    assert response.status_code == 409
    assert "changed while submitting" in response.text
    assert calls[0].answers["traveler_name"] == "Alex Rivera"
    current = store.lookup_manager_review_for_draft(draft_id)
    assert current == requested
    assert current.status is http_service.ReviewStatus.CHANGES_REQUESTED
    assert current.trip_plan.traveler_name == "Alex Rivera"
    assert store.lookup_portal_draft(draft_id).answers["traveler_name"] == "BOUNDARY-TRAVELER"
    store.close()


def test_draft_correction_preserves_answers_not_posted_by_form(monkeypatch, tmp_path) -> None:
    """Fields the edit form does not render survive a correction; posted blanks clear."""
    _set_bootstrap_runtime_env(monkeypatch)
    store = PlannerProposalStore(state_path=tmp_path / "merge-edit.sqlite3")
    client = TestClient(create_app(store))
    traveler = _bootstrap_auth_header(
        subject="traveler", permissions=(Permission.VIEW, Permission.CREATE)
    )
    manager = _bootstrap_auth_header(
        subject="manager", permissions=(Permission.VIEW, Permission.APPROVE)
    )
    payload = {
        **_portal_form_payload(),
        "ground_transport.rental_planned": "true",
        "ground_transport.rental_cost": "240.00",
    }
    draft_id = _draft_in_changes_requested(client, store, payload, traveler, manager)
    stored = store.lookup_portal_draft(draft_id)
    assert stored.answers["ground_transport.rental_planned"] is True
    assert stored.answers["ground_transport.rental_cost"] == "240.00"

    edit_form = client.get(f"/portal/draft/{draft_id}/edit", headers=traveler)
    assert edit_form.status_code == 200
    assert 'name="ground_transport.rental_cost"' not in edit_form.text
    browser_post = {
        key: value
        for key, value in payload.items()
        if key not in {"ground_transport.rental_planned", "ground_transport.rental_cost"}
    }
    browser_post.update({"traveler_name": "CHANGED-TRAVELER", "notes": ""})
    edited = client.post(
        f"/portal/draft/{draft_id}/edit",
        headers=traveler,
        data=browser_post,
        follow_redirects=False,
    )

    assert edited.status_code == 303
    answers = store.lookup_portal_draft(draft_id).answers
    assert answers["traveler_name"] == "CHANGED-TRAVELER"
    assert answers["ground_transport.rental_planned"] is True
    assert answers["ground_transport.rental_cost"] == "240.00"
    assert "notes" not in answers
    store.close()


def test_draft_correction_drops_stale_artifact_cache_write(monkeypatch, tmp_path) -> None:
    """Artifacts rendered from pre-correction answers must not repopulate the cache."""
    _set_bootstrap_runtime_env(monkeypatch)
    store = PlannerProposalStore(state_path=tmp_path / "stale-cache.sqlite3")
    client = TestClient(create_app(store))
    traveler = _bootstrap_auth_header(
        subject="traveler", permissions=(Permission.VIEW, Permission.CREATE)
    )
    manager = _bootstrap_auth_header(
        subject="manager", permissions=(Permission.VIEW, Permission.APPROVE)
    )
    payload = _portal_form_payload()
    draft_id = _draft_in_changes_requested(client, store, payload, traveler, manager)
    assert store.lookup_portal_draft(draft_id).cached_artifacts == {}
    traveler_context = http_service._authorize_request(
        traveler["Authorization"], required_permission=Permission.CREATE, route="test"
    )
    render_started = threading.Event()
    release_render = threading.Event()
    original_artifacts = portal_review._portal_artifacts

    def paused_artifacts(*args, **kwargs):
        artifacts = original_artifacts(*args, **kwargs)
        render_started.set()
        assert release_render.wait(timeout=30)
        return artifacts

    monkeypatch.setattr(portal_review, "_portal_artifacts", paused_artifacts)
    outcome: dict[str, object] = {}

    def download_stale() -> None:
        bg_client = TestClient(create_app(store))
        try:
            outcome["response"] = bg_client.get(
                f"/portal/review/{draft_id}/artifacts/itinerary", headers=traveler
            )
        except BaseException as exc:  # noqa: BLE001
            outcome["error"] = exc

    thread = threading.Thread(target=download_stale)
    thread.start()
    try:
        assert render_started.wait(timeout=30)
        store.update_portal_draft_for_changes_requested(
            draft_id,
            {
                **store.lookup_portal_draft(draft_id).answers,
                "traveler_name": "CHANGED-TRAVELER",
            },
            auth_context=traveler_context,
        )
    finally:
        release_render.set()
    thread.join(timeout=30)
    assert not thread.is_alive()
    assert "error" not in outcome, outcome.get("error")
    assert outcome["response"].status_code == 200
    assert store.lookup_portal_draft(draft_id).cached_artifacts == {}
    itinerary = client.get(f"/portal/review/{draft_id}/artifacts/itinerary", headers=traveler)
    assert itinerary.status_code == 200
    xml = _workbook_xml_text(itinerary.content)
    assert "CHANGED-TRAVELER" in xml
    assert "Alex Rivera" not in xml
    store.close()


def test_draft_correction_survives_post_commit_snapshot_reload_failure(
    monkeypatch, tmp_path
) -> None:
    """A failed snapshot reload after save must not fail a committed correction."""
    _set_bootstrap_runtime_env(monkeypatch)
    state_path = tmp_path / "refresh-failure.sqlite3"
    store = PlannerProposalStore(state_path=state_path)
    client = TestClient(create_app(store))
    traveler = _bootstrap_auth_header(
        subject="traveler", permissions=(Permission.VIEW, Permission.CREATE)
    )
    manager = _bootstrap_auth_header(
        subject="manager", permissions=(Permission.VIEW, Permission.APPROVE)
    )
    draft_id = _draft_in_changes_requested(client, store, _portal_form_payload(), traveler, manager)
    assert store.store is not None
    real_load = store.store.load_snapshot
    real_save = store.store.save_snapshot
    saved: dict[str, bool] = {"done": False}

    def save_and_mark(snapshot, replace=True):
        result = real_save(snapshot, replace=replace)
        saved["done"] = True
        return result

    def load_or_fail():
        if saved["done"]:
            raise RuntimeError("snapshot reload failed after commit")
        return real_load()

    monkeypatch.setattr(store.store, "save_snapshot", save_and_mark)
    monkeypatch.setattr(store.store, "load_snapshot", load_or_fail)
    edited = client.post(
        f"/portal/draft/{draft_id}/edit",
        headers=traveler,
        data={**_portal_form_payload(), "traveler_name": "COMMITTED-TRAVELER"},
        follow_redirects=False,
    )
    assert edited.status_code == 303
    monkeypatch.setattr(store.store, "load_snapshot", real_load)
    monkeypatch.setattr(store.store, "save_snapshot", real_save)
    reloaded = PlannerProposalStore(state_path=state_path)
    try:
        persisted = reloaded.lookup_portal_draft(draft_id)
        assert persisted is not None
        assert persisted.answers["traveler_name"] == "COMMITTED-TRAVELER"
    finally:
        reloaded.close()
    store.close()


def test_draft_correction_denies_unauthorized_foreign_handoff_legacy_and_static_token(
    monkeypatch, tmp_path
) -> None:
    """After reload, foreign subjects, missing auth, view-only cookies, legacy and static tokens cannot edit."""
    _set_bootstrap_runtime_env(monkeypatch)
    state_path = tmp_path / "denials.sqlite3"
    store = PlannerProposalStore(state_path=state_path)
    client = TestClient(create_app(store))
    owner = _bootstrap_auth_header(
        subject="traveler-a", permissions=(Permission.VIEW, Permission.CREATE)
    )
    foreign = _bootstrap_auth_header(
        subject="traveler-b", permissions=(Permission.VIEW, Permission.CREATE)
    )
    view_only = _bootstrap_auth_header(subject="traveler-a", permissions=(Permission.VIEW,))
    manager = _bootstrap_auth_header(
        subject="manager", permissions=(Permission.VIEW, Permission.APPROVE)
    )

    # 1. Create owned ordinary draft -> submit -> request_changes.
    owned_create = client.post(
        "/portal/draft",
        data=_portal_form_payload(),
        headers=owner,
        follow_redirects=False,
    )
    assert owned_create.status_code == 303
    owned_handoff_cookies = dict(owned_create.cookies)
    assert owned_handoff_cookies
    draft_id = owned_create.headers["location"].rsplit("/", 1)[-1]
    assert client.post(f"/portal/review/{draft_id}/submit", headers=owner).status_code == 200
    owned_review = store.lookup_manager_review_for_draft(draft_id)
    assert owned_review is not None
    assert (
        client.post(
            f"/portal/manager/reviews/{owned_review.review_id}/decision",
            headers=manager,
            data={"action": "request_changes", "rationale": "Need updated dates."},
            follow_redirects=False,
        ).status_code
        == 303
    )

    # 2. Create legacy/ownerless draft (unauthenticated) -> submit -> request_changes,
    # and strip the "owner" key in SQLite to mirror pre-change legacy records.
    legacy_id, _ = _create_portal_draft(client, payload=_portal_form_payload())
    assert store.lookup_portal_draft(legacy_id).owner is None
    assert client.post(f"/portal/review/{legacy_id}/submit", headers=owner).status_code == 200
    legacy_review = store.lookup_manager_review_for_draft(legacy_id)
    assert legacy_review is not None
    assert (
        client.post(
            f"/portal/manager/reviews/{legacy_review.review_id}/decision",
            headers=manager,
            data={
                "action": "request_changes",
                "rationale": "Legacy draft changes requested.",
            },
            follow_redirects=False,
        ).status_code
        == 303
    )

    # Reload from SQLite before running all denial checks.
    store.close()
    with sqlite3.connect(state_path) as conn:
        raw_row = conn.execute(
            "SELECT payload_json FROM portal_records WHERE namespace = ? AND record_key = ?",
            ("portal_drafts_by_id", legacy_id),
        ).fetchone()
        assert raw_row is not None
        legacy_record = json.loads(raw_row[0])
        legacy_record.pop("owner", None)
        conn.execute(
            "UPDATE portal_records SET payload_json = ? WHERE namespace = ? AND record_key = ?",
            (json.dumps(legacy_record), "portal_drafts_by_id", legacy_id),
        )
        conn.commit()
    reloaded = PlannerProposalStore(state_path=state_path)
    restarted = TestClient(create_app(reloaded))

    # Confirm the legacy record and view-only handoff cookie can read their review pages
    # (and neither receives an edit link) before snapshotting state for denial assertions.
    legacy_page = restarted.get(f"/portal/review/{legacy_id}", headers=owner)
    assert legacy_page.status_code == 200
    assert f"/portal/draft/{legacy_id}/edit" not in legacy_page.text
    handoff_client = TestClient(create_app(reloaded))
    handoff_client.cookies.update(owned_handoff_cookies)
    handoff_review = handoff_client.get(f"/portal/review/{draft_id}")
    assert handoff_review.status_code == 200
    assert f"/portal/draft/{draft_id}/edit" not in handoff_review.text

    before_state = reloaded._serialize_state()
    before_persisted = reloaded.store.load_snapshot()
    before_owned_draft = reloaded.lookup_portal_draft(draft_id)
    before_owned_review = reloaded.lookup_manager_review_for_draft(draft_id)
    before_legacy_draft = reloaded.lookup_portal_draft(legacy_id)
    before_legacy_review = reloaded.lookup_manager_review_for_draft(legacy_id)
    assert before_owned_draft is not None and before_owned_review is not None
    assert before_legacy_draft is not None and before_legacy_review is not None
    edited_payload = {**_portal_form_payload(), "traveler_name": "UNAUTHORIZED-EDIT"}
    edit_url = f"/portal/draft/{draft_id}/edit"

    # Missing authentication (no bearer and no cookie).
    assert restarted.get(edit_url).status_code == 401
    assert restarted.post(edit_url, data=edited_payload).status_code == 401

    # Valid view-only handoff capability scoped to draft_id cannot edit.
    assert handoff_client.get(edit_url).status_code == 401
    assert handoff_client.post(edit_url, data=edited_payload).status_code == 401

    # View-only bearer for the same owner lacks CREATE.
    assert restarted.get(edit_url, headers=view_only).status_code == 403
    assert restarted.post(edit_url, headers=view_only, data=edited_payload).status_code == 403

    # Foreign subject with CREATE (even with identical traveler_name in payload).
    assert restarted.get(edit_url, headers=foreign).status_code == 404
    assert restarted.post(edit_url, headers=foreign, data=_portal_form_payload()).status_code == 404
    # Foreign subject also cannot resubmit the owned draft.
    assert restarted.post(f"/portal/review/{draft_id}/submit", headers=foreign).status_code == 404

    # Manager with APPROVE cannot edit the traveler's draft.
    assert restarted.get(edit_url, headers=manager).status_code == 403
    assert restarted.post(edit_url, headers=manager, data=edited_payload).status_code == 403

    # Legacy ownerless draft denies edit access without assigning ownership.
    assert restarted.get(f"/portal/draft/{legacy_id}/edit", headers=owner).status_code == 403
    assert (
        restarted.post(
            f"/portal/draft/{legacy_id}/edit", headers=owner, data=edited_payload
        ).status_code
        == 403
    )
    assert reloaded.lookup_portal_draft(legacy_id).owner is None

    # Shared static-token mode cannot establish individual ownership or edit drafts.
    _set_runtime_env(monkeypatch)
    assert (
        restarted.post(
            "/portal/draft", data=_portal_form_payload(), headers=AUTH_HEADER
        ).status_code
        == 403
    )
    assert restarted.get(edit_url, headers=AUTH_HEADER).status_code == 403
    assert restarted.post(edit_url, headers=AUTH_HEADER, data=edited_payload).status_code == 403

    assert reloaded._serialize_state() == before_state
    assert reloaded.store.load_snapshot() == before_persisted
    assert reloaded.lookup_portal_draft(draft_id) == before_owned_draft
    assert reloaded.lookup_manager_review_for_draft(draft_id) == before_owned_review
    assert reloaded.lookup_portal_draft(legacy_id) == before_legacy_draft
    assert reloaded.lookup_manager_review_for_draft(legacy_id) == before_legacy_review
    reloaded.close()


@pytest.mark.parametrize("namespace", ["provider", "issuer", "audience", "auth_mode"])
def test_draft_correction_rejects_foreign_identity_namespace_after_reload(
    monkeypatch, tmp_path, namespace: str
) -> None:
    """Reusing the same subject in a different provider, issuer, audience, or mode cannot edit."""
    state_path = tmp_path / f"namespace-{namespace}.sqlite3"
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(private_key.public_key()))
    jwk.update({"kid": "edit-ns-key", "alg": "RS256", "use": "sig"})
    monkeypatch.setattr(planner_auth, "_JWKS_CACHE", {})
    monkeypatch.setattr(planner_auth, "_fetch_jwks_document", lambda _url: {"keys": [jwk]})

    def oidc_headers(
        subject: str,
        *,
        issuer: str = "https://issuer.example/tenant-a",
        audience: str = "trip-planner",
    ) -> dict[str, str]:
        monkeypatch.setenv("TPP_BASE_URL", "http://127.0.0.1:8000")
        monkeypatch.setenv("TPP_AUTH_MODE", "oidc")
        monkeypatch.setenv("TPP_OIDC_PROVIDER", "google")
        monkeypatch.setenv("TPP_OIDC_ISSUER", issuer)
        monkeypatch.setenv("TPP_OIDC_AUDIENCE", audience)
        monkeypatch.setenv("TPP_OIDC_JWKS_URL", "https://issuer.example/jwks.json")
        monkeypatch.setenv("TPP_OIDC_ROLE_MAP", '{"manager": "approver"}')
        now = datetime.now(UTC)
        token = jwt.encode(
            {
                "sub": subject,
                "iss": issuer,
                "aud": audience,
                "exp": now + timedelta(minutes=5),
                "nbf": now - timedelta(seconds=5),
            },
            private_key,
            algorithm="RS256",
            headers={"kid": "edit-ns-key"},
        )
        return {"Authorization": f"Bearer {token}"}

    store = PlannerProposalStore(state_path=state_path)
    client = TestClient(create_app(store))
    if namespace == "provider":
        _set_bootstrap_runtime_env(monkeypatch, provider="google")
        owner_headers = _bootstrap_auth_header(
            subject="traveler-a",
            permissions=(Permission.VIEW, Permission.CREATE),
            provider="google",
        )
        manager_headers = _bootstrap_auth_header(
            subject="manager",
            permissions=(Permission.VIEW, Permission.APPROVE),
            provider="google",
        )
    else:
        owner_headers = oidc_headers("traveler-a")
        manager_headers = oidc_headers("manager")

    draft_id, _ = _create_portal_draft(client, headers=owner_headers)
    assert (
        client.post(f"/portal/review/{draft_id}/submit", headers=owner_headers).status_code == 200
    )
    review = store.lookup_manager_review_for_draft(draft_id)
    assert review is not None
    assert (
        client.post(
            f"/portal/manager/reviews/{review.review_id}/decision",
            headers=manager_headers,
            data={"action": "request_changes", "rationale": "Revise trip."},
            follow_redirects=False,
        ).status_code
        == 303
    )

    store.close()
    reloaded = PlannerProposalStore(state_path=state_path)
    restarted = TestClient(create_app(reloaded))
    assert restarted.get(f"/portal/draft/{draft_id}/edit", headers=owner_headers).status_code == 200
    before_state = reloaded._serialize_state()
    before_persisted = reloaded.store.load_snapshot()

    if namespace == "provider":
        _set_bootstrap_runtime_env(monkeypatch, provider="okta")
        foreign_headers = _bootstrap_auth_header(
            subject="traveler-a",
            permissions=(Permission.VIEW, Permission.CREATE),
            provider="okta",
        )
    elif namespace == "auth_mode":
        _set_bootstrap_runtime_env(monkeypatch, provider="google")
        foreign_headers = _bootstrap_auth_header(
            subject="traveler-a",
            permissions=(Permission.VIEW, Permission.CREATE),
            provider="google",
        )
    elif namespace == "issuer":
        foreign_headers = oidc_headers("traveler-a", issuer="https://issuer.example/tenant-b")
    else:
        foreign_headers = oidc_headers("traveler-a", audience="other-app")

    edit_url = f"/portal/draft/{draft_id}/edit"
    edited_payload = {**_portal_form_payload(), "traveler_name": "CROSS-NAMESPACE"}
    assert restarted.get(edit_url, headers=foreign_headers).status_code == 404
    assert restarted.post(edit_url, headers=foreign_headers, data=edited_payload).status_code == 404
    assert reloaded._serialize_state() == before_state
    assert reloaded.store.load_snapshot() == before_persisted
    reloaded.close()


@pytest.mark.parametrize("state", ["unsubmitted", "pending_manager_review", "approved", "rejected"])
def test_draft_correction_rejects_non_editable_review_states(
    monkeypatch, tmp_path, state: str
) -> None:
    """Edits are rejected without mutation outside CHANGES_REQUESTED."""
    _set_bootstrap_runtime_env(monkeypatch)
    store = PlannerProposalStore(state_path=tmp_path / f"state-{state}.sqlite3")
    client = TestClient(create_app(store))
    traveler = _bootstrap_auth_header(
        subject="traveler", permissions=(Permission.VIEW, Permission.CREATE)
    )
    manager = _bootstrap_auth_header(
        subject="manager", permissions=(Permission.VIEW, Permission.APPROVE)
    )
    draft_id, _ = _create_portal_draft(client, headers=traveler)
    if state != "unsubmitted":
        assert client.post(f"/portal/review/{draft_id}/submit", headers=traveler).status_code == 200
        review = store.lookup_manager_review_for_draft(draft_id)
        assert review is not None
        if state in {"approved", "rejected"}:
            action = "approve" if state == "approved" else "reject"
            assert (
                client.post(
                    f"/portal/manager/reviews/{review.review_id}/decision",
                    headers=manager,
                    data={"action": action, "rationale": f"Final {action} decision."},
                    follow_redirects=False,
                ).status_code
                == 303
            )

    _review_after_setup = store.lookup_manager_review_for_draft(draft_id)
    if state == "unsubmitted":
        assert _review_after_setup is None
    else:
        assert _review_after_setup is not None
        assert (
            _review_after_setup.status
            is {
                "pending_manager_review": http_service.ReviewStatus.PENDING_MANAGER_REVIEW,
                "approved": http_service.ReviewStatus.APPROVED,
                "rejected": http_service.ReviewStatus.REJECTED,
            }[state]
        )

    edit_url = f"/portal/draft/{draft_id}/edit"
    review_page = client.get(f"/portal/review/{draft_id}", headers=traveler)
    assert review_page.status_code == 200
    assert edit_url not in review_page.text
    before_state = store._serialize_state()
    before_persisted = store.store.load_snapshot()
    assert client.get(edit_url, headers=traveler).status_code == 409
    assert (
        client.post(
            edit_url,
            headers=traveler,
            data={**_portal_form_payload(), "traveler_name": "SHOULD-NOT-SAVE"},
        ).status_code
        == 409
    )
    assert store._serialize_state() == before_state
    assert store.store.load_snapshot() == before_persisted
    store.close()


@pytest.mark.parametrize("final_action", ["approve", "reject"])
def test_draft_correction_rejects_intervening_manager_decision_across_instances(
    monkeypatch, tmp_path, final_action: str
) -> None:
    """State validation and edit persistence run inside the serialized store operation."""
    _set_bootstrap_runtime_env(monkeypatch)
    state_path = tmp_path / f"intervening-{final_action}.sqlite3"
    store = PlannerProposalStore(state_path=state_path)
    peer_store = PlannerProposalStore(state_path=state_path)
    client = TestClient(create_app(store))
    peer_client = TestClient(create_app(peer_store))
    traveler = _bootstrap_auth_header(
        subject="traveler", permissions=(Permission.VIEW, Permission.CREATE)
    )
    manager = _bootstrap_auth_header(
        subject="manager", permissions=(Permission.VIEW, Permission.APPROVE)
    )
    draft_id, _ = _create_portal_draft(client, headers=traveler)
    assert client.post(f"/portal/review/{draft_id}/submit", headers=traveler).status_code == 200
    review = store.lookup_manager_review_for_draft(draft_id)
    assert review is not None
    assert (
        client.post(
            f"/portal/manager/reviews/{review.review_id}/decision",
            headers=manager,
            data={"action": "request_changes", "rationale": "Initial change request."},
            follow_redirects=False,
        ).status_code
        == 303
    )

    # Simulate an intervening manager decision committed by a peer instance after the
    # route's pre-validation check and right before the serialized update acquires its lock.
    original_update = store.update_portal_draft_for_changes_requested

    def decide_then_update(*args, **kwargs):
        intervening = peer_client.post(
            f"/portal/manager/reviews/{review.review_id}/decision",
            headers=manager,
            data={"action": final_action, "rationale": "Intervening final decision."},
            follow_redirects=False,
        )
        assert intervening.status_code == 303
        return original_update(*args, **kwargs)

    monkeypatch.setattr(store, "update_portal_draft_for_changes_requested", decide_then_update)

    response = client.post(
        f"/portal/draft/{draft_id}/edit",
        headers=traveler,
        data={**_portal_form_payload(), "traveler_name": "STALE-CORRECTION"},
        follow_redirects=False,
    )
    assert response.status_code == 409

    reloaded = PlannerProposalStore(state_path=state_path)
    try:
        persisted_draft = reloaded.lookup_portal_draft(draft_id)
        persisted_review = reloaded.lookup_manager_review(review.review_id)
        assert persisted_draft is not None
        assert persisted_draft.answers["traveler_name"] == "Alex Rivera"
        assert persisted_review is not None
        expected_status = (
            http_service.ReviewStatus.APPROVED
            if final_action == "approve"
            else http_service.ReviewStatus.REJECTED
        )
        assert persisted_review.status is expected_status
        assert persisted_review.trip_plan.approval_history[-1].justification == (
            "Intervening final decision."
        )
    finally:
        reloaded.close()
        peer_store.close()
        store.close()


@pytest.mark.parametrize("status", list(http_service.ReviewStatus))
def test_manager_review_refresh_only_after_changes_requested(status) -> None:
    store = PlannerProposalStore()
    before = _seed_manager_review(store, status=status)
    plan = before.trip_plan.model_copy(deep=True)
    plan.traveler_name = "UPDATED"
    snapshot = before.policy_snapshot.model_copy(deep=True)
    snapshot.versioning.policy_version = "resubmitted-v2"
    result = before.policy_result.model_copy(update={"policy_version": "resubmitted-v2"})
    refreshed = store.manager_reviews.create_or_get(
        draft_id=before.draft_id,
        trip_plan=plan,
        policy_snapshot=snapshot,
        policy_result=result,
    )
    if status is http_service.ReviewStatus.CHANGES_REQUESTED:
        assert refreshed.trip_plan.traveler_name == "UPDATED"
        assert refreshed.policy_snapshot == snapshot
        assert refreshed.policy_result == result
        assert refreshed.status is http_service.ReviewStatus.PENDING_MANAGER_REVIEW
        plan.traveler_name = "CALLER MUTATION"
        snapshot.versioning.policy_version = "caller mutation"
        result.policy_version = "caller mutation"
        assert store.lookup_manager_review(before.review_id) == refreshed
    else:
        assert refreshed == before


@pytest.mark.parametrize("decision", ["approve", "reject"])
@pytest.mark.parametrize("escalations", [1, 2], ids=["director", "board"])
@pytest.mark.parametrize("defer_escalation", [False, True], ids=["routed", "overdue"])
@pytest.mark.parametrize("exception_index", [0, 1], ids=["first-request", "second-request"])
@pytest.mark.parametrize("anyio_backend", ["asyncio"])
@pytest.mark.anyio
async def test_exception_decision_reauthorizes_concurrent_escalation(
    monkeypatch, tmp_path, decision, escalations, defer_escalation, exception_index
) -> None:
    """A stale read cannot authorize routing changed or made overdue by a peer."""
    _set_bootstrap_runtime_env(monkeypatch)
    _set_tier_entitlements(monkeypatch, {})
    state_path = tmp_path / "concurrent-escalation.sqlite3"
    store = PlannerProposalStore(state_path=state_path)
    peer = PlannerProposalStore(state_path=state_path)
    # Keep another pending request beside the target to detect index mix-ups.
    draft_id = store.save_portal_draft(_portal_form_payload()).draft_id
    for _ in range(2):
        store.create_exception_request(
            draft_id,
            http_service.ExceptionRequest(
                type=http_service.ExceptionType.ADVANCE_BOOKING,
                amount="250",
                justification="Documented business need for this routed exception tier. " * 2,
                requestor="traveler",
            ),
        )
    sibling_index = 1 - exception_index
    sibling = store.lookup_exception_request(draft_id, exception_index=sibling_index).model_dump(
        mode="json"
    )
    app = create_app(store)

    async def request_decision(headers):
        # Create and close each client on the loop making its request. The
        # manager thread and the entitled reviewer run on different loops.
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            return await client.post(
                f"/portal/admin/exceptions/{draft_id}/{exception_index}/decision?actor_role=approver",
                headers=headers,
                data={"decision": decision, "notes": "Tier authority check."},
                follow_redirects=False,
            )

    manager = _bootstrap_auth_header(subject="manager", permissions=(Permission.APPROVE,))
    read_complete, resume = threading.Event(), threading.Event()
    decide = store.decide_exception_request
    responses, errors = [], []
    committed_snapshots = []
    authorizations = []
    authorize = http_service.authorize_exception_tier
    initial_audits = store._serialize_state()["audit_events"]
    save_snapshot = store.store.save_snapshot

    def capture_snapshot(snapshot, *, replace=False):
        save_snapshot(snapshot, replace=replace)
        committed_snapshots.append(deepcopy(snapshot))

    monkeypatch.setattr(store.store, "save_snapshot", capture_snapshot)

    def authorize_live_target(auth_context, target, **kwargs):
        assert target is store.exception_requests_by_draft_id[draft_id][exception_index]
        authorizations.append((auth_context.subject, target.approval_level, store._operation_depth))
        return authorize(auth_context, target, **kwargs)

    monkeypatch.setattr(http_service, "authorize_exception_tier", authorize_live_target)

    def pause_before_decision(*args, **kwargs):
        # This hook runs outside the serialized method, at the old read/write gap.
        stale = store.lookup_exception_request(draft_id, exception_index=exception_index)
        assert stale.approval_level is ExceptionApprovalLevel.MANAGER
        assert (
            authorize(
                kwargs["auth_context"],
                stale,
                security=store.security,
                persist_audit=store.persist_audit_events,
                draft_id=draft_id,
                exception_index=exception_index,
            )
            is ExceptionApprovalLevel.MANAGER
        )
        read_complete.set()
        assert resume.wait(5), "concurrent escalation did not finish"
        return decide(*args, **kwargs)

    monkeypatch.setattr(store, "decide_exception_request", pause_before_decision)

    def manager_decision():
        try:
            responses.append(asyncio.run(request_decision(manager)))
        except Exception as exc:
            errors.append(exc)

    thread = threading.Thread(target=manager_decision)
    thread.start()
    try:
        assert read_complete.wait(5), "decision did not reach the read/write gap"
        peer.lookup_exception_request(draft_id, exception_index=exception_index)  # refresh the peer
        for step in range(escalations):
            pending = peer.exception_requests_by_draft_id[draft_id][exception_index]
            pending.requested_at = datetime.now(UTC) - timedelta(hours=49)
            if pending.escalated_at is not None:
                pending.escalated_at = pending.requested_at
            if defer_escalation and step == escalations - 1:
                # Persist the overdue clock without routing it. The deciding
                # store must apply this last escalation inside its own lock.
                peer._persist_state()
            else:
                peer.escalate_exception_requests(draft_id)
        required = (
            ExceptionApprovalLevel.DIRECTOR if escalations == 1 else ExceptionApprovalLevel.BOARD
        )
        persisted_level = (
            ExceptionApprovalLevel.MANAGER if escalations == 1 else ExceptionApprovalLevel.DIRECTOR
        )
        assert peer.exception_requests_by_draft_id[draft_id][exception_index].approval_level is (
            persisted_level if defer_escalation else required
        )
        resume.set()
        thread.join(5)
        assert not thread.is_alive() and not errors
        assert len(responses) == 1
        assert responses[0].status_code == 403, responses[0].text
        assert authorizations == [("manager", required, 1)]
        # Routing and the denial must commit together, without a separate save
        # for overdue escalation or an intermediate snapshot authorizing a manager.
        assert len(committed_snapshots) == 1
        committed = committed_snapshots[0]
        persisted = committed["exception_requests_by_draft_id"][draft_id][exception_index]
        assert persisted["approval_level"] == required.value
        assert persisted["status"] == ExceptionStatus.ESCALATED.value
        assert persisted["approval"] is None
        assert committed["exception_requests_by_draft_id"][draft_id][sibling_index] == sibling
        assert committed["audit_events"][: len(initial_audits)] == initial_audits
        assert [event["outcome"] for event in committed["audit_events"][len(initial_audits) :]] == [
            *(["escalated"] * escalations),
            "denied",
        ]
        # Inspect a fresh store before any listing can repair unpersisted routing
        # or audits. Its entire state must match the single committed snapshot.
        restarted = PlannerProposalStore(state_path=state_path)
        try:
            assert restarted._serialize_state() == committed
        finally:
            restarted.close()
        saved = peer.lookup_exception_request(draft_id, exception_index=exception_index)
        assert saved.approval_level is required
        assert saved.status is ExceptionStatus.ESCALATED
        assert saved.approval is None
        denials = [event for event in peer.list_audit_events() if event.outcome == "denied"]
        assert len(denials) == 1
        assert denials[0].actor == "manager"
        assert denials[0].metadata["required_level"] == required.value
        assert denials[0].metadata["exception_index"] == exception_index
        assert not any(
            event.outcome in {"approved", "rejected"} for event in peer.list_audit_events()
        )
        # A denied stale caller must release coordination so the live tier can
        # decide the same request, retaining the denial and escalation history.
        monkeypatch.setattr(store, "decide_exception_request", decide)
        _set_tier_entitlements(monkeypatch, {"reviewer": required.value})
        reviewer = _bootstrap_auth_header(subject="reviewer", permissions=(Permission.APPROVE,))
        assert (await request_decision(reviewer)).status_code == 303
        assert authorizations == [("manager", required, 1), ("reviewer", required, 1)]
        assert len(committed_snapshots) == 2
        finalized = committed_snapshots[-1]
        assert finalized["audit_events"][:-1] == committed["audit_events"]
        assert finalized["exception_requests_by_draft_id"][draft_id][sibling_index] == sibling
        final_audit = finalized["audit_events"][-1]
        assert final_audit["metadata"]["exception_index"] == exception_index
        assert final_audit["actor"] == "reviewer"
        assert final_audit["outcome"] == ("approved" if decision == "approve" else "rejected")
        saved = peer.lookup_exception_request(draft_id, exception_index=exception_index)
        assert saved.approval_level is required
        assert saved.escalated_at is not None
        assert saved.status is (
            ExceptionStatus.APPROVED if decision == "approve" else ExceptionStatus.REJECTED
        )
        if decision == "approve":
            assert saved.approval.approver_id == "reviewer"
            assert saved.approval.level is required
        else:
            assert saved.approval is None
        restarted = PlannerProposalStore(state_path=state_path)
        try:
            assert restarted._serialize_state() == finalized
        finally:
            restarted.close()
    finally:
        resume.set()
        thread.join(5)
        store.close()
        peer.close()


@pytest.mark.parametrize("decision", ["approve", "reject"])
def test_exception_escalation_before_authorization(monkeypatch, tmp_path, decision) -> None:
    """Overdue routing persists even when the old manager authority is denied."""
    _set_bootstrap_runtime_env(monkeypatch)
    state_path = tmp_path / "escalation.sqlite3"
    store = PlannerProposalStore(state_path=state_path)
    client = TestClient(create_app(store))
    draft_id, _ = _create_portal_draft(client)
    creator = _bootstrap_auth_header(subject="traveler", permissions=(Permission.CREATE,))
    _seed_tiered_exception(
        client, draft_id, creator, exception_type="advance_booking", amount="250"
    )
    raw = store.exception_requests_by_draft_id[draft_id][0]
    raw.requested_at = datetime.now(UTC) - timedelta(hours=49)
    generic = _bootstrap_auth_header(subject="manager", permissions=(Permission.APPROVE,))
    assert _decide_exception(client, draft_id, 0, generic, decision=decision).status_code == 403
    # Inspect raw and restarted state before any listing can refresh it.
    escalated = store.exception_requests_by_draft_id[draft_id][0]
    assert escalated.approval_level is ExceptionApprovalLevel.DIRECTOR
    assert escalated.status is ExceptionStatus.ESCALATED
    assert escalated.approval is None
    restored = PlannerProposalStore(state_path=state_path)
    persisted = restored.exception_requests_by_draft_id[draft_id][0]
    assert persisted.model_dump() == escalated.model_dump()
    denials = [event for event in store.list_audit_events() if event.outcome == "denied"]
    assert denials[-1].metadata["required_level"] == "director"

    _set_tier_entitlements(monkeypatch, {"director": "director"})
    director = _bootstrap_auth_header(subject="director", permissions=(Permission.APPROVE,))
    assert _decide_exception(client, draft_id, 0, director, decision=decision).status_code == 303
    finalized = store.exception_requests_by_draft_id[draft_id][0]
    assert finalized.status is (
        ExceptionStatus.APPROVED if decision == "approve" else ExceptionStatus.REJECTED
    )
    assert finalized.escalated_at == escalated.escalated_at
    if decision == "approve":
        assert finalized.approval.level is ExceptionApprovalLevel.DIRECTOR
        assert finalized.approval.approver_id == "director"


@pytest.mark.parametrize("surface", ["draft", "admin"])
def test_exception_listing_escalates_and_persists(monkeypatch, tmp_path, surface) -> None:
    """Review listings refresh all requests, preserve finals and honor the SLA anchor."""
    _set_bootstrap_runtime_env(monkeypatch)
    state_path = tmp_path / "listing.sqlite3"
    store = PlannerProposalStore(state_path=state_path)
    now = datetime.now(UTC)
    overdue = now - timedelta(hours=49)
    base = http_service.ExceptionRequest(
        type=http_service.ExceptionType.ADVANCE_BOOKING,
        amount="250",
        justification="Time-sensitive business travel requires an exception. " * 2,
        requestor="traveler",
        requested_at=overdue,
    )
    approved = base.model_copy(deep=True)
    approved.approve(approver_id="original")
    rejected = base.model_copy(deep=True)
    rejected.reject()
    store.exception_requests_by_draft_id["draft"] = [
        base,
        base.model_copy(update={"requested_at": now}),
        base.model_copy(
            update={
                "status": ExceptionStatus.ESCALATED,
                "approval_level": ExceptionApprovalLevel.DIRECTOR,
                "escalated_at": overdue,
            }
        ),
        base.model_copy(
            update={
                "status": ExceptionStatus.ESCALATED,
                "approval_level": ExceptionApprovalLevel.DIRECTOR,
                "escalated_at": now,
            }
        ),
        approved,
        rejected,
    ]
    if surface == "draft":
        displayed = store.list_exception_requests("draft")
    else:
        client = TestClient(create_app(store))
        admin = _bootstrap_auth_header(subject="admin", permissions=(Permission.CONFIGURE,))
        response = client.get("/portal/admin", headers=admin)
        assert response.status_code == 200
        assert "director" in response.text.lower()
        assert "board" in response.text.lower()
        displayed = [entry.request for entry in store.list_exception_entries()]
    assert sum(item.status is ExceptionStatus.ESCALATED for item in displayed) == 3
    persisted = PlannerProposalStore(state_path=state_path).exception_requests_by_draft_id["draft"]
    assert [item.approval_level for item in persisted] == [
        ExceptionApprovalLevel.DIRECTOR,
        ExceptionApprovalLevel.MANAGER,
        ExceptionApprovalLevel.BOARD,
        ExceptionApprovalLevel.DIRECTOR,
        ExceptionApprovalLevel.MANAGER,
        ExceptionApprovalLevel.MANAGER,
    ]
    assert persisted[-2].model_dump() == approved.model_dump()
    assert persisted[-1].model_dump() == rejected.model_dump()
    before = [item.model_dump() for item in persisted]
    assert [item.model_dump() for item in store.list_exception_requests("draft")] == before


@pytest.mark.parametrize("batch", [False, True])
def test_exception_escalation_persistence_failure_preserves_routing(monkeypatch, batch) -> None:
    store = PlannerProposalStore()
    request = http_service.ExceptionRequest(
        type=http_service.ExceptionType.ADVANCE_BOOKING,
        amount="250",
        justification="Time-sensitive business travel requires an exception. " * 2,
        requestor="traveler",
        requested_at=datetime.now(UTC) - timedelta(hours=49),
    )
    store.exception_requests_by_draft_id["draft"] = [request]
    before = request.model_dump()
    audit_before = list(store.security.audit_log.events)

    def fail_persistence():
        raise OSError("state storage unavailable")

    monkeypatch.setattr(store, "_persist_state", fail_persistence)
    with pytest.raises(OSError, match="state storage unavailable"):
        if batch:
            store.escalate_all_exception_requests()
        else:
            store.escalate_exception_requests("draft")
    assert store.exception_requests_by_draft_id["draft"][0].model_dump() == before
    assert store.security.audit_log.events == audit_before


def test_exception_escalation_records_audit_event(monkeypatch, tmp_path) -> None:
    _set_bootstrap_runtime_env(monkeypatch)
    store = PlannerProposalStore(state_path=tmp_path / "audit.sqlite3")
    request = http_service.ExceptionRequest(
        type=http_service.ExceptionType.ADVANCE_BOOKING,
        amount="250",
        justification="Time-sensitive business travel requires an exception. " * 2,
        requestor="traveler",
        requested_at=datetime.now(UTC) - timedelta(hours=49),
    )
    store.exception_requests_by_draft_id["draft"] = [request]
    store.escalate_exception_requests("draft")
    escalations = [
        event
        for event in store.list_audit_events()
        if event.event_type is AuditEventType.EXCEPTION and event.outcome == "escalated"
    ]
    assert len(escalations) == 1
    assert escalations[0].metadata == {
        "exception_index": 0,
        "previous_level": "manager",
        "approval_level": "director",
    }


@pytest.mark.parametrize("surface", ["draft", "admin"])
@pytest.mark.parametrize("failure", [OSError, sqlite3.OperationalError, RuntimeError])
def test_exception_listing_survives_persistence_failure(
    monkeypatch, tmp_path, surface, failure
) -> None:
    store = PlannerProposalStore(state_path=tmp_path / "rollback.sqlite3")
    request = http_service.ExceptionRequest(
        type=http_service.ExceptionType.ADVANCE_BOOKING,
        amount="250",
        justification="Time-sensitive business travel requires an exception. " * 2,
        requestor="traveler",
        requested_at=datetime.now(UTC) - timedelta(hours=49),
    )
    store.exception_requests_by_draft_id["draft"] = [request]
    store.exception_requests_by_draft_id["second"] = [request.model_copy(deep=True)]
    store.security.audit_log.record(
        event_type=AuditEventType.EXCEPTION,
        actor="traveler",
        subject="draft",
        outcome="created",
    )
    store._persist_state()
    before = store._serialize_state()
    request_before = request.model_dump()
    lists_before = dict(store.exception_requests_by_draft_id)

    def fail_persistence():
        raise failure("state storage unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(store, "_persist_state", fail_persistence)
        if surface == "draft":
            listed = store.list_exception_requests("draft")
        else:
            listed = [entry.request for entry in store.list_exception_entries()]
        assert all(item.model_dump() == request_before for item in listed)
        assert len(listed) == (1 if surface == "draft" else 2)
    assert store._serialize_state() == before
    assert all(
        store.exception_requests_by_draft_id[key] is value for key, value in lists_before.items()
    )
    # A later unrelated save must not persist audit events for reverted escalation.
    store._persist_state()
    reloaded = PlannerProposalStore(state_path=store.state_path)
    assert reloaded._serialize_state() == before


@pytest.mark.parametrize("surface", ["draft", "admin"])
def test_exception_listing_does_not_hide_escalation_errors(monkeypatch, surface) -> None:
    store = PlannerProposalStore()

    def fail_escalation(*_args):
        raise ValueError("invalid escalation state")

    method = (
        "escalate_exception_requests" if surface == "draft" else "escalate_all_exception_requests"
    )
    monkeypatch.setattr(store, method, fail_escalation)
    with pytest.raises(ValueError, match="invalid escalation state"):
        if surface == "draft":
            store.list_exception_requests("draft")
        else:
            store.list_exception_entries()


@pytest.mark.parametrize(
    ("planner_ready", "handoff_ready", "expected_status"),
    [
        (True, True, "Ready to accept requests"),
        (False, True, "Sign-in is not fully set up"),
        (True, False, "Sign-in is not fully set up"),
    ],
)
def test_portal_landing_speaks_to_travellers_and_approvers(
    monkeypatch, planner_ready: bool, handoff_ready: bool, expected_status: str
) -> None:
    """Issue 1589: the landing page addressed the repo's developers ("without fixture
    gymnastics", "canonical readiness", "real travel-plan seams"), and its headline was
    capped at 10ch, one word per line at 1024px."""

    import re

    if planner_ready:
        _set_runtime_env(monkeypatch)
    else:
        monkeypatch.delenv("TPP_BASE_URL", raising=False)
        monkeypatch.delenv("TPP_AUTH_MODE", raising=False)
        monkeypatch.delenv("TPP_OIDC_PROVIDER", raising=False)
    if handoff_ready:
        monkeypatch.setenv("TPP_HANDOFF_SIGNING_SECRET", "test-handoff-signing-secret")
    else:
        monkeypatch.delenv("TPP_HANDOFF_SIGNING_SECRET", raising=False)

    home = TestClient(create_app()).get("/portal").text
    hero = home[home.index('data-testid="portal-hero"') :]
    hero = hero[: hero.index("</section>")]

    for developer_word in ("fixture", "seams", "canonical", "repo"):
        assert developer_word not in hero.lower(), developer_word
    assert "Submit a travel request" in hero
    assert "Review requests waiting for you" in hero
    assert 'href="/portal/manager/reviews"' not in hero
    assert "sign-in required" in hero
    assert expected_status in home
    heading_rule = re.search(r"h1 \{[^}]*\}", home, re.S)
    assert heading_rule is not None
    width = re.search(r"max-width:\s*(\d+)ch", heading_rule.group(0))
    assert width is None or int(width.group(1)) >= 20, heading_rule.group(0)


@contextmanager
def _uds_http_service(log_path: Path, env: dict[str, str]) -> Iterator[httpx.Client]:
    """Run the production app in one owned process, with HTTP only over a short UDS."""
    # macOS sockaddr_un paths are short; pytest's nested tmp_path can exceed the limit.
    with tempfile.TemporaryDirectory(prefix="tpp-", dir="/tmp") as socket_dir:
        socket_path = Path(socket_dir) / "http.sock"
        with log_path.open("wb") as output:
            process = subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    "uvicorn",
                    "travel_plan_permission.http_service:create_app",
                    "--factory",
                    "--uds",
                    str(socket_path),
                    "--loop",
                    "asyncio",
                    "--http",
                    "h11",
                    "--timeout-graceful-shutdown",
                    "3",
                ],
                cwd=Path(__file__).resolve().parents[2],
                env=env,
                stdout=output,
                stderr=subprocess.STDOUT,
            )
            try:
                with httpx.Client(
                    transport=httpx.HTTPTransport(uds=str(socket_path)),
                    base_url="http://tpp.test",
                    timeout=httpx.Timeout(1, read=10),
                    follow_redirects=False,
                    trust_env=False,
                ) as client:
                    deadline = time.monotonic() + 15
                    last_error = "socket not ready"
                    while time.monotonic() < deadline:
                        assert process.poll() is None, "Uvicorn exited before readiness"
                        try:
                            ready = client.get("/readyz", timeout=1)
                            if ready.status_code == 200:
                                break
                            last_error = f"{ready.status_code}: {ready.text}"
                        except httpx.TransportError as exc:
                            last_error = repr(exc)
                        time.sleep(0.05)
                    else:
                        pytest.fail(f"Uvicorn readiness timed out: {last_error}")
                    print(f"UDS service ready: pid={process.pid}, socket={socket_path}")
                    yield client
            except BaseException as exc:
                exc.add_note(f"Uvicorn diagnostics ({log_path}):\n{log_path.read_text()}")
                raise
            finally:
                # Never signal a process group, a discovered PID, or another run's socket.
                if process.poll() is None:
                    process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=5)
                socket_path.unlink(missing_ok=True)
                assert process.returncode is not None
                assert not socket_path.exists()
                print(f"UDS service reaped: pid={process.pid}, returncode={process.returncode}")


@pytest.mark.parametrize("with_exception", [False, True], ids=["no-exception", "exception"])
@pytest.mark.parametrize(
    ("action", "trip_status", "submission_status", "terminal", "decision"),
    [
        ("approve", "approved", "succeeded", True, "approved"),
        ("reject", "rejected", "failed", True, "rejected"),
        ("request_changes", "submitted", "pending", False, "flagged"),
    ],
)
def test_manager_decision_http_process_restart(
    tmp_path, action, trip_status, submission_status, terminal, decision, with_exception
) -> None:
    """Real serialized/authenticated HTTP survives two separate Uvicorn lifetimes."""
    # No inherited TPP settings, proxy, credentials, or OIDC discovery/provider calls.
    env = {
        "PATH": os.defpath,
        "PYTHONPATH": str(Path(__file__).resolve().parents[2] / "src"),
        "TPP_BASE_URL": "http://tpp.test",
        "TPP_OIDC_PROVIDER": "google",
        "TPP_AUTH_MODE": "bootstrap-token",
        "TPP_BOOTSTRAP_SIGNING_SECRET": "bootstrap-secret-123",
        "TPP_HANDOFF_SIGNING_SECRET": "test-handoff-signing-secret",
        "TPP_PORTAL_STATE_PATH": str(tmp_path / "restart.sqlite3"),
        "TPP_AUDIT_STATE_PATH": str(tmp_path / "audit.sqlite3"),
    }
    owner = _bootstrap_auth_header(
        subject="restart-traveler", permissions=(Permission.VIEW, Permission.CREATE)
    )
    manager = _bootstrap_auth_header(
        subject="restart-manager", permissions=(Permission.VIEW, Permission.APPROVE)
    )
    foreign = _bootstrap_auth_header(subject="foreign-traveler", permissions=(Permission.VIEW,))
    base = "/api/planner/portal-handoffs"
    receipt_url = f"{base}/restart-handoff?snapshot_version=restart-v1"
    rationale = f"Synthetic manager {action} justification"

    def get_json(client, url):
        response = client.get(url, headers=owner)
        assert response.status_code == 200, response.text
        return response.json()

    def assert_readback(client):
        receipt = get_json(client, receipt_url)
        assert receipt["state"] == "decision_recorded"
        assert (
            receipt["decision"]
            == {
                "approve": "approved",
                "reject": "rejected",
                "request_changes": "changes_requested",
            }[action]
        )
        assert receipt["execution_id"] == execution
        assert receipt["draft_id"] == draft_id
        assert receipt["review_id"] == pending["review_id"]
        assert receipt["snapshot_sha256"] == prepared["snapshot_sha256"]
        assert receipt["snapshot_version"] == "restart-v1"
        status = get_json(client, status_url)
        assert status["submission_status"] == submission_status, "authoritative manager status"
        assert status["execution_status"]["terminal"] is terminal
        assert status["proposal_status"]["status"] == trip_status
        history = status["proposal_status"]["approval_history"]
        assert len(history) == 1, "authoritative manager history survives HTTP restart"
        assert history[0]["outcome"] == decision
        assert history[0]["approver_id"] == "restart-manager"
        assert history[0]["level"] == "manager"
        assert history[0]["justification"] == rationale
        assert history[0]["new_status"] == trip_status
        evaluation = get_json(client, evaluation_url)
        assert evaluation["outcome"] == (
            "exception_required"
            if with_exception
            else "non_compliant" if action == "reject" else evaluation_before["outcome"]
        )
        assert evaluation["exception_requirements"] == evaluation_before["exception_requirements"]
        assert evaluation["policy_result"] == evaluation_before["policy_result"]
        assert evaluation["policy_result"]["policy_version"]
        for key in (
            "trip_id",
            "proposal_id",
            "proposal_version",
            "execution_id",
            "correlation_id",
        ):
            assert evaluation[key] == evaluation_before[key], key
        assert status["proposal_status"]["proposal_id"] == evaluation["proposal_id"]
        for url in (receipt_url, status_url, evaluation_url):
            assert client.get(url, headers=foreign).status_code == 404, url
            assert client.get(url).status_code == 401, url
        # Exclude only read-time clocks, retaining all decision times and metadata.
        assert status["execution_status"].pop("updated_at") == status["received_at"]
        if not terminal:
            retry = status["retry"]
            assert retry["retryable"] is True
            assert datetime.fromisoformat(retry.pop("next_retry_at")) - datetime.fromisoformat(
                status["received_at"]
            ) == timedelta(seconds=retry["backoff_seconds"])
        else:
            assert status["retry"] is None
        return (
            {k: v for k, v in receipt.items() if k != "observed_at"},
            {k: v for k, v in status.items() if k != "received_at"},
            {k: v for k, v in evaluation.items() if k != "generated_at"},
        )

    with _uds_http_service(tmp_path / "first-uvicorn.log", env) as client:
        response = client.post(
            base,
            headers=owner,
            json={
                "handoff_id": "restart-handoff",
                "snapshot_version": "restart-v1",
                "answers": _portal_form_payload(),
            },
        )
        assert response.status_code == 200, response.text
        prepared = response.json()
        assert prepared["state"] == "prepared"
        draft_id = prepared["draft_id"]
        if with_exception:
            created = client.post(
                f"/portal/review/{draft_id}/exceptions",
                headers=owner,
                data={
                    "exception_type": "advance_booking",
                    "amount": "250",
                    "justification": "Synthetic documented business need for an exception. " * 2,
                    "supporting_doc": "docs/exception-policy.md",
                },
            )
            assert created.status_code == 303, created.text
        submitted = client.post(f"/portal/review/{draft_id}/submit", headers=owner)
        assert submitted.status_code == 200, submitted.text
        pending = get_json(client, receipt_url)
        assert pending["state"] == "pending_review"
        execution = pending["execution_id"]
        evaluation_url = f"/api/planner/executions/{execution}/evaluation-result"
        evaluation_before = get_json(client, evaluation_url)
        assert [r["status"] for r in evaluation_before["exception_requirements"]] == (
            ["pending"] if with_exception else []
        )
        if with_exception:
            requirement = evaluation_before["exception_requirements"][0]
            assert requirement["type"] == "advance_booking"
            assert requirement["approval_level"] == "manager"
        status_url = evaluation_before["status_endpoint"].removeprefix("GET ")
        assert get_json(client, status_url)["proposal_status"]["approval_history"] == []
        decided = client.post(
            f"/portal/manager/reviews/{pending['review_id']}/decision",
            headers=manager,
            data={"action": action, "rationale": rationale},
        )
        assert decided.status_code == 303, decided.text
        recorded = assert_readback(client)

    assert (tmp_path / "restart.sqlite3").is_file()
    # The first process has been stopped and waited for before launching the second.
    with _uds_http_service(tmp_path / "second-uvicorn.log", env) as restarted:
        assert assert_readback(restarted) == recorded


def test_issues_txt_orchestration_ci_tasks_match_workflow() -> None:
    repo_root = Path(__file__).resolve().parents[2]
    ci_workflow_path = repo_root / ".github" / "workflows" / "ci.yml"
    issues_txt_path = repo_root / "Issues.txt"

    ci_raw = ci_workflow_path.read_text(encoding="utf-8")
    ci_lines = ci_raw.splitlines()
    assert len(ci_lines) >= 88
    assert ci_lines[61].startswith("  orchestration:")

    workflow = yaml.safe_load(ci_raw)
    jobs = workflow.get("jobs", {})
    assert "orchestration" in jobs, "Expected 'orchestration' job in .github/workflows/ci.yml"

    orchestration_steps = jobs["orchestration"].get("steps", [])
    installs_orchestration_extra = any(
        isinstance(step, dict)
        and isinstance(step.get("run"), str)
        and re.search(r"\.\[[^\]]*\borchestration\b[^\]]*\]", step["run"]) is not None
        for step in orchestration_steps
    )
    assert (
        installs_orchestration_extra
    ), "Expected 'orchestration' job in .github/workflows/ci.yml to install .[orchestration]"

    lines = issues_txt_path.read_text(encoding="utf-8").splitlines()
    orchestration_task_window = "\n".join(lines[111:114])
    assert "(needs-human)" not in orchestration_task_window

    for line_no in (112, 114):
        line = lines[line_no - 1]
        assert line.startswith("- [x] "), (
            f"Issues.txt line {line_no} must be marked [x] when ci.yml defines the "
            f"orchestration job: {line!r}"
        )
        assert "(needs-human)" not in line
        assert "orchestration" in line
        assert ".github/workflows/ci.yml:62-88" in line

    issue3_start = next(idx for idx, line in enumerate(lines) if line.startswith("Issue 3 — CI:"))
    issue4_start = next(idx for idx, line in enumerate(lines) if line.startswith("Issue 4 —"))
    issue3_lines = lines[issue3_start:issue4_start]
    orchestration_checkbox_lines = [
        line
        for line in issue3_lines
        if line.startswith(("- [ ]", "- [x]"))
        and (".[orchestration]" in line or ".github/workflows/ci.yml" in line)
    ]
    assert len(orchestration_checkbox_lines) >= 2
    for line in orchestration_checkbox_lines:
        assert line.startswith(
            "- [x] "
        ), f"Unchecked orchestration CI task in Issues.txt Issue 3: {line!r}"
        assert "(needs-human)" not in line
        assert ".github/workflows/ci.yml:62-88" in line

    implementation_notes_window = "\n".join(lines[129:132])
    assert ".github/workflows/*" not in implementation_notes_window
    assert ".github/workflows/ci.yml" in implementation_notes_window
    assert "orchestration" in implementation_notes_window


def test_hotel_nights_vs_trip_span_surfaces_notice(monkeypatch) -> None:
    _set_runtime_env(monkeypatch)
    store = PlannerProposalStore()
    client = TestClient(create_app(store))

    depart_date = date.today() + timedelta(days=21)
    return_date = depart_date + timedelta(days=3)

    def _draft_payload(
        nights: str | None,
        *,
        nightly_rate: str | None = "189.00",
    ) -> dict[str, str]:
        payload = _portal_form_payload()
        payload.update(
            {
                "depart_date": depart_date.isoformat(),
                "return_date": return_date.isoformat(),
            }
        )
        if nights is None:
            payload.pop("hotel.nights", None)
        else:
            payload["hotel.nights"] = nights
        if nightly_rate is None:
            payload.pop("hotel.nightly_rate", None)
        else:
            payload["hotel.nightly_rate"] = nightly_rate
        return payload

    def _review_state_for(draft_id: str) -> http_service.PortalReviewState:
        draft = store.lookup_portal_draft(draft_id)
        assert draft is not None
        return http_service.portal_review_state_for_persisted_draft(
            draft,
            store,
            required_fields=http_service._PORTAL_REQUIRED_FIELDS,
            canonical_payload_builder=http_service._canonical_payload_from_answers,
            generate_artifacts=False,
        )

    form_response = client.get("/portal/draft/new", headers=AUTH_HEADER)
    assert form_response.status_code == 200
    assert 'name="hotel.nights"' in form_response.text
    assert "workbook uses trip date span" in form_response.text

    # Mismatch cases: 2 nights < 3-night span, and 5 nights > 3-night span.
    for entered_nights, expected_entered_total in (("2", "$378.00"), ("5", "$945.00")):
        draft_id, _location = _create_portal_draft(client, payload=_draft_payload(entered_nights))
        review_response = _get_portal_review(client, draft_id)
        assert review_response.status_code == 200
        assert 'data-notice="lodging-nights-mismatch"' in review_response.text
        assert "Workbook lodging-nights mismatch" in review_response.text
        assert "3 nights" in review_response.text
        assert f"{entered_nights} nights" in review_response.text
        assert "$567.00" in review_response.text
        assert expected_entered_total in review_response.text
        assert "BUD-001" in review_response.text

        review_state = _review_state_for(draft_id)
        assert review_state.trip_plan is not None
        expected_lodging = Decimal("189.00") * Decimal(entered_nights)
        assert (
            review_state.trip_plan.expense_breakdown[http_service.ExpenseCategory.LODGING]
            == expected_lodging
        )
        assert "BUD-001" not in review_state.policy_blocking_codes

        itinerary = client.get(
            f"/portal/review/{draft_id}/artifacts/itinerary",
            headers=AUTH_HEADER,
        )
        assert itinerary.status_code == 200
        workbook = load_workbook(io.BytesIO(itinerary.content), data_only=False)
        try:
            sheet = workbook["Itinerary Form"]
            assert sheet["O36"].value == "=+$M$8-$M$7"
            assert sheet["O39"].value == "=K36*O36"
            assert sheet["K36"].value == 189.0
        finally:
            workbook.close()

    # Singular night formatting: 1 night != 3-night span uses singular "1 night".
    singular_draft_id, _location = _create_portal_draft(client, payload=_draft_payload("1"))
    singular_review = _get_portal_review(client, singular_draft_id)
    assert singular_review.status_code == 200
    singular_state = _review_state_for(singular_draft_id)
    assert singular_state.lodging_nights_notice is not None
    assert "1 night (" in singular_state.lodging_nights_notice
    assert "1 nights" not in singular_state.lodging_nights_notice
    assert "$189.00" in singular_state.lodging_nights_notice
    assert "$567.00" in singular_state.lodging_nights_notice
    assert singular_state.lodging_nights_notice in singular_review.text

    # BUD-001 alignment across the $2,500 lodging category cap:
    # entered nights > cap triggers BUD-001 even when the 3-night workbook total is under cap,
    # and entered nights <= cap passes BUD-001 while warning that the workbook exceeds cap.
    over_cap_draft_id, _location = _create_portal_draft(
        client,
        payload=_draft_payload("4", nightly_rate="700.00"),
    )
    over_cap_review = _get_portal_review(client, over_cap_draft_id)
    assert over_cap_review.status_code == 200
    over_cap_state = _review_state_for(over_cap_draft_id)
    assert over_cap_state.trip_plan is not None
    assert over_cap_state.trip_plan.expense_breakdown[
        http_service.ExpenseCategory.LODGING
    ] == Decimal("2800.00")
    assert "BUD-001" in over_cap_state.policy_blocking_codes
    assert over_cap_state.lodging_nights_notice is not None
    assert "$2,100.00" in over_cap_state.lodging_nights_notice
    assert "$2,800.00" in over_cap_state.lodging_nights_notice
    assert over_cap_state.lodging_nights_notice in over_cap_review.text

    under_cap_draft_id, _location = _create_portal_draft(
        client,
        payload=_draft_payload("2", nightly_rate="1000.00"),
    )
    under_cap_review = _get_portal_review(client, under_cap_draft_id)
    assert under_cap_review.status_code == 200
    under_cap_state = _review_state_for(under_cap_draft_id)
    assert under_cap_state.trip_plan is not None
    assert under_cap_state.trip_plan.expense_breakdown[
        http_service.ExpenseCategory.LODGING
    ] == Decimal("2000.00")
    assert "BUD-001" not in under_cap_state.policy_blocking_codes
    assert under_cap_state.lodging_nights_notice is not None
    assert "$3,000.00" in under_cap_state.lodging_nights_notice
    assert "$2,000.00" in under_cap_state.lodging_nights_notice
    assert under_cap_state.lodging_nights_notice in under_cap_review.text

    # Mismatch case without a nightly rate: exercises the rate-omitted notice branch.
    no_rate_draft_id, _location = _create_portal_draft(
        client,
        payload=_draft_payload("2", nightly_rate=None),
    )
    no_rate_review = _get_portal_review(client, no_rate_draft_id)
    assert no_rate_review.status_code == 200
    assert 'data-notice="lodging-nights-mismatch"' in no_rate_review.text
    assert "Workbook lodging-nights mismatch" in no_rate_review.text
    no_rate_state = _review_state_for(no_rate_draft_id)
    assert no_rate_state.canonical_plan is not None
    assert no_rate_state.canonical_plan.hotel is not None
    assert no_rate_state.canonical_plan.hotel.nightly_rate is None
    assert no_rate_state.lodging_nights_notice is not None
    assert "2 nights" in no_rate_state.lodging_nights_notice
    assert "3 nights" in no_rate_state.lodging_nights_notice
    assert "return_date - depart_date" in no_rate_state.lodging_nights_notice
    assert "If a nightly rate is added" in no_rate_state.lodging_nights_notice
    assert "$" not in no_rate_state.lodging_nights_notice
    assert no_rate_state.lodging_nights_notice in no_rate_review.text

    # Omitted hotel.nights emits no mismatch notice.
    omitted_nights_draft_id, _location = _create_portal_draft(
        client,
        payload=_draft_payload(None),
    )
    omitted_nights_review = _get_portal_review(client, omitted_nights_draft_id)
    assert omitted_nights_review.status_code == 200
    assert 'data-notice="lodging-nights-mismatch"' not in omitted_nights_review.text
    assert _review_state_for(omitted_nights_draft_id).lodging_nights_notice is None

    # Matching case: 3 nights == 3-night span emits no mismatch notice.
    matching_draft_id, _location = _create_portal_draft(client, payload=_draft_payload("3"))
    matching_review = _get_portal_review(client, matching_draft_id)
    assert matching_review.status_code == 200
    assert 'data-notice="lodging-nights-mismatch"' not in matching_review.text
    assert "mismatch" not in matching_review.text.lower()
    assert _review_state_for(matching_draft_id).lodging_nights_notice is None


@pytest.mark.parametrize("bad_amount", ["Infinity", "-Infinity", "NaN", "1e30"])
@pytest.mark.parametrize(
    "fare_field",
    [
        "flight_pref_outbound.roundtrip_cost",
        "selected_fare",
        "lowest_cost_roundtrip",
        "lowest_fare",
    ],
)
def test_non_finite_or_overflow_fare_returns_validation_feedback(
    monkeypatch, fare_field: str, bad_amount: str
) -> None:
    """Non-finite and unquantizable fares must return 400 feedback, not raise."""
    _set_runtime_env(monkeypatch)
    store = PlannerProposalStore()
    client = TestClient(create_app(store))
    payload = _portal_form_payload()
    payload[fare_field] = bad_amount

    response = client.post("/portal/draft", data=payload)

    assert response.status_code == 400
    assert 'data-template="validation-feedback"' in response.text
    assert f"Invalid fare value for {fare_field}." in response.text
    assert store.portal_drafts_by_id == {}


@pytest.mark.parametrize(
    ("itinerary_field", "policy_field", "valid_value"),
    [
        ("lowest_cost_roundtrip", "lowest_fare", "430.00"),
        ("flight_pref_outbound.roundtrip_cost", "selected_fare", "455.25"),
    ],
)
@pytest.mark.parametrize("invalid_side", ["itinerary", "policy"])
def test_mixed_invalid_and_valid_fare_pair_is_rejected_without_saving(
    monkeypatch, itinerary_field: str, policy_field: str, valid_value: str, invalid_side: str
) -> None:
    """An invalid fare must not be silently overwritten by its valid counterpart."""
    _set_runtime_env(monkeypatch)
    store = PlannerProposalStore()
    client = TestClient(create_app(store))
    payload = _portal_form_payload()
    invalid_field = itinerary_field if invalid_side == "itinerary" else policy_field
    valid_field = policy_field if invalid_side == "itinerary" else itinerary_field
    payload[invalid_field] = "invalid"
    payload[valid_field] = valid_value

    response = client.post("/portal/draft", data=payload)

    assert response.status_code == 400
    assert 'data-template="validation-feedback"' in response.text
    assert f"Invalid fare value for {invalid_field}." in response.text
    assert store.portal_drafts_by_id == {}


def test_ordinary_fare_values_still_save_draft(monkeypatch) -> None:
    _set_runtime_env(monkeypatch)
    store = PlannerProposalStore()
    client = TestClient(create_app(store))

    response = client.post("/portal/draft", data=_portal_form_payload(), follow_redirects=False)

    assert response.status_code == 303
    assert len(store.portal_drafts_by_id) == 1


def _manager_review_security_events(
    events: list[http_service.AuditLogEvent],
    *,
    review_id: str,
) -> list[http_service.AuditLogEvent]:
    return [
        event
        for event in events
        if event.subject == review_id and event.event_type == AuditEventType.REVIEW
    ]


def _seed_pending_manager_review_for_snapshots(
    store: PlannerProposalStore,
    *,
    review_id: str = "snap-review",
    draft_id: str = "snap-draft",
    trip_id: str = "TRIP-SNAP",
    trip_plan: TripPlan | None = None,
) -> http_service.ReviewRequest:
    if trip_plan is None:
        return _seed_manager_review(
            store,
            review_id=review_id,
            draft_id=draft_id,
            trip_id=trip_id,
            status=http_service.ReviewStatus.PENDING_MANAGER_REVIEW,
        )
    snapshot = http_service.get_policy_snapshot(trip_plan)
    result = http_service.check_trip_plan(trip_plan)
    timestamp = datetime.now(UTC)
    review = http_service.ReviewRequest(
        review_id=review_id,
        draft_id=draft_id,
        trip_plan=trip_plan,
        policy_snapshot=snapshot,
        policy_result=result,
        status=http_service.ReviewStatus.PENDING_MANAGER_REVIEW,
        submitted_at=timestamp,
        updated_at=timestamp,
        history=(),
    )
    store.manager_reviews.reviews_by_id[review_id] = review
    store.manager_reviews.review_ids_by_draft_id[draft_id] = review_id
    return review


def _assert_verifiable_manager_snapshot_entry(
    snapshot_store: object,
    trip_id: str,
    *,
    expected_outcome: ApprovalOutcome,
    expected_plan: TripPlan | None = None,
    reference_date: date | None = None,
) -> None:
    from travel_plan_permission.exception_waivers import apply_exception_waivers
    from travel_plan_permission.snapshots import ValidationSnapshotStore, policy_version_hash
    from travel_plan_permission.validation import PolicyValidator

    assert isinstance(snapshot_store, ValidationSnapshotStore)
    entries = snapshot_store.load_trip_snapshots(trip_id)
    assert len(entries) == 1
    entry = entries[0]
    history = entry.input_data.get("approval_history", [])
    assert history[-1]["outcome"] == expected_outcome.value

    validator = PolicyValidator.from_runtime_config()
    assert entry.policy_version == policy_version_hash(validator)
    plan_at_capture = TripPlan.model_validate(entry.input_data)
    if expected_plan is not None:
        assert plan_at_capture == expected_plan.model_copy(
            update={"validation_results": entry.results}
        )
    expected_results = apply_exception_waivers(
        plan_at_capture,
        validator,
        validator.validate_plan(plan_at_capture, reference_date=reference_date),
    )
    assert entry.results == expected_results

    rechecked_results, comparison = snapshot_store.recheck(
        entry, validator, reference_date=reference_date
    )
    assert comparison.has_differences() is False
    assert rechecked_results == entry.results
    assert entry.snapshot_hash is not None
    assert entry.chain_hash is not None


@pytest.mark.parametrize(
    ("action", "expected_outcome"),
    [
        (http_service.ReviewAction.APPROVE, ApprovalOutcome.APPROVED),
        (http_service.ReviewAction.REJECT, ApprovalOutcome.REJECTED),
        (http_service.ReviewAction.REQUEST_CHANGES, ApprovalOutcome.FLAGGED),
    ],
)
@pytest.mark.parametrize("anyio_backend", ["asyncio"])
@pytest.mark.anyio
async def test_manager_decision_captures_validation_snapshot(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    action: http_service.ReviewAction,
    expected_outcome: ApprovalOutcome,
) -> None:
    from travel_plan_permission.snapshots import SNAPSHOT_DIR_ENV_VAR, ValidationSnapshotStore

    _set_bootstrap_runtime_env(monkeypatch)
    snapshot_dir = tmp_path / "snapshots"
    state_path = tmp_path / "portal-state.sqlite3"
    monkeypatch.setenv(SNAPSHOT_DIR_ENV_VAR, str(snapshot_dir))
    store = PlannerProposalStore(state_path=state_path)
    review = _seed_pending_manager_review_for_snapshots(store)
    store._persist_state()

    rationale = "Manager decision captured for validation snapshot test."
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app(store)), base_url="http://testserver"
    ) as client:
        response = await client.post(
            f"/portal/manager/reviews/{review.review_id}/decision",
            headers=_bootstrap_auth_header(
                subject="manager-17", permissions=(Permission.VIEW, Permission.APPROVE)
            ),
            data={"action": action.value, "rationale": rationale},
            follow_redirects=False,
        )
    assert response.status_code == 303
    committed = store.lookup_manager_review(review.review_id)
    assert committed is not None
    assert committed.history[-1].event_type == action.value
    assert committed.trip_plan.approval_history[-1].approver_id == "manager-17"
    assert committed.trip_plan.approval_history[-1].justification == rationale

    snapshot_store = ValidationSnapshotStore(snapshot_dir)
    _assert_verifiable_manager_snapshot_entry(
        snapshot_store,
        review.trip_plan.trip_id,
        expected_outcome=expected_outcome,
        expected_plan=committed.trip_plan,
    )


def test_manager_decision_exception_history_fixture_verifiable_under_10kb_cap(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import travel_plan_permission.validation as validation_module
    from travel_plan_permission.snapshots import SNAPSHOT_DIR_ENV_VAR, ValidationSnapshotStore

    evaluation_date = date(2026, 1, 15)

    class FixedDate(date):
        @classmethod
        def today(cls) -> FixedDate:
            return cls(evaluation_date.year, evaluation_date.month, evaluation_date.day)

    monkeypatch.setattr(validation_module, "date", FixedDate)

    snapshot_dir = tmp_path / "snapshots"
    state_path = tmp_path / "portal-state.sqlite3"
    monkeypatch.setenv(SNAPSHOT_DIR_ENV_VAR, str(snapshot_dir))
    store = PlannerProposalStore(state_path=state_path)
    trip_plan = TripPlan.model_validate(
        _load_validation_snapshot_fixture("exception_history_trip_plan.json")
    )
    review = _seed_pending_manager_review_for_snapshots(
        store,
        review_id="snap-exception-history",
        draft_id="snap-draft-exception",
        trip_plan=trip_plan,
    )
    store._persist_state()

    store.apply_manager_review_action(
        review.review_id,
        action=http_service.ReviewAction.APPROVE,
        actor_id="manager-17",
        rationale="Approve trip with documented exception and approval history.",
    )

    snapshot_store = ValidationSnapshotStore(snapshot_dir)
    _assert_verifiable_manager_snapshot_entry(
        snapshot_store,
        review.trip_plan.trip_id,
        expected_outcome=ApprovalOutcome.APPROVED,
        reference_date=evaluation_date,
    )
    snapshot_path = next(snapshot_store._trip_path(review.trip_plan.trip_id).glob("*.json"))
    assert snapshot_path.stat().st_size <= 10_240


def _advance_booking_trip_for_manager_snapshot(
    evaluation_date: date,
    exception_status: ExceptionStatus,
) -> TripPlan:
    justification = "Urgent invitation received three days prior to the workshop start date."
    return TripPlan(
        trip_id="TRIP-MGR-ADV-SNAPSHOT",
        traveler_name="Dana Analyst",
        destination="New York, NY",
        departure_date=evaluation_date + timedelta(days=3),
        return_date=evaluation_date + timedelta(days=5),
        purpose="Workshop",
        estimated_cost=Decimal("1200.00"),
        exception_requests=[
            ExceptionRequest(
                type=ExceptionType.ADVANCE_BOOKING,
                justification=justification,
                requestor="dana.analyst",
            ).model_copy(update={"status": exception_status})
        ],
    )


@pytest.mark.parametrize(
    ("exception_status", "adv_blocking"),
    [
        (ExceptionStatus.APPROVED, False),
        (ExceptionStatus.PENDING, True),
    ],
)
def test_manager_decision_snapshot_keeps_adv001_visible_with_exception_waiver(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    exception_status: ExceptionStatus,
    adv_blocking: bool,
) -> None:
    import travel_plan_permission.validation as validation_module
    from travel_plan_permission.snapshots import SNAPSHOT_DIR_ENV_VAR, ValidationSnapshotStore

    evaluation_date = date(2026, 1, 15)

    class FixedDate(date):
        @classmethod
        def today(cls) -> FixedDate:
            return cls(evaluation_date.year, evaluation_date.month, evaluation_date.day)

    monkeypatch.setattr(validation_module, "date", FixedDate)

    snapshot_dir = tmp_path / "snapshots"
    state_path = tmp_path / "portal-state.sqlite3"
    monkeypatch.setenv(SNAPSHOT_DIR_ENV_VAR, str(snapshot_dir))
    store = PlannerProposalStore(state_path=state_path)
    trip_plan = _advance_booking_trip_for_manager_snapshot(evaluation_date, exception_status)
    review = _seed_pending_manager_review_for_snapshots(
        store,
        review_id=f"snap-adv-{exception_status.value}",
        draft_id=f"snap-draft-adv-{exception_status.value}",
        trip_plan=trip_plan,
    )
    store._persist_state()

    store.apply_manager_review_action(
        review.review_id,
        action=http_service.ReviewAction.APPROVE,
        actor_id="manager-17",
        rationale="Manager approval with advance-booking exception on record.",
    )

    snapshot_store = ValidationSnapshotStore(snapshot_dir)
    entries = snapshot_store.load_trip_snapshots(trip_plan.trip_id)
    assert len(entries) == 1
    advance = [result for result in entries[0].results if result.code == "ADV-001"]
    assert len(advance) == 1
    assert advance[0].blocking is adv_blocking

    from travel_plan_permission.validation import PolicyValidator

    validator = PolicyValidator.from_runtime_config()
    rechecked_results, comparison = snapshot_store.recheck(
        entries[0], validator, reference_date=evaluation_date
    )
    assert comparison.has_differences() is False
    rechecked_adv = [result for result in rechecked_results if result.code == "ADV-001"]
    assert len(rechecked_adv) == 1
    assert rechecked_adv[0].blocking is adv_blocking


@pytest.mark.parametrize(
    ("action", "expected_status"),
    [
        (http_service.ReviewAction.APPROVE, http_service.ReviewStatus.APPROVED),
        (http_service.ReviewAction.REJECT, http_service.ReviewStatus.REJECTED),
        (
            http_service.ReviewAction.REQUEST_CHANGES,
            http_service.ReviewStatus.CHANGES_REQUESTED,
        ),
    ],
)
def test_manager_decision_skips_snapshot_files_when_snapshot_dir_unset(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    action: http_service.ReviewAction,
    expected_status: http_service.ReviewStatus,
) -> None:
    monkeypatch.delenv("SNAPSHOT_DIR", raising=False)
    state_path = tmp_path / "portal-state.sqlite3"
    store = PlannerProposalStore(state_path=state_path)
    review = _seed_pending_manager_review_for_snapshots(
        store,
        review_id=f"snap-unset-{action.value}",
        draft_id=f"snap-draft-unset-{action.value}",
        trip_id=f"TRIP-SNAP-UNSET-{action.value.upper()}",
    )
    store._persist_state()

    store.apply_manager_review_action(
        review.review_id,
        action=action,
        actor_id="manager-17",
        rationale="Manager decision without validation snapshot capture enabled.",
    )

    assert store.validation_snapshot_store is None
    assert store.pending_validation_snapshots == []
    assert not any(tmp_path.rglob("*.json"))
    assert store.lookup_manager_review(review.review_id).status == expected_status
    decision_events = _manager_review_security_events(
        store.list_audit_events(),
        review_id=review.review_id,
    )
    assert len(decision_events) == 1
    assert decision_events[0].outcome == action.value


def test_manager_snapshot_rollback_when_portal_state_persistence_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from travel_plan_permission.snapshots import SNAPSHOT_DIR_ENV_VAR, ValidationSnapshotStore

    snapshot_dir = tmp_path / "snapshots"
    state_path = tmp_path / "portal-state.sqlite3"
    monkeypatch.setenv(SNAPSHOT_DIR_ENV_VAR, str(snapshot_dir))
    store = PlannerProposalStore(state_path=state_path)
    review = _seed_pending_manager_review_for_snapshots(store)
    store._persist_state()
    assert store.store is not None

    def fail_save_snapshot(_snapshot: dict[str, object], *, replace: bool = False) -> None:
        del replace
        raise RuntimeError("forced portal-state persistence failure")

    original_save_snapshot = store.store.save_snapshot
    store.store.save_snapshot = fail_save_snapshot  # type: ignore[method-assign]
    before_security_events = list(store.security.audit_log.events)
    before_pending_audit = list(store.pending_audit_events)
    before_results = list(review.trip_plan.validation_results)

    with pytest.raises(RuntimeError, match="forced portal-state persistence failure"):
        store.apply_manager_review_action(
            review.review_id,
            action=http_service.ReviewAction.APPROVE,
            actor_id="manager-17",
            rationale="Should roll back snapshot capture with the failed commit.",
        )

    assert store.security.audit_log.events == before_security_events
    assert store.pending_audit_events == before_pending_audit
    assert (
        _manager_review_security_events(
            store.list_audit_events(),
            review_id=review.review_id,
        )
        == []
    )
    active = store.lookup_manager_review(review.review_id)
    assert active is not None
    assert active.status == http_service.ReviewStatus.PENDING_MANAGER_REVIEW
    assert active.trip_plan.validation_results == before_results
    assert store.pending_validation_snapshots == []

    snapshot_store = ValidationSnapshotStore(snapshot_dir)
    assert snapshot_store.load_trip_snapshots(review.trip_plan.trip_id) == []
    rolled_back = PlannerProposalStore(state_path=state_path)
    try:
        restored_review = rolled_back.lookup_manager_review(review.review_id)
        assert restored_review is not None
        assert restored_review.status == http_service.ReviewStatus.PENDING_MANAGER_REVIEW
        assert restored_review.trip_plan.validation_results == before_results
        assert rolled_back.pending_validation_snapshots == []
        assert snapshot_store.load_trip_snapshots(review.trip_plan.trip_id) == []
        assert (
            _manager_review_security_events(
                rolled_back.list_audit_events(),
                review_id=review.review_id,
            )
            == []
        )
    finally:
        rolled_back.close()
    store.store.save_snapshot = original_save_snapshot  # type: ignore[method-assign]
    recovered = store.apply_manager_review_action(
        review.review_id,
        action=http_service.ReviewAction.APPROVE,
        actor_id="manager-17",
        rationale="Retry manager approval after rolled-back persistence failure.",
    )
    assert recovered.status == http_service.ReviewStatus.APPROVED
    assert recovered.trip_plan.validation_results == before_results
    entries = snapshot_store.load_trip_snapshots(review.trip_plan.trip_id)
    assert len(entries) == 1
    assert entries[0].results != before_results
    decision_events = _manager_review_security_events(
        store.list_audit_events(),
        review_id=review.review_id,
    )
    assert len(decision_events) == 1
    assert decision_events[0].outcome == http_service.ReviewAction.APPROVE.value

    restored = PlannerProposalStore(state_path=state_path)
    try:
        assert restored.lookup_manager_review(review.review_id).status == (
            http_service.ReviewStatus.APPROVED
        )
        assert len(snapshot_store.load_trip_snapshots(review.trip_plan.trip_id)) == 1
        assert (
            len(
                _manager_review_security_events(
                    restored.list_audit_events(),
                    review_id=review.review_id,
                )
            )
            == 1
        )
        assert restored.pending_validation_snapshots == []
    finally:
        restored.close()


def test_pending_validation_snapshot_publishes_once_after_partial_write_and_reopen(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from travel_plan_permission.snapshots import SNAPSHOT_DIR_ENV_VAR, ValidationSnapshotStore

    snapshot_dir = tmp_path / "snapshots"
    state_path = tmp_path / "portal-state.sqlite3"
    monkeypatch.setenv(SNAPSHOT_DIR_ENV_VAR, str(snapshot_dir))
    store = PlannerProposalStore(state_path=state_path)
    review = _seed_pending_manager_review_for_snapshots(store)
    store._persist_state()
    assert store.validation_snapshot_store is not None
    original_open = Path.open
    attempts = 0

    def open_with_partial_snapshot_write(path: Path, mode: str = "r", *args, **kwargs):
        nonlocal attempts
        handle = original_open(path, mode, *args, **kwargs)
        if mode == "x" and path.is_relative_to(snapshot_dir):
            attempts += 1
            if attempts == 1:
                write = handle.write

                def write_partial_snapshot(payload: str) -> int:
                    write(payload[: len(payload) // 2])
                    raise OSError("synthetic interruption during snapshot write")

                monkeypatch.setattr(handle, "write", write_partial_snapshot)
        return handle

    monkeypatch.setattr(Path, "open", open_with_partial_snapshot_write)

    updated = store.apply_manager_review_action(
        review.review_id,
        action=http_service.ReviewAction.APPROVE,
        actor_id="manager-17",
        rationale="Approve once snapshot publication is retried.",
    )
    assert updated.status == http_service.ReviewStatus.APPROVED
    assert attempts == 1
    assert len(store.pending_validation_snapshots) == 1
    on_disk = ValidationSnapshotStore(snapshot_dir).load_trip_snapshots(review.trip_plan.trip_id)
    assert on_disk == []
    decision_events = _manager_review_security_events(
        store.list_audit_events(),
        review_id=review.review_id,
    )
    assert len(decision_events) == 1
    assert decision_events[0].outcome == http_service.ReviewAction.APPROVE.value

    store.close()
    reloaded = PlannerProposalStore(state_path=state_path)
    try:
        entries = ValidationSnapshotStore(snapshot_dir).load_trip_snapshots(
            review.trip_plan.trip_id
        )
        assert len(entries) == 1
        assert reloaded.pending_validation_snapshots == []
        assert reloaded.lookup_manager_review(review.review_id).status == (
            http_service.ReviewStatus.APPROVED
        )
        assert attempts == 2
        reloaded_decisions = _manager_review_security_events(
            reloaded.list_audit_events(),
            review_id=review.review_id,
        )
        assert len(reloaded_decisions) == 1
        assert reloaded_decisions[0].outcome == http_service.ReviewAction.APPROVE.value

        again = PlannerProposalStore(state_path=state_path)
        try:
            assert len(
                ValidationSnapshotStore(snapshot_dir).load_trip_snapshots(review.trip_plan.trip_id)
            ) == len(entries)
            assert (
                len(
                    _manager_review_security_events(
                        again.list_audit_events(),
                        review_id=review.review_id,
                    )
                )
                == 1
            )
        finally:
            again.close()
    finally:
        reloaded.close()


def test_published_manager_snapshot_retries_failed_queue_cleanup_after_reopen(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from travel_plan_permission.snapshots import SNAPSHOT_DIR_ENV_VAR, ValidationSnapshotStore

    snapshot_dir = tmp_path / "snapshots"
    audit_path = tmp_path / "audit.sqlite3"
    state_path = tmp_path / "portal-state.sqlite3"
    monkeypatch.setenv(SNAPSHOT_DIR_ENV_VAR, str(snapshot_dir))
    store = PlannerProposalStore(state_path=state_path)
    review = _seed_pending_manager_review_for_snapshots(store)
    store._persist_state()
    snapshot_store = ValidationSnapshotStore(snapshot_dir)
    assert store.store is not None
    original_save = store.store.save_snapshot

    def fail_queue_cleanup(snapshot: dict[str, object], *, replace: bool = False) -> None:
        if not snapshot["pending_validation_snapshots"]:
            raise OSError("could not clear the published snapshot from portal state")
        original_save(snapshot, replace=replace)

    try:
        with (
            closing(audit.SQLiteAuditEventStore(audit_path)) as audit_store,
            monkeypatch.context() as failure,
        ):
            audit_store.initialize()
            failure.setattr(audit, "get_default_store", lambda: audit_store)
            failure.setattr(store.store, "save_snapshot", fail_queue_cleanup)
            updated = store.apply_manager_review_action(
                review.review_id,
                action=http_service.ReviewAction.APPROVE,
                actor_id="manager-17",
                rationale="Approve while snapshot queue cleanup is unavailable.",
            )
        assert updated.status == http_service.ReviewStatus.APPROVED
        entries = snapshot_store.load_trip_snapshots(review.trip_plan.trip_id)
        assert len(entries) == 1
        assert store.pending_validation_snapshots == entries
        active = store.lookup_manager_review(review.review_id)
        assert active is not None
        assert active.status == updated.status
    finally:
        store.close()

    reopened = PlannerProposalStore(state_path=state_path)
    try:
        restored = reopened.lookup_manager_review(review.review_id)
        assert restored is not None
        assert restored.status == updated.status
        assert restored.trip_plan.approval_history == updated.trip_plan.approval_history
        assert len(restored.trip_plan.approval_history) == 1
        assert snapshot_store.load_trip_snapshots(review.trip_plan.trip_id) == entries
        assert reopened.pending_validation_snapshots == []
        assert reopened.store is not None
        persisted = reopened.store.load_snapshot()
        assert persisted is not None
        assert persisted["pending_validation_snapshots"] == []
        assert (
            len(
                _manager_review_security_events(
                    reopened.list_audit_events(), review_id=review.review_id
                )
            )
            == 1
        )
    finally:
        reopened.close()

    with closing(audit.SQLiteAuditEventStore(audit_path)) as audit_store:
        audit_store.initialize()
        decisions = [
            event.metadata["action"]
            for event in audit_store.query(event_type=audit.EVENT_PROPOSAL_STATUS_CHANGE)
            if event.target_id == review.review_id
        ]
    assert decisions == ["approve"]


def test_manager_snapshots_wait_for_earlier_pending_decision_for_same_trip(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from travel_plan_permission.snapshots import SNAPSHOT_DIR_ENV_VAR, ValidationSnapshotStore

    snapshot_dir = tmp_path / "snapshots"
    state_path = tmp_path / "portal-state.sqlite3"
    monkeypatch.setenv(SNAPSHOT_DIR_ENV_VAR, str(snapshot_dir))
    store = PlannerProposalStore(state_path=state_path)
    review = _seed_pending_manager_review_for_snapshots(store)
    store._persist_state()
    original_link = Path.hardlink_to
    first_target: Path | None = None

    def fail_first_publication(path: Path, target: Path) -> None:
        nonlocal first_target
        if first_target is None:
            first_target = path
        if path == first_target:
            raise OSError("first snapshot cannot be published yet")
        original_link(path, target)

    with monkeypatch.context() as failure:
        failure.setattr(Path, "hardlink_to", fail_first_publication)
        try:
            for action in (
                http_service.ReviewAction.REQUEST_CHANGES,
                http_service.ReviewAction.APPROVE,
            ):
                store.apply_manager_review_action(
                    review.review_id,
                    action=action,
                    actor_id="manager-17",
                    rationale="Record a manager decision while the snapshot is pending.",
                )
            assert (
                ValidationSnapshotStore(snapshot_dir).load_trip_snapshots(review.trip_plan.trip_id)
                == []
            )
            assert len(store.pending_validation_snapshots) == 2
        finally:
            store.close()

    reopened = PlannerProposalStore(state_path=state_path)
    try:
        entries = ValidationSnapshotStore(snapshot_dir).load_trip_snapshots(
            review.trip_plan.trip_id
        )
        assert [
            TripPlan.model_validate(entry.input_data).approval_history[-1].outcome
            for entry in entries
        ] == [
            ApprovalOutcome.FLAGGED,
            ApprovalOutcome.APPROVED,
        ]
        assert reopened.pending_validation_snapshots == []
        events = _manager_review_security_events(
            reopened.list_audit_events(), review_id=review.review_id
        )
        assert sorted(event.outcome for event in events) == ["approve", "request_changes"]
    finally:
        reopened.close()
