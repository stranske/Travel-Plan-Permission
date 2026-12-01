from __future__ import annotations

import asyncio
import html
import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import httpx
import jwt
import pytest
import yaml
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient

from travel_plan_permission import audit, canonical, http_service, planner_auth, portal_review
from travel_plan_permission.http_service import (
    PlannerProposalStore,
    PortalArtifact,
    create_app,
    main,
)
from travel_plan_permission.models import ExceptionApprovalLevel, ExceptionStatus
from travel_plan_permission.planner_auth import mint_bootstrap_token
from travel_plan_permission.policy_api import PlannerProposalOperationResponse
from travel_plan_permission.review_workflow import (
    apply_review_action,
    refresh_changes_requested_review,
    review_revision,
)
from travel_plan_permission.security import (
    API_ENDPOINT_PERMISSIONS,
    EXCEPTION_TIER_ENTITLEMENT_ENV_VAR,
    PLANNED_ENDPOINT_PERMISSIONS,
    AuditEventType,
    Permission,
)

FIXTURE_ROOT = Path(__file__).resolve().parents[1] / "fixtures" / "planner_integration"
AUTH_HEADER = {"Authorization": "Bearer dev-token"}


def _load_fixture(name: str) -> dict[str, object]:
    return json.loads((FIXTURE_ROOT / name).read_text(encoding="utf-8"))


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
    planner_auth._JWKS_CACHE.clear()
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
) -> tuple[str, str]:
    response = client.post(
        "/portal/draft",
        data=payload or _portal_form_payload(),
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
        "selected_fare": "455.25",
        "lowest_fare": "430.00",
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


def test_submission_status_and_evaluation_routes_round_trip(monkeypatch) -> None:
    _set_runtime_env(monkeypatch, provider="okta")

    client = TestClient(create_app(PlannerProposalStore()))
    trip_plan = _load_fixture("proposal_submission.json")
    request_payload = {
        "trip_id": trip_plan["trip_id"],
        "proposal_id": "proposal-123",
        "proposal_version": "proposal-v1",
        "payload": {"selected_options": ["flight-1", "hotel-3"]},
    }

    submit_response = client.post(
        "/api/planner/proposals",
        headers=AUTH_HEADER,
        json={"trip_plan": trip_plan, "request": request_payload},
    )

    assert submit_response.status_code == 200
    submit_payload = submit_response.json()
    submit_contract = PlannerProposalOperationResponse.model_validate(submit_payload)
    execution_id = str(submit_contract.result_payload["execution_id"])

    status_response = client.get(
        f"/api/planner/proposals/proposal-123/executions/{execution_id}",
        headers=AUTH_HEADER,
    )
    assert status_response.status_code == 200
    status_payload = status_response.json()
    assert status_payload["operation"] == "poll_execution_status"
    assert status_payload["result_payload"]["execution_id"] == execution_id

    evaluation_response = client.get(
        f"/api/planner/executions/{execution_id}/evaluation-result",
        headers=AUTH_HEADER,
    )
    assert evaluation_response.status_code == 200
    evaluation_payload = evaluation_response.json()
    assert evaluation_payload["execution_id"] == execution_id
    assert evaluation_payload["status_endpoint"].endswith(
        f"/proposal-123/executions/{execution_id}"
    )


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
    planner_auth._JWKS_CACHE.clear()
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
    planner_auth._JWKS_CACHE.clear()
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
    planner_auth._JWKS_CACHE.clear()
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
    planner_auth._JWKS_CACHE.clear()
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
    assert payload["config"]["invalid_config"] == ["TPP_OIDC_ROLE_MAP", "TPP_OIDC_ROLE_MAP_FILE"]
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


def test_snapshot_route_returns_bad_request_for_contract_mismatch(monkeypatch) -> None:
    _set_runtime_env(monkeypatch)
    client = TestClient(create_app())
    trip_plan = _load_fixture("proposal_submission.json")
    snapshot_request = _load_fixture("policy_snapshot_request.json")
    snapshot_request["trip_id"] = "trip-mismatch"

    response = client.request(
        "GET",
        "/api/planner/policy-snapshot",
        headers=AUTH_HEADER,
        json={"trip_plan": trip_plan, "request": snapshot_request},
    )

    assert response.status_code == 400
    assert "trip_id" in response.json()["detail"]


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
    assert "Policy-lite posture" not in response.text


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


def test_trip_planner_handoff_can_review_and_download_but_not_submit(monkeypatch) -> None:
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
    assert "Generated artifacts" in review.text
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
            data={"actor_id": "forged-approver", "decision": decision, "notes": "Cookie only."},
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
    [None, (Permission.VIEW,), (Permission.CREATE,), (Permission.EXPORT,), tuple(Permission)],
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
        assert response.status_code == 400
        assert "was not found" in response.text
        assert store._serialize_state() == before
    if permissions is not None and Permission.EXPORT in permissions:
        _seed_manager_review(store, status=http_service.ReviewStatus.REJECTED)
        events_before = list(store.security.audit_log.events)
        for artifact_name in ("expense-csv", "expense-xlsx"):
            response = client.get(
                f"/portal/expenses/{draft.draft_id}/artifacts/{artifact_name}", headers=headers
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


def test_expense_portal_review_surfaces_missing_receipt_warning(expense_auth_header) -> None:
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


def test_expense_portal_generates_exports_and_policy_warning(expense_auth_header) -> None:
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


def test_expense_portal_invalid_amount_returns_validation_error(expense_auth_header) -> None:
    store = PlannerProposalStore()
    _seed_manager_review(store)
    client = TestClient(create_app(store), headers=expense_auth_header)
    payload = _expense_form_payload()
    payload["expense_amount"] = "not-a-decimal"

    response = client.post("/portal/expenses/review", data=payload)

    assert response.status_code == 400
    assert "One or more currency amounts are not valid decimal values." in response.text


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


def test_expense_portal_caches_artifacts_with_persisted_draft_id(expense_auth_header) -> None:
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


def test_expense_artifact_download_revalidates_cached_linkage(expense_auth_header) -> None:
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


def test_expense_portal_rejects_invalid_decimal_input_without_saving(expense_auth_header) -> None:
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


def test_expense_portal_blocks_export_when_approved_request_id_unknown(expense_auth_header) -> None:
    store = PlannerProposalStore()
    client = TestClient(create_app(store), headers=expense_auth_header)
    payload = _expense_form_payload()

    response = client.post("/portal/expenses/review", data=payload)

    assert response.status_code == 400
    assert (
        "Approved request id 'REQ-410' was not found in the manager-review or "
        "exception-request stores." in html.unescape(response.text)
    )
    assert not store.expense_drafts_by_id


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


def test_expense_portal_blocks_export_when_traveler_name_mismatch(expense_auth_header) -> None:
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


def test_expense_portal_blocks_export_when_trip_id_mismatch(expense_auth_header) -> None:
    store = PlannerProposalStore()
    _seed_manager_review(store, trip_id="TRIP-OTHER")
    client = TestClient(create_app(store), headers=expense_auth_header)

    response = client.post("/portal/expenses/review", data=_expense_form_payload())

    assert response.status_code == 400
    assert (
        "Approved request id 'REQ-410' is for trip 'TRIP-OTHER', but the "
        "expense draft lists trip 'TRIP-410'." in html.unescape(response.text)
    )
    assert not store.expense_drafts_by_id


def test_expense_portal_bad_linkage_response_hides_export_actions(expense_auth_header) -> None:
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


def test_expense_portal_resolves_linkage_via_exception_request_store(expense_auth_header) -> None:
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
    raw.status = http_service.ExceptionStatus.APPROVED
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


@pytest.mark.parametrize(
    "exception_status",
    [
        http_service.ExceptionStatus.PENDING,
        http_service.ExceptionStatus.REJECTED,
        http_service.ExceptionStatus.WITHDRAWN,
    ],
)
def test_expense_portal_blocks_export_when_exception_request_unapproved(
    expense_auth_header,
    exception_status: http_service.ExceptionStatus,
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
    status: http_service.ExceptionStatus = http_service.ExceptionStatus.APPROVED,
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
    draft_id = _seed_exception_request(store, status=http_service.ExceptionStatus.REJECTED)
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


@pytest.mark.parametrize(
    "exception_status",
    [
        http_service.ExceptionStatus.PENDING,
        http_service.ExceptionStatus.REJECTED,
        http_service.ExceptionStatus.WITHDRAWN,
    ],
)
def test_expense_linkage_validation_marks_unapproved_exception_statuses_as_export_blocking(
    exception_status: http_service.ExceptionStatus,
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
    draft_id = _seed_exception_request(store, status=http_service.ExceptionStatus.REJECTED)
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
        http_service.ExceptionStatus.PENDING,
        http_service.ExceptionStatus.REJECTED,
        http_service.ExceptionStatus.WITHDRAWN,
    ],
)
def test_expense_review_state_blocks_artifacts_when_exception_request_unapproved(
    exception_status: http_service.ExceptionStatus,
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


def test_expense_review_state_emits_artifacts_when_linkage_valid(receipt_hosted_delivery) -> None:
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
    assert state.artifacts != {}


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
    assert "Generated artifacts" in response.text
    assert "Missing required inputs" not in response.text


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
    assert "Policy-lite posture" in response.text
    assert "Generated artifacts" in response.text
    assert "dev-token" not in response.text
    assert "planner-static-client" in response.text
    assert "via google" in response.text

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
            "review_revision": review_revision(review),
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
):
    payload: dict[str, str] = {"decision": decision, "notes": "Tier authority check."}
    if form_actor is not None:
        payload["actor_id"] = form_actor
    return client.post(
        f"/portal/admin/exceptions/{draft_id}/{index}/decision?actor_role={actor_role}",
        headers=headers,
        data=payload,
        follow_redirects=False,
    )


def _set_tier_entitlements(monkeypatch, mapping: dict[str, str]) -> None:
    monkeypatch.setenv(EXCEPTION_TIER_ENTITLEMENT_ENV_VAR, json.dumps(mapping))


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
        assert _decide_exception(client, draft_id, blocked_index, generic).status_code == 403
        assert_untouched(blocked_index)

    # Generic approve still finalizes the baseline manager tier.
    assert _decide_exception(client, draft_id, 0, generic).status_code == 303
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
    assert _decide_exception(client, draft_id, 2, director).status_code == 403
    assert_untouched(2)

    # Rejecting is a decision at the routed tier too, so it is gated identically.
    assert _decide_exception(client, draft_id, 2, generic, decision="reject").status_code == 403
    assert_untouched(2)

    # The explicitly entitled board subject can finalize the board request.
    board = _bootstrap_auth_header(
        subject="board-chair",
        permissions=(Permission.VIEW, Permission.APPROVE),
    )
    assert _decide_exception(client, draft_id, 2, board).status_code == 303
    approved_board = store.list_exception_requests(draft_id)[2]
    assert approved_board.status is ExceptionStatus.APPROVED
    assert approved_board.approval is not None
    assert approved_board.approval.approver_id == "board-chair"
    assert approved_board.approval.level is ExceptionApprovalLevel.BOARD

    # ... and the director-entitled subject can finalize the director request.
    assert _decide_exception(client, draft_id, 1, director).status_code == 303
    assert store.list_exception_requests(draft_id)[1].status is ExceptionStatus.APPROVED

    # 48-hour escalation raises the tier of an otherwise manager-level request.
    raw = store.exception_requests_by_draft_id[draft_id][3]
    assert raw.escalate_if_overdue(reference_time=raw.requested_at + timedelta(hours=49))
    assert raw.approval_level is ExceptionApprovalLevel.DIRECTOR
    assert _decide_exception(client, draft_id, 3, generic).status_code == 403
    assert store.list_exception_requests(draft_id)[3].approval is None
    assert _decide_exception(client, draft_id, 3, director).status_code == 303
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
    assert _decide_exception(client, draft_id, 0, approver).status_code == 303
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
    assert _decide_exception(client, draft_id, 0, approver).status_code == 503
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
    assert _decide_exception(client, draft_id, 0, approver).status_code == 403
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
    if route == "manager":
        payload["review_revision"] = review_revision(review)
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


def test_portal_admin_console_requires_authenticated_admin_permission(monkeypatch) -> None:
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
    [("anonymous", 401), ("viewer", 403), ("handoff", 401), ("expired", 403), ("creator", 303)],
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
            permissions=(Permission.VIEW,) if credential == "viewer" else (Permission.CREATE,),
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
                "/portal/review/missing-draft/exceptions", headers=headers, content=b"invalid"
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
        create_app(PlannerProposalStore(state_path=state_path)), headers=expense_auth_header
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
    draft = first_store.save_expense_draft(_expense_form_payload())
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


def test_audit_events_queryable_after_restart_for_auth_and_status_change(tmp_path) -> None:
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
    assert "via google" in view_only.text
    assert "Permission posture:" in view_only.text
    assert "Submit request" not in view_only.text
    assert "Submission stays hidden until the caller has `create` permission." in view_only.text
    assert creator.status_code == 200
    assert "planner-author" in creator.text
    assert "Submit request" in creator.text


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
    for label, text in (("README.md", readme), ("docs/local-testing-plan.md", local_plan)):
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
        create_app(store, export_service=ExportService(receipt_delivery=receipt_hosted_delivery)),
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
        data={
            "action": final_action,
            "rationale": "Final decision.",
            "review_revision": review_revision(review),
        },
        follow_redirects=False,
    )
    assert response.status_code == 303
    before = store.lookup_manager_review(review.review_id)
    assert before is not None
    before_events = store.list_audit_events()
    before_pending = list(store.pending_audit_events)
    # The guard must also apply to state restored from durable storage.
    reopened = PlannerProposalStore(state_path=state_path)
    client = TestClient(create_app(reopened))

    response = client.post(
        url,
        headers=headers,
        data={
            "action": action,
            "rationale": rationale,
            "review_revision": review_revision(before),
        },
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
        data={
            "action": action,
            "rationale": rationale,
            "review_revision": review_revision(review),
        },
        follow_redirects=False,
    )

    assert response.status_code == 400
    assert store.lookup_manager_review(review.review_id) == review


_CORRECTED_TRAVELER = "Corrected Traveler"


def _owned_changes_requested_draft(
    client: TestClient, store: PlannerProposalStore
) -> tuple[str, http_service.ReviewRequest]:
    """Create an owned draft through HTTP and drive it to CHANGES_REQUESTED."""

    traveler = _bootstrap_auth_header(subject="traveler", permissions=(Permission.CREATE,))
    manager = _bootstrap_auth_header(
        subject="manager", permissions=(Permission.VIEW, Permission.APPROVE)
    )
    response = client.post(
        "/portal/draft", headers=traveler, data=_portal_form_payload(), follow_redirects=False
    )
    assert response.status_code == 303
    draft_id = response.headers["location"].rsplit("/", 1)[-1]
    assert client.post(f"/portal/review/{draft_id}/submit", headers=traveler).status_code == 200
    first = store.lookup_manager_review_for_draft(draft_id)
    assert first is not None
    decision = client.post(
        f"/portal/manager/reviews/{first.review_id}/decision",
        headers=manager,
        data={
            "action": "request_changes",
            "rationale": "Correct the traveler name.",
            "review_revision": review_revision(first),
        },
        follow_redirects=False,
    )
    assert decision.status_code == 303
    requested = store.lookup_manager_review_for_draft(draft_id)
    assert requested is not None
    assert requested.status is http_service.ReviewStatus.CHANGES_REQUESTED
    return draft_id, requested


def _correction_state(state_path: Path, draft_id: str) -> tuple[object, ...]:
    reloaded = PlannerProposalStore(state_path=state_path)
    return (
        reloaded.lookup_portal_draft(draft_id),
        reloaded.lookup_manager_review_for_draft(draft_id),
    )


def test_owned_draft_correction_resubmits_same_review(monkeypatch, tmp_path) -> None:
    _set_bootstrap_runtime_env(monkeypatch)
    state_path = tmp_path / "corrected.sqlite3"
    store = PlannerProposalStore(state_path=state_path)
    client = TestClient(create_app(store))
    traveler = _bootstrap_auth_header(subject="traveler", permissions=(Permission.CREATE,))
    manager = _bootstrap_auth_header(
        subject="manager", permissions=(Permission.VIEW, Permission.APPROVE)
    )
    draft_id, requested = _owned_changes_requested_draft(client, store)
    original = store.lookup_portal_draft(draft_id)
    assert original is not None and original.owner is not None
    assert (original.owner.owner_subject, original.owner.owner_namespace) == ("traveler", "google")
    assert original.receipt_binding is None
    edit_url = f"/portal/review/{draft_id}/edit"

    # Restart on persisted state: ownership, not process memory, authorizes the edit.
    store = PlannerProposalStore(state_path=state_path)
    client = TestClient(create_app(store))
    reader = _bootstrap_auth_header(
        subject="traveler", permissions=(Permission.VIEW, Permission.CREATE)
    )
    page = client.get(f"/portal/review/{draft_id}", headers=reader)
    assert page.status_code == 200
    assert edit_url in page.text
    form = client.get(edit_url, headers=traveler)
    assert form.status_code == 200
    assert 'value="Alex Rivera"' in form.text
    assert f'action="{edit_url}"' in form.text

    original = store.lookup_portal_draft(draft_id)
    assert original is not None and original.cached_artifacts
    invalid = client.post(
        edit_url, headers=traveler, data={**_portal_form_payload(), "traveler_name": ""}
    )
    assert invalid.status_code == 400
    assert store.lookup_portal_draft(draft_id) == original

    current_states = []
    build_state = http_service.portal_review_state_for_persisted_draft

    def capture_review(*args, **kwargs):
        result = build_state(*args, **kwargs)
        current_states.append(result)
        return result

    monkeypatch.setattr(http_service, "portal_review_state_for_persisted_draft", capture_review)
    corrected = client.post(
        edit_url,
        headers=traveler,
        data={**_portal_form_payload(), "traveler_name": _CORRECTED_TRAVELER},
        follow_redirects=False,
    )
    assert corrected.status_code == 303
    assert corrected.headers["location"].endswith(f"/portal/review/{draft_id}")
    edited = store.lookup_portal_draft(draft_id)
    assert edited is not None
    assert edited.answers["traveler_name"] == _CORRECTED_TRAVELER
    assert edited.owner == original.owner
    # Artifacts derived from the old answers are invalidated, then regenerated on review.
    assert edited.cached_artifacts != original.cached_artifacts
    assert client.get(f"/portal/review/{draft_id}", headers=reader).status_code == 200
    regenerated = store.lookup_portal_draft(draft_id)
    assert regenerated is not None
    assert set(regenerated.cached_artifacts) == set(original.cached_artifacts)
    assert regenerated.cached_artifacts != original.cached_artifacts
    # Correction alone does not touch the manager's decision evidence.
    assert store.lookup_manager_review_for_draft(draft_id) == requested

    current_states.clear()
    assert client.post(f"/portal/review/{draft_id}/submit", headers=traveler).status_code == 200
    refreshed = store.lookup_manager_review_for_draft(draft_id)
    assert refreshed is not None
    assert refreshed.review_id == requested.review_id
    assert refreshed.trip_plan.traveler_name == _CORRECTED_TRAVELER
    assert refreshed.policy_snapshot == current_states[0].policy_snapshot
    assert refreshed.policy_snapshot != requested.policy_snapshot
    assert refreshed.policy_result == current_states[0].policy_result
    assert refreshed.status is http_service.ReviewStatus.PENDING_MANAGER_REVIEW
    assert refreshed.trip_plan.status.value == "submitted"
    assert refreshed.submitted_at == requested.submitted_at
    assert refreshed.trip_plan.approval_history == requested.trip_plan.approval_history
    assert refreshed.history[:-1] == requested.history
    assert [event.event_type for event in refreshed.history].count("resubmitted") == 1
    assert refreshed.history[-1].event_type == "resubmitted"

    reloaded = PlannerProposalStore(state_path=state_path)
    assert reloaded.lookup_manager_review_for_draft(draft_id) == refreshed
    assert reloaded.lookup_portal_draft(draft_id).answers["traveler_name"] == _CORRECTED_TRAVELER
    restarted = TestClient(create_app(reloaded))
    detail = restarted.get(f"/portal/manager/reviews/{requested.review_id}", headers=manager)
    assert detail.status_code == 200
    assert _CORRECTED_TRAVELER in detail.text
    assert "Correct the traveler name." in detail.text.split("<h3>Approval history</h3>", 1)[1]
    # Once resubmitted, the draft is no longer editable and the link disappears.
    assert restarted.get(edit_url, headers=traveler).status_code == 409
    resubmitted_page = restarted.get(f"/portal/review/{draft_id}", headers=reader)
    assert resubmitted_page.status_code == 200
    assert edit_url not in resubmitted_page.text
    # Duplicate submission while pending must not add history or replace the snapshot.
    assert restarted.post(f"/portal/review/{draft_id}/submit", headers=traveler).status_code == 200
    assert reloaded.lookup_manager_review_for_draft(draft_id) == refreshed


@pytest.mark.parametrize(
    "caller",
    ["foreign-subject", "foreign-namespace", "missing-auth", "handoff-cookie", "view-only"],
)
def test_draft_correction_denies_non_owner_without_mutation(
    monkeypatch, tmp_path, caller: str
) -> None:
    _set_bootstrap_runtime_env(monkeypatch)
    state_path = tmp_path / "denied.sqlite3"
    store = PlannerProposalStore(state_path=state_path)
    creator = TestClient(create_app(store))
    draft_id, _ = _owned_changes_requested_draft(creator, store)
    # The creator's view-only capability still opens the review page.
    assert creator.get(f"/portal/review/{draft_id}").status_code == 200
    before = _correction_state(state_path, draft_id)

    restarted = TestClient(create_app(PlannerProposalStore(state_path=state_path)))
    headers: dict[str, str] = {}
    if caller == "foreign-subject":
        headers = _bootstrap_auth_header(subject="intruder", permissions=(Permission.CREATE,))
    elif caller == "foreign-namespace":
        # Same subject string, but verified by a different identity provider.
        monkeypatch.setenv("TPP_OIDC_PROVIDER", "okta")
        headers = _bootstrap_auth_header(
            subject="traveler", permissions=(Permission.CREATE,), provider="okta"
        )
    elif caller == "handoff-cookie":
        # The view-only capability issued at draft creation never grants write authority.
        restarted.cookies = creator.cookies
    elif caller == "view-only":
        headers = _bootstrap_auth_header(subject="traveler", permissions=(Permission.VIEW,))
    edit_url = f"/portal/review/{draft_id}/edit"
    form = restarted.get(edit_url, headers=headers)
    response = restarted.post(
        edit_url,
        headers=headers,
        data={**_portal_form_payload(), "traveler_name": _CORRECTED_TRAVELER},
        follow_redirects=False,
    )

    assert form.status_code in {401, 403, 404}
    assert response.status_code in {401, 403, 404}
    assert _CORRECTED_TRAVELER not in response.text
    assert _correction_state(state_path, draft_id) == before


def test_draft_correction_denies_legacy_ownerless_draft(monkeypatch, tmp_path) -> None:
    _set_bootstrap_runtime_env(monkeypatch)
    state_path = tmp_path / "legacy.sqlite3"
    store = PlannerProposalStore(state_path=state_path)
    client = TestClient(create_app(store))
    traveler = _bootstrap_auth_header(subject="traveler", permissions=(Permission.CREATE,))
    manager = _bootstrap_auth_header(
        subject="manager", permissions=(Permission.VIEW, Permission.APPROVE)
    )
    draft_id, _ = _create_portal_draft(client)  # Unauthenticated: ownership is unknown.
    assert client.post(f"/portal/review/{draft_id}/submit", headers=traveler).status_code == 200
    review = store.lookup_manager_review_for_draft(draft_id)
    assert review is not None
    client.post(
        f"/portal/manager/reviews/{review.review_id}/decision",
        headers=manager,
        data={
            "action": "request_changes",
            "rationale": "Fix it.",
            "review_revision": review_revision(review),
        },
    )
    # Rewrite the snapshot as a pre-upgrade one: the "owner" key is absent, not null.
    assert store.store is not None
    snapshot = deepcopy(store.store.load_snapshot())
    assert snapshot is not None
    del snapshot["portal_drafts_by_id"][draft_id]["owner"]
    store.store.save_snapshot(snapshot, replace=True)
    before = _correction_state(state_path, draft_id)
    assert before[0].owner is None
    assert before[1].status is http_service.ReviewStatus.CHANGES_REQUESTED

    restarted_store = PlannerProposalStore(state_path=state_path)
    restarted = TestClient(create_app(restarted_store))
    edit_url = f"/portal/review/{draft_id}/edit"
    assert restarted.get(edit_url, headers=traveler).status_code == 403
    response = restarted.post(
        edit_url,
        headers=traveler,
        data={**_portal_form_payload(), "traveler_name": _CORRECTED_TRAVELER},
    )
    assert response.status_code == 403
    # Denial writes nothing: the persisted draft still has no "owner" key at all.
    assert restarted_store.store is not None
    persisted = restarted_store.store.load_snapshot()
    assert persisted is not None
    assert "owner" not in persisted["portal_drafts_by_id"][draft_id]
    assert persisted == snapshot
    # The first editor is never promoted to owner of a legacy draft.
    assert _correction_state(state_path, draft_id) == before


@pytest.mark.parametrize(
    "status",
    [
        http_service.ReviewStatus.PENDING_MANAGER_REVIEW,
        http_service.ReviewStatus.APPROVED,
        http_service.ReviewStatus.REJECTED,
        None,
    ],
)
def test_draft_correction_rejects_review_state_without_mutation(
    monkeypatch, tmp_path, status
) -> None:
    _set_bootstrap_runtime_env(monkeypatch)
    state_path = tmp_path / "state.sqlite3"
    store = PlannerProposalStore(state_path=state_path)
    client = TestClient(create_app(store))
    traveler = _bootstrap_auth_header(subject="traveler", permissions=(Permission.CREATE,))
    response = client.post(
        "/portal/draft", headers=traveler, data=_portal_form_payload(), follow_redirects=False
    )
    draft_id = response.headers["location"].rsplit("/", 1)[-1]
    if status is not None:
        _seed_manager_review(store, draft_id=draft_id, status=status)
        store._persist_state()
    before = _correction_state(state_path, draft_id)
    edit_url = f"/portal/review/{draft_id}/edit"

    assert client.get(edit_url, headers=traveler).status_code == 409
    response = client.post(
        edit_url,
        headers=traveler,
        data={**_portal_form_payload(), "traveler_name": _CORRECTED_TRAVELER},
    )

    assert response.status_code == 409
    assert _correction_state(state_path, draft_id) == before


def test_draft_correction_rejects_receipt_bound_snapshot(monkeypatch, tmp_path) -> None:
    _set_bootstrap_runtime_env(monkeypatch)
    state_path = tmp_path / "receipt.sqlite3"
    store = PlannerProposalStore(state_path=state_path)
    binding = http_service.PortalReceiptBinding(
        owner_mode="bootstrap-token",
        owner_provider="google",
        owner_subject="traveler",
        owner_namespace="google",
        handoff_id="handoff-1",
        snapshot_version="v1",
        snapshot_sha256="0" * 64,
        prepared_at=datetime.now(UTC),
    )
    draft_id = store.save_portal_draft(_portal_form_payload(), receipt_binding=binding).draft_id
    _seed_manager_review(
        store, draft_id=draft_id, status=http_service.ReviewStatus.CHANGES_REQUESTED
    )
    store._persist_state()
    before = _correction_state(state_path, draft_id)
    client = TestClient(create_app(PlannerProposalStore(state_path=state_path)))
    traveler = _bootstrap_auth_header(subject="traveler", permissions=(Permission.CREATE,))
    edit_url = f"/portal/review/{draft_id}/edit"

    assert client.get(edit_url, headers=traveler).status_code == 409
    response = client.post(
        edit_url,
        headers=traveler,
        data={**_portal_form_payload(), "traveler_name": _CORRECTED_TRAVELER},
    )

    assert response.status_code == 409
    assert "immutable" in response.text
    assert _correction_state(state_path, draft_id) == before


def test_draft_correction_rechecks_state_after_intervening_decision(monkeypatch, tmp_path) -> None:
    """A decision recorded by a peer mid-POST is never overwritten."""

    _set_bootstrap_runtime_env(monkeypatch)
    state_path = tmp_path / "race.sqlite3"
    store = PlannerProposalStore(state_path=state_path)
    client = TestClient(create_app(store))
    traveler = _bootstrap_auth_header(subject="traveler", permissions=(Permission.CREATE,))
    draft_id, requested = _owned_changes_requested_draft(client, store)
    edit_url = f"/portal/review/{draft_id}/edit"
    assert client.get(edit_url, headers=traveler).status_code == 200

    original_authorize = store.authorize_portal_correction
    peer_approved = False
    state_after_peer: tuple[object, ...] | None = None

    def approve_after_preliminary_check(
        target_draft_id: str, *, auth_context: http_service.PlannerAuthContext
    ):
        nonlocal peer_approved, state_after_peer
        authorized_draft = original_authorize(target_draft_id, auth_context=auth_context)
        if not peer_approved:
            peer_approved = True
            peer = PlannerProposalStore(state_path=state_path)
            peer.apply_manager_review_action(
                requested.review_id,
                action=http_service.ReviewAction.APPROVE,
                actor_id="manager",
                rationale="Approved as submitted.",
            )
            state_after_peer = _correction_state(state_path, draft_id)
        return authorized_draft

    monkeypatch.setattr(store, "authorize_portal_correction", approve_after_preliminary_check)
    response = client.post(
        edit_url,
        headers=traveler,
        data={**_portal_form_payload(), "traveler_name": _CORRECTED_TRAVELER},
    )

    assert peer_approved
    assert state_after_peer is not None
    assert response.status_code == 409
    assert _correction_state(state_path, draft_id) == state_after_peer
    assert state_after_peer[1].status is http_service.ReviewStatus.APPROVED
    in_memory = store.lookup_portal_draft(draft_id)
    assert in_memory is not None
    assert in_memory.answers["traveler_name"] != _CORRECTED_TRAVELER


def test_draft_correction_rejects_invalid_utf8_body(monkeypatch, tmp_path) -> None:
    _set_bootstrap_runtime_env(monkeypatch)
    state_path = tmp_path / "invalid-utf8.sqlite3"
    store = PlannerProposalStore(state_path=state_path)
    client = TestClient(create_app(store))
    traveler = _bootstrap_auth_header(subject="traveler", permissions=(Permission.CREATE,))
    draft_id, _ = _owned_changes_requested_draft(client, store)
    before = _correction_state(state_path, draft_id)

    response = client.post(
        f"/portal/review/{draft_id}/edit",
        headers={**traveler, "Content-Type": "application/x-www-form-urlencoded"},
        content=b"traveler_name=\xff\xfe",
    )

    assert response.status_code == 400
    assert _correction_state(state_path, draft_id) == before


def test_draft_correction_submit_rejects_intervening_approval(monkeypatch, tmp_path) -> None:
    """Post-edit submission must reject with 409 if the review was approved meanwhile."""

    _set_bootstrap_runtime_env(monkeypatch)
    state_path = tmp_path / "stale-submit.sqlite3"
    store = PlannerProposalStore(state_path=state_path)
    client = TestClient(create_app(store))
    traveler = _bootstrap_auth_header(subject="traveler", permissions=(Permission.CREATE,))
    draft_id, requested = _owned_changes_requested_draft(client, store)
    edit_url = f"/portal/review/{draft_id}/edit"

    edited = client.post(
        edit_url,
        headers=traveler,
        data={**_portal_form_payload(), "traveler_name": _CORRECTED_TRAVELER},
        follow_redirects=False,
    )
    assert edited.status_code == 303

    peer = PlannerProposalStore(state_path=state_path)
    peer.apply_manager_review_action(
        requested.review_id,
        action=http_service.ReviewAction.APPROVE,
        actor_id="manager",
        rationale="Approved original submission.",
    )
    before_state = _correction_state(state_path, draft_id)
    before_store = PlannerProposalStore(state_path=state_path)
    before_proposals = dict(before_store.proposals_by_execution_id)
    before_plans = dict(before_store.plans_by_trip_id)

    submit_calls: list[object] = []
    original_submit = http_service.submit_proposal

    def track_submit(*args, **kwargs):
        submit_calls.append((args, kwargs))
        return original_submit(*args, **kwargs)

    monkeypatch.setattr(http_service, "submit_proposal", track_submit)
    response = client.post(f"/portal/review/{draft_id}/submit", headers=traveler)

    assert response.status_code == 409
    assert submit_calls == []
    assert _correction_state(state_path, draft_id) == before_state
    after_store = PlannerProposalStore(state_path=state_path)
    assert after_store.proposals_by_execution_id == before_proposals
    assert after_store.plans_by_trip_id == before_plans
    stored_review = after_store.lookup_manager_review_for_draft(draft_id)
    assert stored_review is not None
    assert stored_review.status is http_service.ReviewStatus.APPROVED
    assert stored_review.trip_plan.traveler_name == "Alex Rivera"


def test_draft_correction_rolls_back_on_persistence_failure(monkeypatch, tmp_path) -> None:
    """Failed persistence rolls back both draft answers and audit log events."""

    _set_bootstrap_runtime_env(monkeypatch)
    state_path = tmp_path / "rollback.sqlite3"
    store = PlannerProposalStore(state_path=state_path)
    client = TestClient(create_app(store))
    traveler = _bootstrap_auth_header(subject="traveler", permissions=(Permission.CREATE,))
    draft_id, _ = _owned_changes_requested_draft(client, store)
    before_draft = store.lookup_portal_draft(draft_id)
    before_audit_events = list(store.security.audit_log.events)
    before_persisted = _correction_state(state_path, draft_id)
    assert before_draft is not None and store.store is not None

    def fail_save_snapshot(*_args, **_kwargs) -> None:
        raise RuntimeError("disk full")

    monkeypatch.setattr(store.store, "save_snapshot", fail_save_snapshot)
    with pytest.raises(RuntimeError, match="disk full"):
        client.post(
            f"/portal/review/{draft_id}/edit",
            headers=traveler,
            data={**_portal_form_payload(), "traveler_name": _CORRECTED_TRAVELER},
        )

    assert store.lookup_portal_draft(draft_id) == before_draft
    assert store.security.audit_log.events == before_audit_events
    assert _correction_state(state_path, draft_id) == before_persisted


@pytest.mark.parametrize("intervening_edit", [True, False], ids=["edited", "unchanged"])
def test_draft_correction_submit_rejects_answers_changed_at_boundary(
    monkeypatch, tmp_path, intervening_edit: bool
) -> None:
    """A correction saved after the review was computed is never submitted stale."""

    _set_bootstrap_runtime_env(monkeypatch)
    state_path = tmp_path / "boundary.sqlite3"
    store = PlannerProposalStore(state_path=state_path)
    client = TestClient(create_app(store))
    traveler = _bootstrap_auth_header(subject="traveler", permissions=(Permission.CREATE,))
    draft_id, requested = _owned_changes_requested_draft(client, store)
    edit_url = f"/portal/review/{draft_id}/edit"
    assert (
        client.post(
            edit_url,
            headers=traveler,
            data={**_portal_form_payload(), "traveler_name": _CORRECTED_TRAVELER},
            follow_redirects=False,
        ).status_code
        == 303
    )
    peer_client = TestClient(create_app(PlannerProposalStore(state_path=state_path)))
    original_complete = store.complete_portal_submission
    paused: list[tuple[object, ...]] = []

    def edit_then_complete(review, submission_request, *, auth_context=None):
        # The review was computed from the first correction; a second lands now.
        assert review.answers["traveler_name"] == _CORRECTED_TRAVELER
        if intervening_edit:
            second = peer_client.post(
                edit_url,
                headers=traveler,
                data={**_portal_form_payload(), "traveler_name": "Sam Second"},
                follow_redirects=False,
            )
            assert second.status_code == 303
        paused.append(_correction_state(state_path, draft_id))
        return original_complete(review, submission_request, auth_context=auth_context)

    monkeypatch.setattr(store, "complete_portal_submission", edit_then_complete)
    before_proposals = dict(PlannerProposalStore(state_path=state_path).proposals_by_execution_id)
    response = client.post(f"/portal/review/{draft_id}/submit", headers=traveler)

    assert len(paused) == 1
    after_store = PlannerProposalStore(state_path=state_path)
    review = after_store.lookup_manager_review_for_draft(draft_id)
    assert review is not None
    if intervening_edit:
        assert response.status_code == 409
        assert _correction_state(state_path, draft_id) == paused[0]
        assert after_store.proposals_by_execution_id == before_proposals
        assert review == requested
    else:
        assert response.status_code == 200
        assert after_store.proposals_by_execution_id != before_proposals
        submitted = after_store.lookup_portal_draft(draft_id)
        assert submitted is not None and submitted.submission_response is not None
        execution_id = submitted.submission_response.result_payload["execution_id"]
        stored = after_store.lookup_submission(execution_id)
        assert stored is not None and stored.trip_plan.traveler_name == _CORRECTED_TRAVELER
        assert review.review_id == requested.review_id
        assert review.status is http_service.ReviewStatus.PENDING_MANAGER_REVIEW
        assert review.trip_plan.traveler_name == _CORRECTED_TRAVELER


def test_draft_correction_resubmission_rolls_back_on_persistence_failure(
    monkeypatch, tmp_path
) -> None:
    """A failed combined commit leaves memory and disk unchanged; a retry completes it."""

    _set_bootstrap_runtime_env(monkeypatch)
    state_path = tmp_path / "resubmit-rollback.sqlite3"
    store = PlannerProposalStore(state_path=state_path)
    client = TestClient(create_app(store))
    traveler = _bootstrap_auth_header(subject="traveler", permissions=(Permission.CREATE,))
    draft_id, requested = _owned_changes_requested_draft(client, store)
    assert (
        client.post(
            f"/portal/review/{draft_id}/edit",
            headers=traveler,
            data={**_portal_form_payload(), "traveler_name": _CORRECTED_TRAVELER},
            follow_redirects=False,
        ).status_code
        == 303
    )
    assert store.store is not None
    before_draft = store.lookup_portal_draft(draft_id)
    before_proposals = dict(store.proposals_by_execution_id)
    before_plans = dict(store.plans_by_trip_id)
    before_audit = list(store.security.audit_log.events)
    before_pending = list(store.pending_audit_events)
    before_persisted = _correction_state(state_path, draft_id)
    original_save = store.store.save_snapshot
    failed_saves: list[object] = []

    def fail_when_review_refreshed(snapshot, *, replace: bool = False) -> None:
        # Earlier partial saves (proposal, draft response) would succeed; only the
        # snapshot carrying the refreshed review fails, as in a mid-sequence crash.
        status = snapshot["manager_reviews"][requested.review_id]["status"]
        if status != http_service.ReviewStatus.CHANGES_REQUESTED.value:
            failed_saves.append(snapshot)
            raise RuntimeError("disk full")
        original_save(snapshot, replace=replace)

    monkeypatch.setattr(store.store, "save_snapshot", fail_when_review_refreshed)
    with pytest.raises(RuntimeError, match="disk full"):
        client.post(f"/portal/review/{draft_id}/submit", headers=traveler)

    assert len(failed_saves) == 1
    assert store.lookup_manager_review_for_draft(draft_id) == requested
    assert store.lookup_portal_draft(draft_id) == before_draft
    assert store.proposals_by_execution_id == before_proposals
    assert store.plans_by_trip_id == before_plans
    assert store.security.audit_log.events == before_audit
    assert store.pending_audit_events == before_pending
    assert _correction_state(state_path, draft_id) == before_persisted

    monkeypatch.setattr(store.store, "save_snapshot", original_save)
    assert client.post(f"/portal/review/{draft_id}/submit", headers=traveler).status_code == 200
    reloaded = PlannerProposalStore(state_path=state_path)
    refreshed = reloaded.lookup_manager_review_for_draft(draft_id)
    assert refreshed is not None
    assert refreshed.review_id == requested.review_id
    assert refreshed.status is http_service.ReviewStatus.PENDING_MANAGER_REVIEW
    assert refreshed.trip_plan.traveler_name == _CORRECTED_TRAVELER
    persisted_draft = reloaded.lookup_portal_draft(draft_id)
    assert persisted_draft is not None and persisted_draft.submission_response is not None
    execution_id = persisted_draft.submission_response.result_payload["execution_id"]
    assert reloaded.lookup_submission(execution_id) is not None
    assert refreshed == store.lookup_manager_review_for_draft(draft_id)


def test_create_manager_review_rolls_back_refresh_on_persistence_failure(
    monkeypatch, tmp_path
) -> None:
    _set_bootstrap_runtime_env(monkeypatch)
    state_path = tmp_path / "review-rollback.sqlite3"
    store = PlannerProposalStore(state_path=state_path)
    client = TestClient(create_app(store))
    traveler = _bootstrap_auth_header(subject="traveler", permissions=(Permission.CREATE,))
    draft_id, requested = _owned_changes_requested_draft(client, store)
    client.post(
        f"/portal/review/{draft_id}/edit",
        headers=traveler,
        data={**_portal_form_payload(), "traveler_name": _CORRECTED_TRAVELER},
    )
    draft = store.lookup_portal_draft(draft_id)
    assert draft is not None and store.store is not None
    review = http_service.portal_review_state_for_persisted_draft(
        draft,
        store,
        required_fields=http_service._PORTAL_REQUIRED_FIELDS,
        canonical_payload_builder=http_service._canonical_payload_from_answers,
    )
    before_audit = list(store.security.audit_log.events)
    original_save = store.store.save_snapshot

    def fail_save_snapshot(*_args, **_kwargs) -> None:
        raise RuntimeError("disk full")

    monkeypatch.setattr(store.store, "save_snapshot", fail_save_snapshot)
    with pytest.raises(RuntimeError, match="disk full"):
        store.create_manager_review(review)

    assert store.lookup_manager_review_for_draft(draft_id) == requested
    assert store.security.audit_log.events == before_audit
    monkeypatch.setattr(store.store, "save_snapshot", original_save)
    refreshed = store.create_manager_review(review)
    assert refreshed.status is http_service.ReviewStatus.PENDING_MANAGER_REVIEW
    assert (
        PlannerProposalStore(state_path=state_path).lookup_manager_review_for_draft(draft_id)
        == refreshed
    )


def test_create_manager_review_commit_survives_failed_readback(monkeypatch, tmp_path) -> None:
    _set_bootstrap_runtime_env(monkeypatch)
    state_path = tmp_path / "review-readback.sqlite3"
    store = PlannerProposalStore(state_path=state_path)
    client = TestClient(create_app(store))
    traveler = _bootstrap_auth_header(subject="traveler", permissions=(Permission.CREATE,))
    draft_id, requested = _owned_changes_requested_draft(client, store)
    edit = client.post(
        f"/portal/review/{draft_id}/edit",
        headers=traveler,
        data={**_portal_form_payload(), "traveler_name": _CORRECTED_TRAVELER},
        follow_redirects=False,
    )
    assert edit.status_code == 303
    draft = store.lookup_portal_draft(draft_id)
    assert draft is not None and store.store is not None
    review = http_service.portal_review_state_for_persisted_draft(
        draft,
        store,
        required_fields=http_service._PORTAL_REQUIRED_FIELDS,
        canonical_payload_builder=http_service._canonical_payload_from_answers,
    )
    before_audit = list(store.security.audit_log.events)
    original_save = store.store.save_snapshot
    original_load = store.store.load_snapshot
    saved = False

    def save_snapshot(snapshot, *, replace: bool = False) -> None:
        nonlocal saved
        original_save(snapshot, replace=replace)
        saved = True

    def load_snapshot():
        if saved:
            raise RuntimeError("readback unavailable after commit")
        return original_load()

    monkeypatch.setattr(store.store, "save_snapshot", save_snapshot)
    monkeypatch.setattr(store.store, "load_snapshot", load_snapshot)
    refreshed = store.create_manager_review(review)

    assert saved
    assert refreshed.review_id == requested.review_id
    assert refreshed.status is http_service.ReviewStatus.PENDING_MANAGER_REVIEW
    assert refreshed.trip_plan.traveler_name == _CORRECTED_TRAVELER
    assert store.manager_reviews.lookup_by_draft(draft_id) == refreshed
    *prior_events, submitted = store.security.audit_log.events
    assert prior_events == before_audit
    assert submitted.outcome == "submitted_for_manager_review"
    assert submitted.subject == refreshed.review_id

    reloaded = PlannerProposalStore(state_path=state_path)
    assert reloaded.lookup_manager_review_for_draft(draft_id) == refreshed
    assert reloaded.security.audit_log.events == [*before_audit, submitted]


def test_cache_review_artifacts_discards_stale_answer_snapshot(tmp_path) -> None:
    state_path = tmp_path / "stale-cache.sqlite3"
    store = PlannerProposalStore(state_path=state_path)
    draft = store.save_portal_draft(_portal_form_payload())

    def review_for(current):
        return http_service.portal_review_state_for_persisted_draft(
            current,
            store,
            required_fields=http_service._PORTAL_REQUIRED_FIELDS,
            canonical_payload_builder=http_service._canonical_payload_from_answers,
        )

    stale_review = review_for(draft)
    assert stale_review.artifacts
    # A correction lands after the review (and its artifacts) were computed.
    store.portal_drafts_by_id[draft.draft_id] = replace(
        draft, answers={**draft.answers, "traveler_name": _CORRECTED_TRAVELER}
    )
    store._persist_state()
    before = PlannerProposalStore(state_path=state_path).lookup_portal_draft(draft.draft_id)

    assert store.cache_review_artifacts(stale_review) is None
    assert PlannerProposalStore(state_path=state_path).lookup_portal_draft(draft.draft_id) == before
    current = store.lookup_portal_draft(draft.draft_id)
    assert current is not None and current.cached_artifacts == {}
    cached = store.cache_review_artifacts(review_for(current))
    assert cached is not None and set(cached.cached_artifacts) == set(stale_review.artifacts)


def _review_revision_from_page(page: str) -> str:
    match = re.search(r'name="review_revision" value="([^"]+)"', page)
    assert match is not None
    return html.unescape(match.group(1))


def test_manager_decision_rejects_stale_review_revision(monkeypatch, tmp_path) -> None:
    """A decision made on the pre-resubmission page cannot land on the corrected review."""

    _set_bootstrap_runtime_env(monkeypatch)
    state_path = tmp_path / "stale-decision.sqlite3"
    store = PlannerProposalStore(state_path=state_path)
    client = TestClient(create_app(store))
    traveler = _bootstrap_auth_header(subject="traveler", permissions=(Permission.CREATE,))
    manager = _bootstrap_auth_header(
        subject="manager", permissions=(Permission.VIEW, Permission.APPROVE)
    )
    draft_id, requested = _owned_changes_requested_draft(client, store)
    detail_url = f"/portal/manager/reviews/{requested.review_id}"
    stale_revision = _review_revision_from_page(client.get(detail_url, headers=manager).text)

    edit = client.post(
        f"/portal/review/{draft_id}/edit",
        headers=traveler,
        data={**_portal_form_payload(), "traveler_name": _CORRECTED_TRAVELER},
        follow_redirects=False,
    )
    assert edit.status_code == 303
    assert client.post(f"/portal/review/{draft_id}/submit", headers=traveler).status_code == 200
    resubmitted = store.lookup_manager_review_for_draft(draft_id)
    assert resubmitted is not None
    assert resubmitted.status is http_service.ReviewStatus.PENDING_MANAGER_REVIEW
    assert resubmitted.trip_plan.traveler_name == _CORRECTED_TRAVELER
    before_state = _correction_state(state_path, draft_id)
    before_audit = list(store.security.audit_log.events)
    before_pending = list(store.pending_audit_events)

    stale = client.post(
        f"{detail_url}/decision",
        headers=manager,
        data={"action": "reject", "rationale": "Old page.", "review_revision": stale_revision},
        follow_redirects=False,
    )

    assert stale.status_code == 409
    assert "changed after you opened it" in stale.text
    assert store.lookup_manager_review_for_draft(draft_id) == resubmitted
    assert store.security.audit_log.events == before_audit
    assert store.pending_audit_events == before_pending
    assert _correction_state(state_path, draft_id) == before_state

    current_revision = _review_revision_from_page(client.get(detail_url, headers=manager).text)
    assert current_revision != stale_revision
    fresh = client.post(
        f"{detail_url}/decision",
        headers=manager,
        data={"action": "approve", "rationale": "Fixed.", "review_revision": current_revision},
        follow_redirects=False,
    )
    assert fresh.status_code == 303
    approved = store.lookup_manager_review_for_draft(draft_id)
    assert approved is not None and approved.status is http_service.ReviewStatus.APPROVED


def test_manager_decision_rejects_missing_review_revision(monkeypatch, tmp_path) -> None:
    _set_bootstrap_runtime_env(monkeypatch)
    state_path = tmp_path / "missing-revision.sqlite3"
    store = PlannerProposalStore(state_path=state_path)
    client = TestClient(create_app(store))
    review = _seed_manager_review(store, status=http_service.ReviewStatus.PENDING_MANAGER_REVIEW)
    manager = _bootstrap_auth_header(
        subject="manager", permissions=(Permission.VIEW, Permission.APPROVE)
    )
    detail_url = f"/portal/manager/reviews/{review.review_id}"
    before = store.lookup_manager_review(review.review_id)
    before_audit = list(store.security.audit_log.events)
    before_pending = list(store.pending_audit_events)

    response = client.post(
        f"{detail_url}/decision",
        headers=manager,
        data={"action": "approve", "rationale": "No revision token."},
        follow_redirects=False,
    )

    assert response.status_code == 409
    assert "changed after you opened it" in response.text
    assert store.lookup_manager_review(review.review_id) == before
    assert store.security.audit_log.events == before_audit
    assert store.pending_audit_events == before_pending


def test_refresh_changes_requested_review_preserves_identity() -> None:
    review = _seed_manager_review(
        PlannerProposalStore(),
        draft_id="draft-resubmit",
        review_id="rev-resubmit",
        status=http_service.ReviewStatus.PENDING_MANAGER_REVIEW,
    )
    requested = apply_review_action(
        review,
        action=http_service.ReviewAction.REQUEST_CHANGES,
        actor_id="manager",
        rationale="Correct the traveler name.",
    )
    corrected_plan = requested.trip_plan.model_copy(update={"traveler_name": _CORRECTED_TRAVELER})
    snapshot = requested.policy_snapshot.model_copy(deep=True)
    snapshot.versioning.policy_version = "post-correction"
    result = requested.policy_result.model_copy(update={"policy_version": "post-correction"})
    refreshed = refresh_changes_requested_review(
        requested,
        draft_id=requested.draft_id,
        trip_plan=corrected_plan,
        policy_snapshot=snapshot,
        policy_result=result,
    )

    assert refreshed.review_id == requested.review_id
    assert refreshed.submitted_at == requested.submitted_at
    assert refreshed.status is http_service.ReviewStatus.PENDING_MANAGER_REVIEW
    assert refreshed.trip_plan.traveler_name == _CORRECTED_TRAVELER
    assert refreshed.trip_plan.approval_history == requested.trip_plan.approval_history
    assert refreshed.trip_plan.approval_history[-1].justification == "Correct the traveler name."
    assert refreshed.policy_snapshot == snapshot
    assert refreshed.policy_result == result
    assert refreshed.history[:-1] == requested.history
    assert refreshed.history[-1].event_type == "resubmitted"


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
        draft_id=before.draft_id, trip_plan=plan, policy_snapshot=snapshot, policy_result=result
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
        for key in ("trip_id", "proposal_id", "proposal_version", "execution_id", "correlation_id"):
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
        detail_url = f"/portal/manager/reviews/{pending['review_id']}"
        current_revision = _review_revision_from_page(client.get(detail_url, headers=manager).text)
        decided = client.post(
            f"{detail_url}/decision",
            headers=manager,
            data={
                "action": action,
                "rationale": rationale,
                "review_revision": current_revision,
            },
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
