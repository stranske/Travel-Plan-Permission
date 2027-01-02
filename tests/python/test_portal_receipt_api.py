"""Real ASGI/auth/persistence contract for owner-scoped portal receipts."""

import html
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from importlib.util import find_spec
from threading import Barrier
from unittest.mock import Mock

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from travel_plan_permission import audit
from travel_plan_permission.http_service import PlannerProposalStore, create_app
from travel_plan_permission.persistence.postgres_store import PostgresPortalStateStore
from travel_plan_permission.planner_auth import mint_bootstrap_token
from travel_plan_permission.planner_client import (
    PlannerHttpError,
    PlannerJsonResponse,
    TravelPlanPermissionClient,
)
from travel_plan_permission.policy_api import (
    PlannerProposalSubmissionRequest,
    acceptable_proposal_execution_ids,
    submit_proposal,
)
from travel_plan_permission.security import AuditEventType, Permission

from .portal_postgres_fixtures import configure_resolved_portal_backend
from .test_http_service import (
    AUTH_HEADER,
    _expense_form_payload,
    _portal_form_payload,
    _set_bootstrap_runtime_env,
    _set_runtime_env,
)

BASE = "/api/planner/portal-handoffs"
RECEIPT_SQLITE_FILENAME = "receipts.sqlite3"


def auth(
    subject="traveler-a",
    permissions=(Permission.VIEW, Permission.CREATE),
    provider="google",
):
    token = mint_bootstrap_token(
        subject=subject,
        permissions=permissions,
        provider=provider,
        secret="bootstrap-secret-123",
        expires_in_seconds=600,
    )
    return {"Authorization": f"Bearer {token}"}


def _receipt_client(store, **kwargs):
    # Match Uvicorn's preferred loop when its standard extras are installed.
    # uvloop also avoids asyncio's socket-based cross-thread wakeup, which can
    # stall in-process ASGI requests in environments restricting socket writes.
    return TestClient(
        create_app(store),
        backend_options={"use_uvloop": find_spec("uvloop") is not None},
        **kwargs,
    )


def _receipt_store_path(tmp_path):
    return tmp_path / RECEIPT_SQLITE_FILENAME


@pytest.fixture
def app_client(monkeypatch, tmp_path):
    _set_bootstrap_runtime_env(monkeypatch)
    configure_resolved_portal_backend(monkeypatch, None)
    store = PlannerProposalStore(state_path=_receipt_store_path(tmp_path))
    try:
        yield _receipt_client(store), store
    finally:
        store.close()


@pytest.fixture
def portal_authority_client(portal_service_factory, monkeypatch):
    """Receipt HTTP client backed by the shared SQLite/PostgreSQL service factory."""

    _set_bootstrap_runtime_env(monkeypatch)
    store = portal_service_factory()
    backend = "postgres" if isinstance(store.store, PostgresPortalStateStore) else "sqlite"
    return _receipt_client(store), store, backend, portal_service_factory


def payload(**updates):
    return {
        "handoff_id": "handoff-123",
        "snapshot_version": "trip-v7",
        "answers": _portal_form_payload(),
        **updates,
    }


def prepare(client, **updates):
    result = client.post(BASE, json=payload(**updates), headers=auth())
    assert result.status_code == 200, result.text
    return result.json()


def lookup(client, headers=None, version="trip-v7", handoff="handoff-123"):
    return client.get(
        f"{BASE}/{handoff}",
        params={"snapshot_version": version},
        headers=headers or auth(),
    )


def test_real_submission_manager_decision_and_restart(portal_authority_client, tmp_path):
    client, store, backend, service_factory = portal_authority_client
    prepared = prepare(client)
    assert prepared["state"] == "prepared"
    assert all(
        prepared[k] is None
        for k in ("request_id", "execution_id", "review_id", "decision", "submitted_at")
    )
    assert store.list_manager_reviews() == []
    draft_id = prepared["draft_id"]
    submitted = client.post(f"/portal/review/{draft_id}/submit", headers=auth())
    assert submitted.status_code == 200, submitted.text
    pending = lookup(client).json()
    assert pending["state"] == "pending_review", "submission must use the persisted manager queue"
    assert pending["request_id"] and pending["execution_id"] and pending["submitted_at"]
    review_id = pending["review_id"]
    assert store.lookup_manager_review(review_id).draft_id == draft_id
    decision = client.post(
        f"/portal/manager/reviews/{review_id}/decision",
        headers=auth("manager", (Permission.APPROVE,)),
        data={"action": "approve", "rationale": "Authorized real-app approval"},
        follow_redirects=False,
    )
    assert decision.status_code == 303, decision.text
    recorded = lookup(client).json()
    assert recorded["state"] == "decision_recorded" and recorded["decision"] == "approved"
    assert recorded["decision_at"]
    store.close()
    if backend == "sqlite":
        assert store.state_path == tmp_path / "portal.sqlite3"
        reloaded = PlannerProposalStore(state_path=store.state_path)
    else:
        reloaded = service_factory()
    try:
        restarted = lookup(_receipt_client(reloaded)).json()
        assert {k: v for k, v in restarted.items() if k != "observed_at"} == {
            k: v for k, v in recorded.items() if k != "observed_at"
        }
    finally:
        reloaded.close()


def test_concurrent_manager_decisions_preserve_portal_authority(portal_authority_client):
    """Two service_factory() instances must serialize manager writes without losing either decision."""
    client_a, store_a, _backend, service_factory = portal_authority_client
    store_b = service_factory()
    client_b = _receipt_client(store_b)
    receipts = []
    for handoff in ("handoff-concurrent-a", "handoff-concurrent-b"):
        draft = prepare(client_a, handoff_id=handoff)
        submit = client_a.post(f"/portal/review/{draft['draft_id']}/submit", headers=auth())
        assert submit.status_code == 200, submit.text
        receipts.append(lookup(client_a, handoff=handoff).json())

    decisions = [
        (client_a, receipts[0], "approve", "First concurrent approval"),
        (client_b, receipts[1], "reject", "Second concurrent rejection"),
    ]
    write_barrier = Barrier(2)
    first_in_write = threading.Event()
    second_at_write = threading.Event()
    release_first = threading.Event()
    in_write_a = False
    in_write_b = False
    lock_held_by_a = False
    overlapped = False

    original_apply_a = store_a.apply_manager_review_action
    original_apply_b = store_b.apply_manager_review_action
    original_op_a = store_a.store.service_operation
    original_op_b = store_b.store.service_operation

    def wrapped_apply_a(*args, **kwargs):
        nonlocal in_write_a
        write_barrier.wait(timeout=10)
        in_write_a = True
        try:
            return original_apply_a(*args, **kwargs)
        finally:
            in_write_a = False

    def wrapped_apply_b(*args, **kwargs):
        nonlocal in_write_b
        write_barrier.wait(timeout=10)
        in_write_b = True
        try:
            return original_apply_b(*args, **kwargs)
        finally:
            in_write_b = False

    @contextmanager
    def first_holds_write_lock():
        nonlocal lock_held_by_a
        if not in_write_a:
            with original_op_a():
                yield
            return
        with original_op_a():
            lock_held_by_a = True
            first_in_write.set()
            try:
                assert second_at_write.wait(timeout=10), "second decision never contended for lock"
                if _backend == "postgres":
                    assert release_first.wait(
                        timeout=20
                    ), "observer did not release the first decision"
                else:
                    time.sleep(0.05)
                yield
            finally:
                lock_held_by_a = False

    @contextmanager
    def second_contends_for_write_lock():
        nonlocal overlapped
        if not in_write_b:
            with original_op_b():
                yield
            return
        assert first_in_write.wait(timeout=10), "first decision never acquired lock"
        second_at_write.set()
        with original_op_b():
            if lock_held_by_a:
                overlapped = True
            yield

    store_a.apply_manager_review_action = wrapped_apply_a
    store_b.apply_manager_review_action = wrapped_apply_b
    store_a.store.service_operation = first_holds_write_lock
    store_b.store.service_operation = second_contends_for_write_lock

    if _backend == "postgres":
        import psycopg

        assert isinstance(store_a.store, PostgresPortalStateStore)
        assert isinstance(store_b.store, PostgresPortalStateStore)
        first_pid = store_a.store._connection().info.backend_pid
        second_pid = store_b.store._connection().info.backend_pid
        assert first_pid != second_pid

        def assert_advisory_lock_wait():
            assert second_at_write.wait(
                timeout=10
            ), "second decision never reached service_operation"
            with psycopg.connect(
                store_a.store.database_url,
                autocommit=True,
                options="-c statement_timeout=1000",
            ) as observer:
                deadline = time.monotonic() + 5
                while time.monotonic() < deadline:
                    if observer.execute(
                        """
                        SELECT 1 FROM pg_locks
                        WHERE pid = %s AND locktype = 'advisory' AND NOT granted
                          AND %s = ANY(pg_blocking_pids(pid))
                        """,
                        (second_pid, first_pid),
                    ).fetchone():
                        return
                    time.sleep(0.02)
            pytest.fail(
                f"PostgreSQL session {second_pid} never waited for the advisory "
                f"lock held by session {first_pid}"
            )

    def post_decision(client, receipt, action, rationale):
        return client.post(
            f"/portal/manager/reviews/{receipt['review_id']}/decision",
            headers=auth("manager", (Permission.APPROVE,)),
            data={"action": action, "rationale": rationale},
            follow_redirects=False,
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [
            pool.submit(post_decision, client, receipt, action, rationale)
            for client, receipt, action, rationale in decisions
        ]
        if _backend == "postgres":
            try:
                assert_advisory_lock_wait()
            finally:
                release_first.set()
        responses = [future.result(timeout=30) for future in futures]
    assert all(response.status_code == 303 for response in responses), [r.text for r in responses]
    assert first_in_write.is_set() and second_at_write.is_set()
    assert not overlapped, "second service entered service_operation while first held the lock"

    store_a.close()
    store_b.close()
    reloaded = service_factory()
    restarted = _receipt_client(reloaded)

    def assert_recorded(handoff, receipt, action, rationale):
        expected = {"approve": "approved", "reject": "rejected"}[action]
        recorded = lookup(restarted, handoff=handoff).json()
        assert recorded["state"] == "decision_recorded"
        assert recorded["decision"] == expected
        execution = receipt["execution_id"]
        stored = reloaded.lookup_submission(execution)
        status = _planner(restarted).poll_status(
            proposal_id=stored.request.proposal_id, execution_id=execution
        )
        history = status.proposal_status.approval_history
        assert len(history) == 1
        assert history[0].approver_id == "manager"
        assert history[0].level == "manager"
        assert history[0].justification == rationale
        assert history[0].outcome == expected

    assert_recorded("handoff-concurrent-a", receipts[0], "approve", "First concurrent approval")
    assert_recorded("handoff-concurrent-b", receipts[1], "reject", "Second concurrent rejection")


@pytest.mark.parametrize("decision", ["reject", "request_changes"])
def test_decision_is_not_reset_by_submission_retry(app_client, decision):
    client, store = app_client
    draft = prepare(client)
    url = f"/portal/review/{draft['draft_id']}/submit"
    assert client.post(url, headers=auth()).status_code == 200
    pending = lookup(client).json()
    response = client.post(
        f"/portal/manager/reviews/{pending['review_id']}/decision",
        headers=auth("manager", (Permission.APPROVE,)),
        data={"action": decision, "rationale": "Recorded decision"},
        follow_redirects=False,
    )
    assert response.status_code == 303
    before = lookup(client).json()
    assert client.post(url, headers=auth()).status_code == 200
    after = lookup(client).json()
    assert after["decision"] == before["decision"], "retry must preserve the recorded decision"
    assert after["decision_at"] == before["decision_at"]
    assert len(store.list_manager_reviews()) == 1


@pytest.mark.parametrize(
    ("linkage_key", "evict_before_reopen"),
    [
        ("review_id", False),
        ("request_id", False),
        ("draft_id", False),
        ("request_id", True),
    ],
    ids=["manager-review", "submission-request", "portal-draft", "evicted-submission"],
)
def test_expense_portal_approval_access_survives_reopen(
    linkage_key,
    evict_before_reopen,
    tmp_path,
    monkeypatch,
) -> None:
    _set_bootstrap_runtime_env(monkeypatch)
    configure_resolved_portal_backend(monkeypatch, None)
    receipt = tmp_path / "receipts" / "hotel-folio.pdf"
    receipt.parent.mkdir(parents=True, exist_ok=True)
    receipt.write_bytes(b"fixture receipt")
    monkeypatch.setenv("TPP_RECEIPT_MODE", "local-reference")
    monkeypatch.setenv("TPP_RECEIPT_ROOT", str(tmp_path))

    store = PlannerProposalStore(state_path=_receipt_store_path(tmp_path))
    client = _receipt_client(store)
    if evict_before_reopen:
        draft_id = _create_ordinary_draft(client)
    else:
        draft_id = prepare(client)["draft_id"]
    assert client.post(f"/portal/review/{draft_id}/submit", headers=auth()).status_code == 200
    manager_review = store.lookup_manager_review_for_draft(draft_id)
    assert manager_review is not None
    review_id = manager_review.review_id
    submitted_draft = store.lookup_portal_draft(draft_id)
    assert submitted_draft is not None and submitted_draft.submission_response is not None
    linkage_id = {
        "review_id": review_id,
        "request_id": submitted_draft.submission_response.request_id,
        "draft_id": draft_id,
    }[linkage_key]
    assert linkage_id
    assert (
        client.post(
            f"/portal/manager/reviews/{review_id}/decision",
            headers=auth("manager", (Permission.APPROVE,)),
            data={"action": "approve", "rationale": "Approved for expense linkage test."},
            follow_redirects=False,
        ).status_code
        == 303
    )

    approved_review = store.manager_reviews.reviews_by_id[review_id]
    owner_payload = {
        **_expense_form_payload(),
        "approved_request_id": linkage_id,
        "traveler_name": approved_review.trip_plan.traveler_name,
        "trip_id": approved_review.trip_plan.trip_id,
    }
    owner_save = client.post(
        "/portal/expenses/review",
        data=owner_payload,
        headers=auth(),
        follow_redirects=False,
    )
    assert owner_save.status_code == 303, html.unescape(owner_save.text)
    expense_draft_id = owner_save.headers["location"].rstrip("/").split("/")[-1]
    expense_url = f"/portal/expenses/{expense_draft_id}"
    csv_url = f"{expense_url}/artifacts/expense-csv"
    xlsx_url = f"{expense_url}/artifacts/expense-xlsx"

    if evict_before_reopen:
        monkeypatch.setattr("travel_plan_permission.http_service._PORTAL_MAX_DRAFTS", 1)
        store.save_portal_draft({"traveler_name": "Replacement traveler"})
        assert store.lookup_portal_draft(draft_id) is None
        assert store.lookup_evicted_submission_draft_id(linkage_id) == draft_id

    foreign = auth("traveler-b", (Permission.VIEW, Permission.CREATE, Permission.EXPORT))
    for url in (expense_url, csv_url, xlsx_url):
        response = client.get(url, headers=foreign)
        assert response.status_code == 404, url

    store.close()
    reloaded = PlannerProposalStore(state_path=_receipt_store_path(tmp_path))
    reloaded_client = _receipt_client(reloaded)
    foreign_payload = {
        **owner_payload,
        "traveler_name": "Foreign traveler label",
        "trip_id": "TRIP-FOREIGN",
    }
    blocked = reloaded_client.post(
        "/portal/expenses/review",
        data=foreign_payload,
        headers=foreign,
    )
    unknown_id = "REQ-UNKNOWN"
    unknown = reloaded_client.post(
        "/portal/expenses/review",
        data={**foreign_payload, "approved_request_id": unknown_id},
        headers=foreign,
    )
    assert blocked.status_code == 404
    assert unknown.status_code == 404
    assert blocked.text.replace(linkage_id, unknown_id) == unknown.text
    blocked_body = html.unescape(blocked.text)
    assert (
        f"Approved request id '{linkage_id}' was not found in the manager-review or "
        "exception-request stores." in blocked_body
    )
    assert approved_review.trip_plan.traveler_name not in blocked_body
    assert approved_review.trip_plan.trip_id not in blocked_body

    approver = auth("manager", (Permission.VIEW, Permission.APPROVE))
    detail = reloaded_client.get(expense_url, headers=approver)
    assert detail.status_code == 200
    assert csv_url in detail.text

    finance = auth("finance", (Permission.VIEW, Permission.EXPORT))
    finance_detail = reloaded_client.get(expense_url, headers=finance)
    assert finance_detail.status_code == 200
    assert csv_url in finance_detail.text
    csv_export = reloaded_client.get(csv_url, headers=finance)
    assert csv_export.status_code == 200
    assert csv_export.headers["content-type"].startswith("text/csv")

    for url in (expense_url, csv_url, xlsx_url):
        response = reloaded_client.get(url, headers=foreign)
        assert response.status_code == 404, url

    _set_bootstrap_runtime_env(monkeypatch, provider="okta")
    # A matching subject in another provider does not confer ownership or delegated access.
    foreign_approver = auth("traveler-a", (Permission.VIEW, Permission.APPROVE), provider="okta")
    foreign_finance = auth("traveler-a", (Permission.VIEW, Permission.EXPORT), provider="okta")
    response = reloaded_client.get(expense_url, headers=foreign_approver)
    assert response.status_code == 404
    for url in (expense_url, csv_url, xlsx_url):
        response = reloaded_client.get(url, headers=foreign_finance)
        assert response.status_code == 404, url
    reloaded.close()


def test_evicted_pre_binding_approval_keeps_its_draft_owner(app_client, monkeypatch, tmp_path):
    """Approvals submitted before execution bindings existed stay owned after eviction."""
    client, store = app_client
    draft_id = _create_ordinary_draft(client)
    assert client.post(f"/portal/review/{draft_id}/submit", headers=auth()).status_code == 200
    review = store.lookup_manager_review_for_draft(draft_id)
    submission = store.lookup_portal_draft(draft_id).submission_response
    execution = submission.result_payload["execution_id"]
    store.proposals_by_execution_id[execution] = replace(
        store.lookup_submission(execution), portal_binding=None
    )
    store._persist_state()
    manager = auth("manager", (Permission.VIEW, Permission.APPROVE))
    review_url = f"/portal/manager/reviews/{review.review_id}"
    decision = client.post(
        f"{review_url}/decision",
        headers=manager,
        data={"action": "approve", "rationale": "Approved before eviction."},
        follow_redirects=False,
    )
    assert decision.status_code == 303, decision.text

    monkeypatch.setattr("travel_plan_permission.http_service._PORTAL_MAX_DRAFTS", 1)
    store.save_portal_draft({"traveler_name": "Replacement traveler"})
    assert store.lookup_portal_draft(draft_id) is None
    assert store.lookup_portal_binding_for_draft(draft_id) is None

    foreign = auth("traveler-b", (Permission.VIEW, Permission.CREATE, Permission.EXPORT))
    mismatched = {
        **_expense_form_payload(),
        "traveler_name": "Foreign traveler label",
        "trip_id": "TRIP-FOREIGN",
    }
    with closing(PlannerProposalStore(state_path=_receipt_store_path(tmp_path))) as reopened:
        reopened_client = _receipt_client(reopened)

        def link(linkage_id, headers):
            return reopened_client.post(
                "/portal/expenses/review",
                data={**mismatched, "approved_request_id": linkage_id},
                headers=headers,
            )

        unknown = link("REQ-UNKNOWN", foreign)
        assert unknown.status_code == 404
        for linkage_id in (submission.request_id, draft_id, review.review_id):
            blocked = link(linkage_id, foreign)
            assert blocked.status_code == 404, linkage_id
            assert blocked.text.replace(linkage_id, "REQ-UNKNOWN") == unknown.text
            # The owner still resolves the approval and sees the mismatch details.
            owned = link(linkage_id, auth())
            assert owned.status_code == 400, linkage_id
            assert review.trip_plan.trip_id in html.unescape(owned.text)

        assert reopened_client.get(review_url, headers=foreign).status_code == 404
        queue = reopened_client.get("/portal/manager/reviews", headers=foreign)
        assert review.review_id not in queue.text
        for headers in (auth(), manager):
            assert reopened_client.get(review_url, headers=headers).status_code == 200


def test_owner_is_identity_not_traveler_name_or_id(app_client):
    client, _ = app_client
    prepared = prepare(client)
    foreign = auth("traveler-b")
    response = lookup(client, headers=foreign)
    assert response.status_code == 404, "foreign subject must not read the receipt"
    assert response.json() == lookup(client, headers=foreign, handoff="absent").json()
    assert prepared["draft_id"] not in response.text
    for url in [
        f"/portal/review/{prepared['draft_id']}",
        f"/portal/review/{prepared['draft_id']}/submit",
        f"/portal/review/{prepared['draft_id']}/exceptions",
    ]:
        result = (
            client.get(url, headers=foreign)
            if url.endswith(prepared["draft_id"])
            else client.post(url, headers=foreign)
        )
        assert result.status_code == 404, url
    # Even an approver cannot use this traveler-scoped API to inspect arbitrary receipts.
    assert (
        lookup(client, headers=auth("manager", (Permission.VIEW, Permission.APPROVE))).status_code
        == 404
    )
    own = client.post(BASE, json=payload(), headers=foreign).json()
    assert own["draft_id"] != prepared["draft_id"]


@pytest.mark.parametrize("headers,status", [({}, 401), ({"Authorization": "Bearer tampered"}, 503)])
def test_actual_auth_rejects_absent_and_invalid_credentials(app_client, headers, status):
    client, _ = app_client
    assert client.post(BASE, json=payload(), headers=headers).status_code == status
    assert (
        client.get(f"{BASE}/handoff-123?snapshot_version=trip-v7", headers=headers).status_code
        == status
    )


def test_permissions_and_wrong_provider_are_checked_by_real_auth(app_client):
    client, _ = app_client
    assert (
        client.post(BASE, json=payload(), headers=auth(permissions=(Permission.VIEW,))).status_code
        == 403
    )
    prepare(client)
    assert lookup(client, headers=auth(permissions=(Permission.CREATE,))).status_code == 403
    assert lookup(client, headers=auth(provider="okta")).status_code == 403
    assert (
        client.post(
            "/portal/manager/reviews/arbitrary/decision",
            headers=auth(),
            data={"action": "approve"},
        ).status_code
        == 403
    )


def test_static_shared_token_cannot_define_traveler_ownership(app_client, monkeypatch):
    client, _ = app_client
    monkeypatch.setenv("TPP_AUTH_MODE", "static-token")
    monkeypatch.setenv("TPP_ACCESS_TOKEN", "static-client-token")
    assert (
        client.post(
            BASE,
            json=payload(),
            headers={"Authorization": "Bearer static-client-token"},
        ).status_code
        == 403
    )


def test_retries_snapshot_conflicts_and_same_trip_new_snapshot(app_client):
    client, store = app_client
    first = prepare(client)
    retry = prepare(client)
    assert first["draft_id"] == retry["draft_id"]
    assert first["snapshot_sha256"] == retry["snapshot_sha256"]
    changed = payload()
    changed["answers"]["notes"] = "Changed after preparation"
    assert (
        client.post(BASE, json=changed, headers=auth()).status_code == 409
    ), "changed snapshot must conflict"
    assert (
        client.post(BASE, json=payload(snapshot_version="trip-v8"), headers=auth()).status_code
        == 409
    )
    assert lookup(client, version="trip-v8").status_code == 409
    second = prepare(client, handoff_id="handoff-456", snapshot_version="trip-v8")
    assert first["draft_id"] != second["draft_id"]
    executions = []
    for item in [first, second]:
        assert (
            client.post(f"/portal/review/{item['draft_id']}/submit", headers=auth()).status_code
            == 200
        )
        executions.append(
            lookup(client, handoff=item["handoff_id"], version=item["snapshot_version"]).json()[
                "execution_id"
            ]
        )
    assert len(set(executions)) == 2, "distinct snapshots must not share an execution"
    assert len(store.list_manager_reviews()) == 2


def test_browser_capability_is_view_only_and_cannot_read_status(app_client):
    client, _ = app_client
    first = prepare(client)
    session = client.post(
        f"{BASE}/handoff-123/browser-session?snapshot_version=trip-v7", headers=auth()
    )
    assert session.status_code == 200
    token = session.json()["handoff_token"]
    response = client.post(
        "/portal/handoff/receipt", data={"handoff_token": token}, follow_redirects=False
    )
    assert response.status_code == 303
    assert token not in response.headers["location"]
    assert client.get(response.headers["location"]).status_code == 200
    assert client.get(f"{BASE}/handoff-123?snapshot_version=trip-v7").status_code == 401
    assert client.post(f"/portal/review/{first['draft_id']}/submit").status_code == 401
    assert (
        client.post("/portal/handoff/receipt", data={"handoff_token": token + "x"}).status_code
        == 401
    )
    assert session.headers["cache-control"] == "no-store"
    assert lookup(client).headers["cache-control"] == "no-store"


def test_cross_instance_concurrent_retries_keep_one_persisted_draft(app_client, tmp_path):
    client, store = app_client
    other = PlannerProposalStore(state_path=tmp_path / "receipts.sqlite3")
    second = _receipt_client(other)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(prepare, [client, second]))
    assert results[0]["draft_id"] == results[1]["draft_id"]
    assert len(store.portal_drafts_by_id) == 1


def test_receipt_cannot_be_evicted_by_unrelated_draft_creation(app_client, monkeypatch):
    client, store = app_client
    first = prepare(client)
    monkeypatch.setattr("travel_plan_permission.http_service._PORTAL_MAX_DRAFTS", 1)
    response = client.post(BASE, json=payload(handoff_id="handoff-new"), headers=auth())
    assert response.status_code == 503, "capacity exhaustion must preserve existing receipt"
    assert lookup(client).json()["draft_id"] == first["draft_id"]
    with pytest.raises(Exception) as exc:
        store.save_portal_draft(_portal_form_payload())
    assert exc.value.status_code == 503


@pytest.mark.parametrize(
    "changes",
    [
        {"handoff_id": "x" * 81},
        {"snapshot_version": "bad/value"},
        {"answers": {"unknown_field": "ignored?"}},
        {"answers": {"notes": "x" * 65537}},
    ],
)
def test_bounded_invalid_input_cannot_create_a_receipt(app_client, changes):
    client, store = app_client
    assert client.post(BASE, json=payload(**changes), headers=auth()).status_code == 422
    assert not store.portal_drafts_by_id


def test_oidc_signed_tokens_validate_issuer_audience_and_namespace(app_client, monkeypatch):
    import json
    from datetime import UTC, datetime, timedelta

    import jwt
    from cryptography.hazmat.primitives.asymmetric import rsa

    from travel_plan_permission import planner_auth

    client, _ = app_client
    private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(private.public_key()))
    jwk.update({"kid": "receipt-test", "alg": "RS256", "use": "sig"})
    issuer = "https://issuer.example/tenant-a"

    def headers(subject="alice", iss=issuer, aud="trip-planner", signing_key=private):
        now = datetime.now(UTC)
        token = jwt.encode(
            {
                "sub": subject,
                "iss": iss,
                "aud": aud,
                "exp": now + timedelta(minutes=5),
                "nbf": now - timedelta(seconds=5),
            },
            signing_key,
            algorithm="RS256",
            headers={"kid": "receipt-test"},
        )
        return {"Authorization": "Bearer " + token}

    # Receipt authorization needs real signature validation, without a local listener.
    fetch_jwks = Mock(return_value={"keys": [jwk]})
    monkeypatch.setattr(planner_auth, "_fetch_jwks_document", fetch_jwks)
    planner_auth._JWKS_CACHE.clear()
    monkeypatch.setenv("TPP_AUTH_MODE", "oidc")
    monkeypatch.setenv("TPP_OIDC_AUDIENCE", "trip-planner")
    monkeypatch.setenv("TPP_OIDC_ISSUER", issuer)
    monkeypatch.setenv("TPP_OIDC_JWKS_URL", "https://issuer.example/jwks.json")
    prepared = client.post(BASE, json=payload(), headers=headers())
    assert prepared.status_code == 200, prepared.text
    assert lookup(client, headers=headers()).status_code == 200
    assert lookup(client, headers=headers(subject="bob")).status_code == 404
    foreign_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    assert lookup(client, headers=headers(signing_key=foreign_key)).status_code == 401
    assert lookup(client, headers=headers(iss="https://issuer.example/tenant-b")).status_code == 401
    assert lookup(client, headers=headers(aud="different-app")).status_code == 401
    # Even a later valid tenant-B configuration cannot reuse tenant-A subject ownership.
    monkeypatch.setenv("TPP_OIDC_ISSUER", "https://issuer.example/tenant-b")
    assert (
        lookup(client, headers=headers(iss="https://issuer.example/tenant-b")).status_code == 404
    ), "tenant namespace must remain isolated"
    fetch_jwks.assert_called_once_with("https://issuer.example/jwks.json")


@pytest.mark.parametrize("failure", ["failed", "unavailable"])
def test_unaccepted_submission_cannot_create_request_or_review(app_client, monkeypatch, failure):
    from travel_plan_permission import http_service

    client, store = app_client
    draft = prepare(client)
    submit = http_service.submit_proposal

    def unaccepted(plan, request):
        # Inject a transport/policy result after real ASGI auth and preflight validation.
        return submit(plan, request).model_copy(update={"submission_status": failure})

    monkeypatch.setattr(http_service, "submit_proposal", unaccepted)
    response = client.post(f"/portal/review/{draft['draft_id']}/submit", headers=auth())
    assert response.status_code == (503 if failure == "unavailable" else 409)
    receipt = lookup(client).json()
    assert receipt["state"] == "prepared", "unaccepted submission must not become a request"
    assert receipt["request_id"] is None and receipt["review_id"] is None
    assert store.proposals_by_execution_id == {} and store.list_manager_reviews() == []


def test_backend_failure_cannot_be_reported_as_missing_or_prepared(app_client, monkeypatch):
    client, store = app_client
    prepare(client)

    def unavailable(*_args):
        raise OSError("backend unavailable")

    monkeypatch.setattr(store, "lookup_portal_receipt", unavailable)
    result = lookup(_receipt_client(store, raise_server_exceptions=False))
    assert result.status_code >= 500
    assert "prepared" not in result.text and "decision_recorded" not in result.text


def test_legacy_review_and_execution_routes_cannot_bypass_receipt_ownership(app_client):
    client, store = app_client
    draft = prepare(client)
    assert (
        client.post(f"/portal/review/{draft['draft_id']}/submit", headers=auth()).status_code == 200
    )
    pending = lookup(client).json()
    foreign = auth("traveler-b")
    review_id, execution = pending["review_id"], pending["execution_id"]
    assert client.get(f"/portal/manager/reviews/{review_id}", headers=foreign).status_code == 404
    queue = client.get("/portal/manager/reviews", headers=foreign)
    assert queue.status_code == 200 and review_id not in queue.text
    assert (
        client.get(
            f"/portal/review/{draft['draft_id']}/artifacts/request_xlsx",
            headers=foreign,
        ).status_code
        == 404
    )
    stored = store.lookup_submission(execution)
    assert (
        client.get(
            f"/api/planner/proposals/{stored.request.proposal_id}/executions/{execution}",
            headers=foreign,
        ).status_code
        == 404
    )
    assert (
        client.get(
            f"/api/planner/executions/{execution}/evaluation-result", headers=foreign
        ).status_code
        == 404
    )


class _AsgiTransport:
    """Route the typed planner client through the real ASGI app."""

    def __init__(self, client):
        self.client = client

    def __call__(self, method, url, headers, json_body, _timeout):
        path = url.removeprefix("http://tpp.test")
        response = self.client.request(method, path, headers=headers, json=json_body)
        try:
            body = response.json()
        except ValueError:
            body = None
        return PlannerJsonResponse(status_code=response.status_code, body=body, text=response.text)


def _planner(client, subject="traveler-a"):
    token = auth(subject)["Authorization"].removeprefix("Bearer ")
    return TravelPlanPermissionClient(
        base_url="http://tpp.test", token=token, transport=_AsgiTransport(client)
    )


@pytest.fixture(params=[True, False], ids=["receipt", "legacy"])
def approved_submission(app_client, request):
    client, store = app_client
    draft = prepare(client)
    assert (
        client.post(f"/portal/review/{draft['draft_id']}/submit", headers=auth()).status_code == 200
    )
    pending = lookup(client).json()
    response = client.post(
        f"/portal/manager/reviews/{pending['review_id']}/decision",
        headers=auth("manager", (Permission.APPROVE,)),
        data={"action": "approve", "rationale": "Approve this submitted snapshot only"},
        follow_redirects=False,
    )
    assert response.status_code == 303, response.text
    if not request.param:
        # Exercise legacy submissions without an immutable handoff receipt too.
        stored_draft = store.portal_drafts_by_id[draft["draft_id"]]
        store.portal_drafts_by_id[draft["draft_id"]] = replace(stored_draft, receipt_binding=None)
        store._persist_state()
    return client, store, pending, store.lookup_submission(pending["execution_id"])


@pytest.mark.parametrize("changed_field", ["trip_plan", "draft_id", "missing_draft_id"])
def test_bound_execution_rejects_conflicting_replay(approved_submission, tmp_path, changed_field):
    client, store, pending, original = approved_submission
    body = {
        "trip_plan": original.trip_plan.model_dump(mode="json"),
        "request": original.request.model_dump(mode="json"),
    }
    # An identical replay stays accepted, without replacing the saved response.
    assert client.post("/api/planner/proposals", headers=auth(), json=body).status_code == 200
    if changed_field == "trip_plan":
        body["trip_plan"]["purpose"] = "A different trip purpose after approval"
    elif changed_field == "draft_id":
        body["request"]["payload"]["draft_id"] = "another-draft"
    else:
        del body["request"]["payload"]["draft_id"]
    replay = client.post("/api/planner/proposals", headers=auth(), json=body)
    assert replay.status_code == 409, replay.text
    assert store.lookup_submission(pending["execution_id"]) == original
    assert store.lookup_trip_plan(original.trip_plan.trip_id) == original.trip_plan
    store.close()
    reloaded = PlannerProposalStore(state_path=tmp_path / "receipts.sqlite3")
    try:
        assert reloaded.lookup_submission(pending["execution_id"]) == original
        status = _planner(_receipt_client(reloaded)).poll_status(
            proposal_id=original.request.proposal_id,
            execution_id=pending["execution_id"],
        )
        assert status.proposal_status.status.value == "approved"
        assert len(status.proposal_status.approval_history) == 1
    finally:
        reloaded.close()


@pytest.fixture
def bound_execution(app_client):
    client, store = app_client
    draft = prepare(client)
    assert (
        client.post(f"/portal/review/{draft['draft_id']}/submit", headers=auth()).status_code == 200
    )
    pending = lookup(client).json()
    decision = client.post(
        f"/portal/manager/reviews/{pending['review_id']}/decision",
        headers=auth("manager", (Permission.APPROVE,)),
        data={
            "action": "approve",
            "rationale": "Keep this decision and immutable snapshot",
        },
        follow_redirects=False,
    )
    assert decision.status_code == 303
    return (
        client,
        store,
        lookup(client).json(),
        store.lookup_submission(pending["execution_id"]),
    )


def _assert_receipt_snapshot(client, store, receipt, original):
    assert store.lookup_submission(receipt["execution_id"]) == original
    assert store.lookup_trip_plan(original.trip_plan.trip_id) == original.trip_plan
    assert {k: v for k, v in lookup(client).json().items() if k != "observed_at"} == {
        k: v for k, v in receipt.items() if k != "observed_at"
    }


@pytest.mark.parametrize("request_payload", [{}, {"draft_id": "foreign-draft"}, None])
def test_foreign_overwrite_cannot_replace_bound_execution(
    bound_execution, tmp_path, request_payload
):
    client, store, receipt, original = bound_execution
    body = {
        "trip_plan": original.trip_plan.model_dump(mode="json"),
        "request": original.request.model_dump(mode="json"),
    }
    if request_payload is not None:
        body["request"]["payload"] = request_payload
        body["trip_plan"]["purpose"] = "Foreign replacement trip"
    # Exact replay is unauthorized too: knowledge of a snapshot is not ownership.
    response = client.post("/api/planner/proposals", headers=auth("traveler-b"), json=body)
    assert response.status_code == 404, response.text
    _assert_receipt_snapshot(client, store, receipt, original)
    store.close()
    reloaded = PlannerProposalStore(state_path=tmp_path / "receipts.sqlite3")
    try:
        restarted = _receipt_client(reloaded)
        _assert_receipt_snapshot(restarted, reloaded, receipt, original)
        for url in (
            f"/api/planner/proposals/{original.request.proposal_id}/executions/{receipt['execution_id']}",
            f"/api/planner/executions/{receipt['execution_id']}/evaluation-result",
        ):
            assert restarted.get(url, headers=auth("traveler-b")).status_code == 404
            assert restarted.get(url, headers=auth()).status_code == 200
    finally:
        reloaded.close()


@pytest.mark.parametrize("payload_draft", [None, "another-draft"])
@pytest.mark.parametrize("use_legacy_id", [False, True])
def test_execution_reads_use_persisted_receipt_index(bound_execution, payload_draft, use_legacy_id):
    client, store, receipt, original = bound_execution
    execution_id = receipt["execution_id"]
    stored = store.proposals_by_execution_id[execution_id]
    stored.request.payload.pop("draft_id", None)
    if payload_draft is not None:
        stored.request.payload["draft_id"] = payload_draft
    store._persist_state()
    if use_legacy_id:
        (execution_id,) = acceptable_proposal_execution_ids(
            trip_id=original.request.trip_id,
            proposal_id=original.request.proposal_id,
            proposal_version=original.request.proposal_version,
        ) - {execution_id}
    for url in (
        f"/api/planner/proposals/{original.request.proposal_id}/executions/{execution_id}",
        f"/api/planner/executions/{execution_id}/evaluation-result",
    ):
        assert client.get(url, headers=auth("traveler-b")).status_code == 404
        response = client.get(url, headers=auth())
        assert response.status_code == 200
        body = response.json()
        identity = body.get("result_payload", body)
        assert identity["trip_id"] == original.request.trip_id
        assert identity["proposal_id"] == original.request.proposal_id
        assert identity["proposal_version"] == original.request.proposal_version
        assert identity["execution_id"] == receipt["execution_id"]


def test_missing_bound_state_fails_closed_after_restart(bound_execution, tmp_path):
    client, store, receipt, original = bound_execution
    del store.portal_drafts_by_id[receipt["draft_id"]]
    store._persist_state()
    store.close()
    reloaded = PlannerProposalStore(state_path=tmp_path / "receipts.sqlite3")
    try:
        restarted = _receipt_client(reloaded)
        for url in (
            f"/api/planner/proposals/{original.request.proposal_id}/executions/{receipt['execution_id']}",
            f"/api/planner/executions/{receipt['execution_id']}/evaluation-result",
        ):
            assert restarted.get(url, headers=auth()).status_code == 404
        response = restarted.post(
            "/api/planner/proposals",
            headers=auth(),
            json={
                "trip_plan": original.trip_plan.model_dump(mode="json"),
                "request": original.request.model_dump(mode="json"),
            },
        )
        assert response.status_code == 404
        assert reloaded.lookup_submission(receipt["execution_id"]) == original
    finally:
        reloaded.close()


def test_cross_instance_foreign_overwrite_and_portal_retry_preserve_binding(
    bound_execution, tmp_path
):
    client, store, receipt, original = bound_execution
    other = PlannerProposalStore(state_path=tmp_path / "receipts.sqlite3")
    second = _receipt_client(other)
    barrier = Barrier(2)

    def foreign_write():
        barrier.wait(timeout=10)
        return second.post(
            "/api/planner/proposals",
            headers=auth("traveler-b"),
            json={
                "trip_plan": original.trip_plan.model_dump(mode="json"),
                "request": original.request.model_dump(mode="json"),
            },
        ).status_code

    def owner_retry():
        barrier.wait(timeout=10)
        return client.post(
            f"/portal/review/{receipt['draft_id']}/submit", headers=auth()
        ).status_code

    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            foreign = pool.submit(foreign_write)
            owner = pool.submit(owner_retry)
            assert (foreign.result(timeout=30), owner.result(timeout=30)) == (404, 200)
        _assert_receipt_snapshot(client, store, receipt, original)
        _assert_receipt_snapshot(second, other, receipt, original)
    finally:
        other.close()


def test_projection_rejects_mismatched_review_snapshot(approved_submission, tmp_path):
    client, store, pending, original = approved_submission
    # Simulate a legacy overwritten snapshot already persisted before this guard.
    stored = store.proposals_by_execution_id[pending["execution_id"]]
    stored.trip_plan.purpose = "Changed content with the same trip and execution IDs"
    store._persist_state()
    store.close()
    reloaded = PlannerProposalStore(state_path=tmp_path / "receipts.sqlite3")
    try:
        restarted = _receipt_client(reloaded)
        for url in (
            f"/api/planner/proposals/{original.request.proposal_id}/executions/{pending['execution_id']}",
            f"/api/planner/executions/{pending['execution_id']}/evaluation-result",
        ):
            response = restarted.get(url, headers=auth())
            assert response.status_code == 409, response.text
    finally:
        reloaded.close()


@pytest.mark.parametrize(
    ("action", "trip_status", "submission_status", "terminal"),
    [
        ("approve", "approved", "succeeded", True),
        ("reject", "rejected", "failed", True),
        # request_changes maps onto the canonical "submitted" TripPlan status.
        ("request_changes", "submitted", "pending", False),
    ],
)
def test_manager_decision_reaches_typed_planner_readback(
    portal_authority_client,
    action,
    trip_status,
    submission_status,
    terminal,
):
    client, store, _backend, service_factory = portal_authority_client
    draft = prepare(client)
    submitted = client.post(f"/portal/review/{draft['draft_id']}/submit", headers=auth())
    assert submitted.status_code == 200, submitted.text
    pending = lookup(client).json()
    execution = pending["execution_id"]
    proposal_id = store.lookup_submission(execution).request.proposal_id
    planner = _planner(client)
    before = planner.poll_status(proposal_id=proposal_id, execution_id=execution)
    assert before.submission_status == "pending"
    assert before.proposal_status.approval_history == ()
    evaluation_before = planner.fetch_evaluation_result(execution_id=execution)

    rationale = f"Manager {action} rationale"
    decision = client.post(
        f"/portal/manager/reviews/{pending['review_id']}/decision",
        headers=auth("manager", (Permission.APPROVE,)),
        data={"action": action, "rationale": rationale},
        follow_redirects=False,
    )
    assert decision.status_code == 303, decision.text

    def assert_projected(reader):
        status_response = reader.poll_status(proposal_id=proposal_id, execution_id=execution)
        assert status_response.submission_status == submission_status
        assert status_response.execution_status.terminal is terminal
        assert status_response.proposal_status.status.value == trip_status
        history = status_response.proposal_status.approval_history
        assert len(history) == 1, "planner must see the authoritative decision"
        expected_decision = {
            "approve": "approved",
            "reject": "rejected",
            "request_changes": "flagged",
        }[action]
        assert history[0].outcome == expected_decision
        assert history[0].approver_id == "manager"
        assert history[0].level == "manager"
        assert history[0].justification == rationale
        evaluation = reader.fetch_evaluation_result(execution_id=execution)
        if action == "reject":
            assert evaluation.exception_requirements == []
            assert evaluation.outcome == "non_compliant"
        else:
            # Approval is not policy compliance; the verdict must not move.
            assert evaluation.outcome == evaluation_before.outcome
        return status_response

    recorded = assert_projected(planner)
    with pytest.raises(PlannerHttpError) as foreign:
        _planner(client, "traveler-b").poll_status(proposal_id=proposal_id, execution_id=execution)
    assert foreign.value.status_code == 404

    store.close()
    reloaded = service_factory()
    restarted_client = _receipt_client(reloaded)
    restarted = assert_projected(_planner(restarted_client))
    assert restarted.result_payload["execution_id"] == execution
    assert restarted.proposal_status.proposal_id == recorded.proposal_status.proposal_id
    # The submitted snapshot itself stays immutable; only the projection moves.
    snapshot = reloaded.lookup_submission(execution).trip_plan
    assert snapshot.approval_history == ()
    with pytest.raises(PlannerHttpError) as foreign_after_restart:
        _planner(restarted_client, "traveler-b").fetch_evaluation_result(execution_id=execution)
    assert foreign_after_restart.value.status_code == 404


def _exception_form():
    return {
        "exception_type": "advance_booking",
        "amount": "250",
        "justification": "Documented business need for this routed exception tier. " * 2,
        "supporting_doc": "docs/exception-policy.md",
    }


@pytest.fixture
def oidc_exception_auth(monkeypatch):
    """Issue real signed bearers for independently configured identity namespaces."""
    import json

    import jwt
    from cryptography.hazmat.primitives.asymmetric import rsa

    from travel_plan_permission import planner_auth

    private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(private.public_key()))
    jwk.update({"kid": "exception-test", "alg": "RS256", "use": "sig"})
    planner_auth._JWKS_CACHE.clear()
    monkeypatch.setattr(planner_auth, "_fetch_jwks_document", lambda _url: {"keys": [jwk]})

    def headers(subject, *, issuer="https://issuer.example/tenant-a", audience="trip-planner"):
        monkeypatch.setenv("TPP_AUTH_MODE", "oidc")
        monkeypatch.setenv("TPP_OIDC_PROVIDER", "google")
        monkeypatch.setenv("TPP_OIDC_ISSUER", issuer)
        monkeypatch.setenv("TPP_OIDC_AUDIENCE", audience)
        monkeypatch.setenv("TPP_OIDC_JWKS_URL", "https://issuer.example/jwks.json")
        monkeypatch.setenv("TPP_OIDC_ROLE_MAP", '{"approver": "approver"}')
        now = datetime.now(UTC)
        bearer = jwt.encode(
            {
                "sub": subject,
                "iss": issuer,
                "aud": audience,
                "exp": now + timedelta(minutes=5),
                "nbf": now - timedelta(seconds=5),
            },
            private,
            algorithm="RS256",
            headers={"kid": "exception-test"},
        )
        return {"Authorization": "Bearer " + bearer}

    return headers


@pytest.mark.parametrize("namespace", ["provider", "issuer", "audience", "auth_mode"])
@pytest.mark.parametrize(
    "exception_index", [0, 999], ids=["existing-exception", "missing-exception"]
)
@pytest.mark.parametrize("decision", ["approve", "reject"])
@pytest.mark.parametrize("overdue", [False, True], ids=["pending", "overdue"])
@pytest.mark.parametrize(
    "foreign_subject", ["approver", "traveler-a"], ids=["other-subject", "same-subject"]
)
def test_exception_decision_rejects_foreign_namespace(
    app_client,
    monkeypatch,
    tmp_path,
    oidc_exception_auth,
    namespace,
    exception_index,
    decision,
    overdue,
    foreign_subject,
):
    client, store = app_client
    owner_headers = auth() if namespace == "provider" else oidc_exception_auth("traveler-a")
    prepared = client.post(BASE, json=payload(), headers=owner_headers)
    assert prepared.status_code == 200, prepared.text
    draft_id = prepared.json()["draft_id"]
    created = client.post(
        f"/portal/review/{draft_id}/exceptions",
        headers=owner_headers,
        data=_exception_form(),
        follow_redirects=False,
    )
    assert created.status_code == 303, created.text
    if overdue:
        store.exception_requests_by_draft_id[draft_id][0].requested_at = datetime.now(
            UTC
        ) - timedelta(hours=49)
        store._persist_state()

    url = f"/portal/admin/exceptions/{draft_id}/0/decision"
    for reopened in (False, True):
        if reopened:
            store.close()
            store = PlannerProposalStore(state_path=tmp_path / "receipts.sqlite3")
            client = _receipt_client(store)
        before = store._serialize_state()
        persisted_before = store.store.load_snapshot()
        # The foreign bearer must pass real authentication and grant APPROVE.
        # Even reusing the owner's subject cannot bypass namespace isolation.
        if namespace == "provider":
            _set_bootstrap_runtime_env(monkeypatch, provider="okta")
            foreign_headers = auth(foreign_subject, (Permission.APPROVE,), provider="okta")
        elif namespace == "auth_mode":
            _set_bootstrap_runtime_env(monkeypatch)
            foreign_headers = auth(foreign_subject, (Permission.APPROVE,))
        else:
            changed = (
                {"issuer": "https://issuer.example/tenant-b"}
                if namespace == "issuer"
                else {"audience": "different-app"}
            )
            foreign_headers = oidc_exception_auth(foreign_subject, **changed)
            monkeypatch.setenv(
                "TPP_OIDC_ROLE_MAP", '{"approver": "approver", "traveler-a": "approver"}'
            )
        # A foreign caller must not reach exception access, SLA routing, or writes,
        # even if persisting an unchanged snapshot would hide the side effect.
        with monkeypatch.context() as guarded:
            downstream = {}
            for method in (
                "escalate_exception_requests",
                "lookup_exception_request",
                "decide_exception_request",
                "_persist_state",
                "persist_audit_events",
            ):
                downstream[method] = Mock(wraps=getattr(store, method))
                guarded.setattr(store, method, downstream[method])
            denied = client.post(
                f"/portal/admin/exceptions/{draft_id}/{exception_index}/decision",
                headers=foreign_headers,
                data={"decision": decision, "notes": "Foreign decision"},
                follow_redirects=False,
            )
        # Inspect raw state; listing exceptions would itself apply overdue escalation.
        after = store.exception_requests_by_draft_id[draft_id][0]
        assert (
            denied.status_code == 404
        ), f"foreign {namespace}: HTTP {denied.status_code}, exception {after.status.value}"
        assert denied.json() == {"detail": "Exception request not found."}
        for call in downstream.values():
            call.assert_not_called()
        assert store._serialize_state() == before
        assert store.store.load_snapshot() == persisted_before

    # A different subject in the original namespace retains the normal tier checks.
    if namespace == "provider":
        _set_bootstrap_runtime_env(monkeypatch)
        approver_headers = auth("approver", (Permission.APPROVE,))
    else:
        approver_headers = oidc_exception_auth("approver")
    if overdue:
        insufficient = client.post(
            url, headers=approver_headers, data={"decision": decision}, follow_redirects=False
        )
        assert insufficient.status_code == 403, insufficient.text
        assert store.exception_requests_by_draft_id[draft_id][0].status.value == "escalated"
        monkeypatch.setenv("TPP_EXCEPTION_TIER_ENTITLEMENTS", '{"approver": "director"}')
    allowed = client.post(
        url, headers=approver_headers, data={"decision": decision}, follow_redirects=False
    )
    assert allowed.status_code == 303, allowed.text
    recorded = store.exception_requests_by_draft_id[draft_id][0]
    assert recorded.status.value == ("approved" if decision == "approve" else "rejected")
    if decision == "approve":
        assert recorded.approval.approver_id == "approver"
    store.close()


def test_exception_decision_rejects_blank_without_mutating_receipt(app_client, tmp_path) -> None:
    client, store = app_client
    draft = prepare(client)
    draft_id = draft["draft_id"]
    created = client.post(
        f"/portal/review/{draft_id}/exceptions",
        headers=auth(),
        data=_exception_form(),
        follow_redirects=False,
    )
    assert created.status_code == 303, created.text
    audit_baseline = store.list_audit_events()

    def _exception_audit_events(events):
        return [event for event in events if event.event_type is AuditEventType.EXCEPTION]

    def _exception_outcome_events(events):
        return [
            event
            for event in events
            if event.event_type is AuditEventType.EXCEPTION
            and event.outcome in {"approved", "rejected"}
        ]

    approver_headers = auth("approver", (Permission.VIEW, Permission.APPROVE))
    url = f"/portal/admin/exceptions/{draft_id}/0/decision?actor_role=approver"
    invalid_posts = [
        ("missing", {"notes": "missing decision"}),
        ("blank", {"decision": "", "notes": "blank decision"}),
        ("whitespace", {"decision": " ", "notes": "whitespace decision"}),
        ("typo", {"decision": "aprove", "notes": "typo"}),
        (
            "conflicting",
            "decision=approve&decision=reject&notes=Explicit+conflict.",
        ),
    ]
    for entry in invalid_posts:
        if len(entry) == 2 and isinstance(entry[1], str):
            case_id, form_body = entry
            response = client.post(
                url,
                headers={**approver_headers, "content-type": "application/x-www-form-urlencoded"},
                content=form_body,
                follow_redirects=False,
            )
        else:
            case_id, payload = entry
            response = client.post(
                url, headers=approver_headers, data=payload, follow_redirects=False
            )
        assert response.status_code == 422, f"{case_id}: {response.text}"
        recorded = store.exception_requests_by_draft_id[draft_id][0]
        assert recorded.status.value == "pending"
        assert store.list_audit_events() == audit_baseline
        assert _exception_audit_events(store.list_audit_events()) == _exception_audit_events(
            audit_baseline
        )
        assert _exception_outcome_events(store.list_audit_events()) == _exception_outcome_events(
            audit_baseline
        )
        reopened = PlannerProposalStore(state_path=_receipt_store_path(tmp_path))
        try:
            persisted = reopened.exception_requests_by_draft_id[draft_id][0]
            assert persisted.status.value == "pending"
            assert reopened.list_audit_events() == audit_baseline
            assert _exception_audit_events(reopened.list_audit_events()) == _exception_audit_events(
                audit_baseline
            )
            assert _exception_outcome_events(
                reopened.list_audit_events()
            ) == _exception_outcome_events(audit_baseline)
        finally:
            reopened.close()

    approved = client.post(
        url,
        headers=approver_headers,
        data={"decision": "approve", "notes": "Explicit approve"},
        follow_redirects=False,
    )
    assert approved.status_code == 303, approved.text
    recorded = store.exception_requests_by_draft_id[draft_id][0]
    assert recorded.status.value == "approved"
    assert recorded.approval.approver_id == "approver"
    store.close()


@pytest.mark.parametrize("decision", ["approve", "reject"])
def test_exception_decision_reaches_typed_planner_readback(app_client, tmp_path, decision):
    client, store = app_client
    draft = prepare(client)
    draft_id = draft["draft_id"]
    created = client.post(
        f"/portal/review/{draft_id}/exceptions",
        headers=auth(),
        data=_exception_form(),
        follow_redirects=False,
    )
    assert created.status_code == 303, created.text
    assert client.post(f"/portal/review/{draft_id}/submit", headers=auth()).status_code == 200
    execution = lookup(client).json()["execution_id"]
    planner = _planner(client)
    before = planner.fetch_evaluation_result(execution_id=execution)
    assert [r.status for r in before.exception_requirements] == ["pending"]

    decided = client.post(
        f"/portal/admin/exceptions/{draft_id}/0/decision?actor_role=approver",
        headers=auth("approver", (Permission.VIEW, Permission.APPROVE)),
        data={"decision": decision, "notes": "Exception decision"},
        follow_redirects=False,
    )
    assert decided.status_code == 303, decided.text
    expected = [] if decision == "approve" else ["rejected"]

    def assert_projected(reader):
        result = reader.fetch_evaluation_result(execution_id=execution)
        assert [r.status for r in result.exception_requirements] == expected

    assert_projected(planner)
    with pytest.raises(PlannerHttpError) as foreign:
        _planner(client, "traveler-b").fetch_evaluation_result(execution_id=execution)
    assert foreign.value.status_code == 404
    store.close()
    reloaded = PlannerProposalStore(state_path=tmp_path / "receipts.sqlite3")
    assert_projected(_planner(_receipt_client(reloaded)))
    stored = reloaded.lookup_submission(execution).trip_plan
    assert stored.exception_requests == []


def _assert_execution_readable(client, stored, execution):
    for url in (
        f"/api/planner/proposals/{stored.request.proposal_id}/executions/{execution}",
        f"/api/planner/executions/{execution}/evaluation-result",
    ):
        assert client.get(url, headers=auth()).status_code == 200
    assert (
        client.post(
            "/api/planner/proposals",
            headers=auth(),
            json={
                "trip_plan": stored.trip_plan.model_dump(mode="json"),
                "request": stored.request.model_dump(mode="json"),
            },
        ).status_code
        == 200
    )


def test_generic_draft_id_payload_is_not_a_portal_binding(bound_execution):
    client, store, _receipt, original = bound_execution
    body = {
        "trip_plan": original.trip_plan.model_dump(mode="json"),
        "request": original.request.model_dump(mode="json"),
    }
    body["request"].update(
        proposal_id="legacy-context", proposal_version="generic-v1", payload={"draft_id": "x"}
    )
    response = client.post("/api/planner/proposals", headers=auth(), json=body)
    assert response.status_code == 200
    execution = response.json()["result_payload"]["execution_id"]
    _assert_execution_readable(client, store.lookup_submission(execution), execution)


def _auth_context(headers):
    from travel_plan_permission.http_service import _authorize_request

    return _authorize_request(
        headers["Authorization"], required_permission=Permission.VIEW, route="test"
    )


def _create_ordinary_draft(client, subject="traveler-a", answers=None):
    """Create a real ordinary owned portal draft via POST /portal/draft."""
    response = client.post(
        "/portal/draft",
        data=answers or _portal_form_payload(),
        headers=auth(subject),
        follow_redirects=False,
    )
    assert response.status_code == 303, response.text
    match = re.search(r"/portal/review/([^/]+)$", response.headers["location"])
    assert match is not None, response.headers["location"]
    return match.group(1)


def test_evicted_unbound_portal_execution_remains_readable(app_client, monkeypatch):
    client, store = app_client
    draft_id = _create_ordinary_draft(client)
    assert client.post(f"/portal/review/{draft_id}/submit", headers=auth()).status_code == 200
    draft = store.lookup_portal_draft(draft_id)
    execution = draft.submission_response.result_payload["execution_id"]
    stored = store.lookup_submission(execution)
    assert stored.request.proposal_version == f"portal-draft-v1:{draft_id}"
    monkeypatch.setattr("travel_plan_permission.http_service._PORTAL_MAX_DRAFTS", 1)
    store.save_portal_draft({"traveler_name": "Another legacy traveler"})
    assert store.lookup_portal_draft(draft_id) is None
    _assert_execution_readable(client, stored, execution)


def test_evicted_legacy_unbound_execution_without_binding_remains_readable_over_http(
    app_client, monkeypatch
):
    """Persisted unbound executions without portal_binding remain readable/replayable over HTTP."""
    client, store = app_client
    prepared = prepare(client)
    draft_id = prepared["draft_id"]
    store.portal_drafts_by_id[draft_id] = replace(
        store.portal_drafts_by_id[draft_id], receipt_binding=None, owner=None
    )
    store._persist_state()
    assert client.post(f"/portal/review/{draft_id}/submit", headers=auth()).status_code == 200
    draft = store.lookup_portal_draft(draft_id)
    execution = draft.submission_response.result_payload["execution_id"]
    stored = store.lookup_submission(execution)
    assert stored is not None
    # Represent a persisted ownerless submission from before bindings were written.
    stored = replace(stored, portal_binding=None)
    store.proposals_by_execution_id[execution] = stored
    store._persist_state()
    monkeypatch.setattr("travel_plan_permission.http_service._PORTAL_MAX_DRAFTS", 1)
    store.save_portal_draft({"traveler_name": "Another legacy traveler"})
    assert store.lookup_portal_draft(draft_id) is None
    _assert_execution_readable(client, stored, execution)


@pytest.mark.parametrize(
    ("action", "expected_status", "expected_decision"),
    [
        ("approve", "approved", "approved"),
        ("reject", "rejected", "rejected"),
        ("request_changes", "submitted", "flagged"),
    ],
)
def test_generic_snapshot_cache_cannot_replace_portal_authority(
    portal_authority_client,
    action,
    expected_status,
    expected_decision,
):
    """Audit both generic execution reads across a stale cache write and restart."""
    client, store, _backend, service_factory = portal_authority_client
    prepared = prepare(client)
    assert (
        client.post(f"/portal/review/{prepared['draft_id']}/submit", headers=auth()).status_code
        == 200
    )
    receipt = lookup(client).json()
    execution = receipt["execution_id"]
    original = store.lookup_submission(execution)
    original_outcome = _planner(client).fetch_evaluation_result(execution_id=execution).outcome
    decision = client.post(
        f"/portal/manager/reviews/{receipt['review_id']}/decision",
        headers=auth("manager", (Permission.APPROVE,)),
        data={
            "action": action,
            "rationale": "Audit authoritative state, not cached plan",
        },
        follow_redirects=False,
    )
    assert decision.status_code == 303, decision.text

    # This is a real generic policy-snapshot write, not an in-memory substitute
    # for that route. It changes the trip-ID cache but must not rewrite the
    # execution snapshot or supply its authoritative owner/manager state.
    stale = original.trip_plan.model_dump(mode="json")
    stale["traveler_name"] = "Synthetic stale cache traveler"
    cached = client.request(
        "GET", "/api/planner/policy-snapshot", headers=auth(), json={"trip_plan": stale}
    )
    assert cached.status_code == 200, cached.text
    assert (
        store.lookup_trip_plan(original.trip_plan.trip_id).traveler_name == stale["traveler_name"]
    )

    def assert_authoritative(reader, current_store):
        planner = _planner(reader)
        status = planner.poll_status(
            proposal_id=original.request.proposal_id, execution_id=execution
        )
        assert status.proposal_status.status.value == expected_status
        history = status.proposal_status.approval_history
        assert len(history) == 1
        assert history[0].outcome == expected_decision
        assert history[0].approver_id == "manager"
        evaluation = planner.fetch_evaluation_result(execution_id=execution)
        if action == "reject":
            assert evaluation.outcome == "non_compliant"
        else:
            # Approval and request_changes change workflow state, not policy compliance.
            assert evaluation.outcome == original_outcome
        assert current_store.lookup_submission(execution) == original
        assert (
            lookup(reader).json()["decision"]
            == {
                "approve": "approved",
                "reject": "rejected",
                "request_changes": "changes_requested",
            }[action]
        )
        for url in (
            f"/api/planner/proposals/{original.request.proposal_id}/executions/{execution}",
            f"/api/planner/executions/{execution}/evaluation-result",
        ):
            assert reader.get(url, headers=auth("traveler-b")).status_code == 404

    assert_authoritative(client, store)
    store.close()
    reloaded = service_factory()
    assert_authoritative(_receipt_client(reloaded), reloaded)


def test_receipt_bound_draft_rejects_in_place_correction_even_after_request_changes(
    app_client, tmp_path
):
    """Receipt-bound snapshots remain immutable; corrections require a new handoff snapshot."""
    client, store = app_client
    prepared = prepare(client)
    draft_id = prepared["draft_id"]
    assert client.post(f"/portal/review/{draft_id}/submit", headers=auth()).status_code == 200
    pending = lookup(client).json()
    decision = client.post(
        f"/portal/manager/reviews/{pending['review_id']}/decision",
        headers=auth("manager", (Permission.APPROVE,)),
        data={"action": "request_changes", "rationale": "Prepare a new snapshot."},
        follow_redirects=False,
    )
    assert decision.status_code == 303

    store.close()
    reloaded = PlannerProposalStore(state_path=tmp_path / "receipts.sqlite3")
    try:
        restarted = _receipt_client(reloaded)
        edit_url = f"/portal/draft/{draft_id}/edit"
        review_page = restarted.get(f"/portal/review/{draft_id}", headers=auth())
        assert review_page.status_code == 200
        assert edit_url not in review_page.text

        before_state = reloaded._serialize_state()
        before_persisted = reloaded.store.load_snapshot()
        before_lookup = lookup(restarted)
        assert before_lookup.status_code == 200
        before_receipt = before_lookup.json()
        assert before_receipt["decision"] == "changes_requested"

        edited_payload = {**_portal_form_payload(), "traveler_name": "MUTATED-RECEIPT"}
        assert restarted.get(edit_url, headers=auth()).status_code == 409
        assert restarted.post(edit_url, headers=auth(), data=edited_payload).status_code == 409
        assert restarted.get(edit_url, headers=auth("traveler-b")).status_code == 404
        assert (
            restarted.post(edit_url, headers=auth("traveler-b"), data=edited_payload).status_code
            == 404
        )

        after_lookup = lookup(restarted)
        assert after_lookup.status_code == 200
        after_receipt = after_lookup.json()
        assert {k: v for k, v in after_receipt.items() if k != "observed_at"} == {
            k: v for k, v in before_receipt.items() if k != "observed_at"
        }
        assert reloaded._serialize_state() == before_state
        assert reloaded.store.load_snapshot() == before_persisted
    finally:
        reloaded.close()


def test_weekly_review_keep_same_trip_portal_drafts_and_manager_decisions_independent_after_eviction(
    portal_authority_client, monkeypatch
):
    client, store, backend, service_factory = portal_authority_client
    shared_answers = _portal_form_payload()
    drafts = []
    for subject, action in (("traveler-a", "approve"), ("traveler-b", "reject")):
        # Real ordinary portal drafts carry no immutable handoff receipt binding.
        draft_id = _create_ordinary_draft(client, subject=subject, answers=shared_answers)
        created = store.lookup_portal_draft(draft_id)
        assert created is not None and created.receipt_binding is None and created.owner is not None
        submit = client.post(f"/portal/review/{draft_id}/submit", headers=auth(subject))
        assert submit.status_code == 200, submit.text
        drafts.append((draft_id, subject, action))

    results = {}
    trip_ids = set()
    for draft_id, subject, action in drafts:
        execution = store.lookup_portal_draft(draft_id).submission_response.result_payload[
            "execution_id"
        ]
        stored = store.lookup_submission(execution)
        assert stored is not None
        assert stored.request.proposal_version == f"portal-draft-v1:{draft_id}"
        trip_ids.add(stored.trip_plan.trip_id)
        review = store.lookup_manager_review_for_draft(draft_id)
        assert review is not None
        decision = client.post(
            f"/portal/manager/reviews/{review.review_id}/decision",
            headers=auth("manager", (Permission.APPROVE,)),
            data={"action": action, "rationale": f"{action} {draft_id}"},
            follow_redirects=False,
        )
        assert decision.status_code == 303, decision.text
        results[draft_id] = (subject, execution, review.review_id, action)

    assert len(trip_ids) == 1, "both ordinary drafts must target the same trip"
    assert len({value[1] for value in results.values()}) == 2, "distinct execution ids"
    assert len({value[2] for value in results.values()}) == 2, "distinct review ids"

    expected_decision = {"approve": "approved", "reject": "rejected"}
    expected_status = {"approve": "approved", "reject": "rejected"}
    other_subject = {"traveler-a": "traveler-b", "traveler-b": "traveler-a"}

    def reopen(current_store):
        current_store.close()
        if backend == "sqlite":
            return PlannerProposalStore(state_path=current_store.state_path)
        return service_factory()

    def assert_decisions_intact(active_store, active_client):
        for draft_id, (subject, execution, review_id, action) in results.items():
            stored = active_store.lookup_submission(execution)
            assert stored is not None, draft_id
            assert active_store.lookup_manager_review_for_draft(draft_id).review_id == review_id
            planner = _planner(active_client, subject)
            status_response = planner.poll_status(
                proposal_id=stored.request.proposal_id, execution_id=execution
            )
            assert status_response.proposal_status.status.value == expected_status[action], draft_id
            history = status_response.proposal_status.approval_history
            assert [h.outcome for h in history] == [expected_decision[action]], draft_id
            assert history[0].justification == f"{action} {draft_id}"
            evaluation = planner.fetch_evaluation_result(execution_id=execution)
            if action == "reject":
                assert evaluation.outcome == "non_compliant"
            else:
                assert evaluation.outcome != "non_compliant"
            foreign = _planner(active_client, other_subject[subject])
            with pytest.raises(PlannerHttpError) as denied_status:
                foreign.poll_status(proposal_id=stored.request.proposal_id, execution_id=execution)
            assert denied_status.value.status_code == 404
            with pytest.raises(PlannerHttpError) as denied_eval:
                foreign.fetch_evaluation_result(execution_id=execution)
            assert denied_eval.value.status_code == 404
            assert (
                active_client.get(
                    f"/portal/manager/reviews/{review_id}",
                    headers=auth(other_subject[subject]),
                ).status_code
                == 404
            )

    # Service restart: reload from the durable store and read both decisions back.
    reloaded = reopen(store)
    restarted_after_eviction = None
    try:
        reloaded_client = _receipt_client(reloaded)
        assert_decisions_intact(reloaded, reloaded_client)

        # Repeat submission while the drafts are addressable: idempotent, no cross-talk.
        for draft_id, (subject, execution, review_id, _action) in results.items():
            repeat = reloaded_client.post(
                f"/portal/review/{draft_id}/submit", headers=auth(subject)
            )
            assert repeat.status_code == 200, repeat.text
            draft = reloaded.lookup_portal_draft(draft_id)
            assert draft.submission_response.result_payload["execution_id"] == execution
            assert reloaded.lookup_manager_review_for_draft(draft_id).review_id == review_id
            assert_decisions_intact(reloaded, reloaded_client)
        assert len(reloaded.list_manager_reviews()) == 2

        # Evict both cached drafts; decisions still read back per owner and the draft route 404s.
        monkeypatch.setattr("travel_plan_permission.http_service._PORTAL_MAX_DRAFTS", 1)
        for index in range(3):
            reloaded.save_portal_draft({"traveler_name": f"Evicting traveler {index}"})
        evicted = [d for d, _, _ in drafts if reloaded.lookup_portal_draft(d) is None]
        assert len(evicted) == 2, "cache eviction must drop both submitted drafts"
        assert_decisions_intact(reloaded, reloaded_client)
        for draft_id, (subject, execution, _review_id, _action) in results.items():
            gone = reloaded_client.post(f"/portal/review/{draft_id}/submit", headers=auth(subject))
            assert gone.status_code == 404
            assert gone.json()["detail"] == f"No portal draft found for '{draft_id}'."
            stored = reloaded.lookup_submission(execution)
            resubmit_body = {
                "trip_plan": stored.trip_plan.model_dump(mode="json"),
                "request": stored.request.model_dump(mode="json"),
            }
            idempotent = reloaded_client.post(
                "/api/planner/proposals", headers=auth(subject), json=resubmit_body
            )
            assert idempotent.status_code == 200, idempotent.text
            assert idempotent.json()["result_payload"]["execution_id"] == execution
            assert reloaded.lookup_submission(execution).portal_binding is not None
            assert (
                reloaded_client.post(
                    "/api/planner/proposals",
                    headers=auth(other_subject[subject]),
                    json=resubmit_body,
                ).status_code
                == 404
            )
        assert_decisions_intact(reloaded, reloaded_client)

        # Restart again after eviction: durable review/binding state still answers both planners.
        restarted_after_eviction = reopen(reloaded)
        restarted_client = _receipt_client(restarted_after_eviction)
        assert all(restarted_after_eviction.lookup_portal_draft(d) is None for d, _, _ in drafts)
        assert_decisions_intact(restarted_after_eviction, restarted_client)
    finally:
        if restarted_after_eviction is not None:
            restarted_after_eviction.close()
        reloaded.close()


@pytest.mark.parametrize("entry", ["form", "handoff", "static-token"])
@pytest.mark.parametrize(("action", "outcome"), [("approve", "approved"), ("reject", "rejected")])
def test_ownerless_draft_keeps_manager_decision_after_eviction(
    app_client, monkeypatch, tmp_path, entry, action, outcome
):
    client, store = app_client
    submit_headers = auth()
    read_headers = auth("other-traveler", (Permission.VIEW,))
    if entry == "static-token":
        _set_runtime_env(monkeypatch)
        submit_headers = read_headers = AUTH_HEADER
    create_url = "/portal/draft"
    if entry == "handoff":
        assert (
            client.post("/portal/handoff", data={"business_purpose": "Site visit"}).status_code
            == 200
        )
        create_url = "/portal/handoff/draft"
    created = client.post(create_url, data=_portal_form_payload(), follow_redirects=False)
    assert created.status_code == 303, created.text
    draft_id = created.headers["location"].rsplit("/", 1)[-1]
    assert store.lookup_portal_draft(draft_id).owner is None
    submit = client.post(f"/portal/review/{draft_id}/submit", headers=submit_headers)
    assert submit.status_code == 200, submit.text
    execution = store.lookup_portal_draft(draft_id).submission_response.result_payload[
        "execution_id"
    ]
    review = store.lookup_manager_review_for_draft(draft_id)
    # Manager decisions require an authenticated approver, including for static-mode submissions.
    with monkeypatch.context() as manager_env:
        _set_bootstrap_runtime_env(manager_env)
        decision = client.post(
            f"/portal/manager/reviews/{review.review_id}/decision",
            headers=auth("manager", (Permission.APPROVE,)),
            data={"action": action, "rationale": "Review complete"},
            follow_redirects=False,
        )
    assert decision.status_code == 303, decision.text
    proposal_id = store.lookup_submission(execution).request.proposal_id
    status_url = f"/api/planner/proposals/{proposal_id}/executions/{execution}"
    live = client.get(status_url, headers=read_headers)
    assert live.status_code == 200, live.text
    expected = live.json()["proposal_status"]
    assert expected["status"] == outcome
    assert [item["outcome"] for item in expected["approval_history"]] == [outcome]

    # Exercise the production cache boundary with the submitted draft as the oldest entry.
    for index in range(63):
        store.save_portal_draft({"traveler_name": f"Traveler {index}"})
    assert store.lookup_portal_draft(draft_id) is not None
    store.save_portal_draft({"traveler_name": "Next traveler"})
    assert store.lookup_portal_draft(draft_id) is None
    store.close()
    reopened = PlannerProposalStore(state_path=_receipt_store_path(tmp_path))
    try:
        assert reopened.lookup_portal_draft(draft_id) is None
        evicted = _receipt_client(reopened).get(status_url, headers=read_headers)
        assert evicted.status_code == 200, evicted.text
        assert evicted.json()["proposal_status"] == expected
    finally:
        reopened.close()


def test_evicted_projection_needs_server_binding_and_owner(app_client, monkeypatch):
    """A decision is projected only through the stored binding, for its owner."""
    client, store = app_client
    draft_id = _create_ordinary_draft(client)
    assert client.post(f"/portal/review/{draft_id}/submit", headers=auth()).status_code == 200
    execution = store.lookup_portal_draft(draft_id).submission_response.result_payload[
        "execution_id"
    ]
    review = store.lookup_manager_review_for_draft(draft_id)
    decision = client.post(
        f"/portal/manager/reviews/{review.review_id}/decision",
        headers=auth("manager", (Permission.APPROVE,)),
        data={"action": "approve", "rationale": "ok"},
        follow_redirects=False,
    )
    assert decision.status_code == 303, decision.text
    stored = store.lookup_submission(execution)
    assert stored.portal_binding is not None
    assert stored.portal_binding.draft_id == draft_id

    # Local synthetic record: the reserved version string alone, no server binding.
    synthetic = replace(stored, portal_binding=None)
    synthetic.request = stored.request.model_copy(
        update={"proposal_version": f"portal-draft-v1:{draft_id}"}
    )
    monkeypatch.setattr("travel_plan_permission.http_service._PORTAL_MAX_DRAFTS", 1)
    store.save_portal_draft({"traveler_name": "Evicting traveler"})
    assert store.lookup_portal_draft(draft_id) is None

    owner_ctx = _auth_context(auth())
    other_ctx = _auth_context(auth("traveler-b"))
    projected, _ = store.lookup_execution_projection(execution, auth_context=owner_ctx)
    assert projected.trip_plan.status.value == "approved"
    with pytest.raises(HTTPException) as denied:
        store.lookup_execution_projection(execution, auth_context=other_ctx)
    assert denied.value.status_code == 404

    # Manager review pages keep owner scoping after draft eviction.
    assert (
        client.get(f"/portal/manager/reviews/{review.review_id}", headers=auth()).status_code == 200
    )
    assert (
        client.get(
            f"/portal/manager/reviews/{review.review_id}",
            headers=auth("manager", (Permission.VIEW, Permission.APPROVE)),
        ).status_code
        == 200
    )
    assert (
        client.get(
            f"/portal/manager/reviews/{review.review_id}", headers=auth("traveler-b")
        ).status_code
        == 404
    )

    # Planner API cannot overwrite or mutate an evicted bound submission.
    mutated_plan = stored.trip_plan.model_dump(mode="json")
    mutated_plan["traveler_name"] = "Mutated After Eviction"
    mutated_body = {
        "trip_plan": mutated_plan,
        "request": stored.request.model_dump(mode="json"),
    }
    assert (
        client.post(
            "/api/planner/proposals", headers=auth("traveler-b"), json=mutated_body
        ).status_code
        == 404
    )
    assert (
        client.post("/api/planner/proposals", headers=auth(), json=mutated_body).status_code == 409
    )
    assert store.lookup_submission(execution).portal_binding == stored.portal_binding

    # Snapshot conflicts (including trip_id tampering) raise 409 on the evicted path too.
    persisted_review = store.manager_reviews.reviews_by_id[review.review_id]
    for tampered_fields in (
        {"traveler_name": "Tampered Review Snapshot"},
        {"trip_id": "TRIP-TAMPERED-999"},
    ):
        store.manager_reviews.reviews_by_id[review.review_id] = replace(
            persisted_review,
            trip_plan=persisted_review.trip_plan.model_copy(update=tampered_fields),
        )
        try:
            with pytest.raises(HTTPException) as conflict:
                store.lookup_execution_projection(execution, auth_context=owner_ctx)
            assert conflict.value.status_code == 409
        finally:
            store.manager_reviews.reviews_by_id[review.review_id] = persisted_review

    store.proposals_by_execution_id[execution] = synthetic
    unprojected, _ = store.lookup_execution_projection(execution, auth_context=owner_ctx)
    assert unprojected.trip_plan.status == stored.trip_plan.status
    assert unprojected.trip_plan.status.value != "approved"
    assert unprojected.trip_plan.approval_history == stored.trip_plan.approval_history


def test_portal_submit_attaches_binding_when_matching_unbound_submission_exists(
    app_client, monkeypatch, tmp_path
):
    """Pre-existing unbound matching execution still gets server portal_binding on portal submit."""
    client, store = app_client
    audit_store = audit.SQLiteAuditEventStore(tmp_path / "audit.sqlite3")
    audit_store.initialize()
    prior_audit_store = audit.get_default_store()
    audit.set_default_store(audit_store)
    try:
        draft_id = _create_ordinary_draft(client, subject="traveler-a")
        assert (
            client.post(f"/portal/review/{draft_id}/submit", headers=auth("traveler-a")).status_code
            == 200
        )
        execution = store.lookup_portal_draft(draft_id).submission_response.result_payload[
            "execution_id"
        ]
        review = store.lookup_manager_review_for_draft(draft_id)
        assert review is not None

        # Simulate a pre-upgrade submission that predates portal_binding and enters changes_requested.
        unbound_prior = replace(store.lookup_submission(execution), portal_binding=None)
        store.proposals_by_execution_id[execution] = unbound_prior
        store._persist_state()
        assert (
            client.post(
                f"/portal/manager/reviews/{review.review_id}/decision",
                headers=auth("manager", (Permission.APPROVE,)),
                data={"action": "request_changes", "rationale": "Clarify details"},
                follow_redirects=False,
            ).status_code
            == 303
        )

        created_events_before = len(
            list(audit_store.query(event_type=audit.EVENT_PROPOSAL_CREATED))
        )
        assert created_events_before == 1

        # Resubmitting identical answers must replay and backfill portal_binding without
        # replacing the stored request/response or recording a new proposal-creation event.
        assert (
            client.post(f"/portal/review/{draft_id}/submit", headers=auth("traveler-a")).status_code
            == 200
        )
        rebound = store.lookup_submission(execution)
        assert rebound is not None and rebound.portal_binding is not None
        assert rebound.portal_binding.draft_id == draft_id
        assert rebound.request == unbound_prior.request
        assert rebound.response == unbound_prior.response
        assert (
            len(list(audit_store.query(event_type=audit.EVENT_PROPOSAL_CREATED)))
            == created_events_before
        )
        assert (
            client.post(
                f"/portal/manager/reviews/{review.review_id}/decision",
                headers=auth("manager", (Permission.APPROVE,)),
                data={"action": "approve", "rationale": "Approved after resubmission"},
                follow_redirects=False,
            ).status_code
            == 303
        )

        monkeypatch.setattr("travel_plan_permission.http_service._PORTAL_MAX_DRAFTS", 1)
        store.save_portal_draft({"traveler_name": "Evicting traveler"})
        assert store.lookup_portal_draft(draft_id) is None

        store.close()
        reloaded = PlannerProposalStore(state_path=_receipt_store_path(tmp_path))
        try:
            reloaded_client = _receipt_client(reloaded)
            status = _planner(reloaded_client, "traveler-a").poll_status(
                proposal_id=rebound.request.proposal_id, execution_id=execution
            )
            assert status.proposal_status.status.value == "approved"
            with pytest.raises(PlannerHttpError) as denied:
                _planner(reloaded_client, "traveler-b").poll_status(
                    proposal_id=rebound.request.proposal_id, execution_id=execution
                )
            assert denied.value.status_code == 404
        finally:
            reloaded.close()
    finally:
        audit.set_default_store(prior_audit_store)
        audit_store.close()


def test_pre_upgrade_bare_portal_v1_resubmission_preserves_execution_id_and_decision(
    app_client, monkeypatch, tmp_path
):
    """Resubmitting a pre-upgrade bare portal-v1 draft preserves its execution ID and readback."""
    client, store = app_client
    draft_id = _create_ordinary_draft(client, subject="traveler-a")
    assert (
        client.post(f"/portal/review/{draft_id}/submit", headers=auth("traveler-a")).status_code
        == 200
    )
    draft = store.lookup_portal_draft(draft_id)
    new_execution = draft.submission_response.result_payload["execution_id"]
    new_stored = store.lookup_submission(new_execution)
    review = store.lookup_manager_review_for_draft(draft_id)
    assert review is not None

    # Rewrite persisted state to look like a pre-upgrade bare "portal-v1" submission.
    legacy_request = PlannerProposalSubmissionRequest(
        trip_id=new_stored.request.trip_id,
        proposal_id=new_stored.request.proposal_id,
        proposal_version="portal-v1",
        payload=dict(new_stored.request.payload),
    )
    legacy_response = submit_proposal(new_stored.trip_plan, legacy_request)
    legacy_execution = legacy_response.result_payload["execution_id"]
    assert legacy_execution != new_execution

    del store.proposals_by_execution_id[new_execution]
    store.proposals_by_execution_id[legacy_execution] = replace(
        new_stored,
        request=legacy_request,
        response=legacy_response,
        portal_binding=None,
    )
    store.portal_drafts_by_id[draft_id] = replace(draft, submission_response=legacy_response)
    store._persist_state()

    # Manager requests changes; resubmitting identical answers keeps the legacy execution ID.
    assert (
        client.post(
            f"/portal/manager/reviews/{review.review_id}/decision",
            headers=auth("manager", (Permission.APPROVE,)),
            data={"action": "request_changes", "rationale": "Clarify itinerary"},
            follow_redirects=False,
        ).status_code
        == 303
    )
    assert (
        client.post(f"/portal/review/{draft_id}/submit", headers=auth("traveler-a")).status_code
        == 200
    )
    updated_draft = store.lookup_portal_draft(draft_id)
    assert updated_draft.submission_response.result_payload["execution_id"] == legacy_execution
    rebound = store.lookup_submission(legacy_execution)
    assert rebound is not None
    assert rebound.request.proposal_version == "portal-v1"
    assert rebound.portal_binding is not None and rebound.portal_binding.draft_id == draft_id

    # Manager approves; planner readback on the original execution ID survives eviction and restart.
    assert (
        client.post(
            f"/portal/manager/reviews/{review.review_id}/decision",
            headers=auth("manager", (Permission.APPROVE,)),
            data={"action": "approve", "rationale": "Approved pre-upgrade draft"},
            follow_redirects=False,
        ).status_code
        == 303
    )
    monkeypatch.setattr("travel_plan_permission.http_service._PORTAL_MAX_DRAFTS", 1)
    store.save_portal_draft({"traveler_name": "Evicting traveler"})
    assert store.lookup_portal_draft(draft_id) is None

    store.close()
    reloaded = PlannerProposalStore(state_path=_receipt_store_path(tmp_path))
    try:
        reloaded_client = _receipt_client(reloaded)
        status = _planner(reloaded_client, "traveler-a").poll_status(
            proposal_id=rebound.request.proposal_id, execution_id=legacy_execution
        )
        assert status.proposal_status.status.value == "approved"
        assert [h.outcome.value for h in status.proposal_status.approval_history] == [
            "flagged",
            "approved",
        ]
        with pytest.raises(PlannerHttpError) as denied:
            _planner(reloaded_client, "traveler-b").poll_status(
                proposal_id=rebound.request.proposal_id, execution_id=legacy_execution
            )
        assert denied.value.status_code == 404
    finally:
        reloaded.close()


def _shared_legacy_drafts(
    client, store, subjects=("traveler-a", "traveler-a"), *, include_legacy_draft_id=True
):
    shared_answers = _portal_form_payload()
    draft_ids = [
        _create_ordinary_draft(client, subject=subject, answers=shared_answers)
        for subject in subjects
    ]
    for draft_id, subject in zip(draft_ids, subjects, strict=True):
        assert (
            client.post(f"/portal/review/{draft_id}/submit", headers=auth(subject)).status_code
            == 200
        )
    draft_a, draft_b = (store.lookup_portal_draft(d) for d in draft_ids)
    stored_a = store.lookup_submission(draft_a.submission_response.result_payload["execution_id"])

    # Rewrite persisted state so both drafts share one pre-upgrade bare "portal-v1" execution.
    legacy_payload = dict(stored_a.request.payload)
    if not include_legacy_draft_id:
        del legacy_payload["draft_id"]
    legacy_request = PlannerProposalSubmissionRequest(
        trip_id=stored_a.request.trip_id,
        proposal_id=stored_a.request.proposal_id,
        proposal_version="portal-v1",
        payload=legacy_payload,
    )
    legacy_response = submit_proposal(stored_a.trip_plan, legacy_request)
    legacy_execution = legacy_response.result_payload["execution_id"]
    for draft in (draft_a, draft_b):
        del store.proposals_by_execution_id[
            draft.submission_response.result_payload["execution_id"]
        ]
        store.portal_drafts_by_id[draft.draft_id] = replace(
            draft, submission_response=legacy_response
        )
    store.proposals_by_execution_id[legacy_execution] = replace(
        stored_a, request=legacy_request, response=legacy_response, portal_binding=None
    )
    store._persist_state()
    return draft_a, draft_b, legacy_execution


def test_shared_legacy_draft_retry_replays_committed_execution_after_sibling_eviction(
    app_client, monkeypatch
):
    """A retry after a lost draft response reuses the committed execution, not portal-v1."""
    client, store = app_client
    draft_a, draft_b, legacy_execution = _shared_legacy_drafts(client, store)
    review = store.lookup_manager_review_for_draft(draft_a.draft_id)
    assert review is not None
    assert (
        client.post(
            f"/portal/manager/reviews/{review.review_id}/decision",
            headers=auth("manager", (Permission.APPROVE,)),
            data={"action": "request_changes", "rationale": "Clarify itinerary"},
            follow_redirects=False,
        ).status_code
        == 303
    )

    # First resubmission commits a portal-draft-v1 execution, then loses the draft response.
    original_record = store.record_portal_submission

    def _fail_record(*_args):
        raise RuntimeError("simulated draft-response persistence failure")

    monkeypatch.setattr(store, "record_portal_submission", _fail_record)
    with pytest.raises(RuntimeError):
        client.post(f"/portal/review/{draft_a.draft_id}/submit", headers=auth("traveler-a"))
    committed = [
        (execution_id, stored)
        for execution_id, stored in store.proposals_by_execution_id.items()
        if stored.portal_binding is not None and stored.portal_binding.draft_id == draft_a.draft_id
    ]
    assert len(committed) == 1
    committed_execution = committed[0][0]
    assert committed_execution != legacy_execution

    # The sibling draft is evicted before the retry; the retry must replay the committed one.
    monkeypatch.setattr(store, "record_portal_submission", original_record)
    del store.portal_drafts_by_id[draft_b.draft_id]
    store._persist_state()
    retry = client.post(f"/portal/review/{draft_a.draft_id}/submit", headers=auth("traveler-a"))
    assert retry.status_code == 200, retry.text
    restored = store.lookup_portal_draft(draft_a.draft_id)
    assert restored.submission_response.result_payload["execution_id"] == committed_execution
    bound = [
        execution_id
        for execution_id, stored in store.proposals_by_execution_id.items()
        if stored.portal_binding is not None and stored.portal_binding.draft_id == draft_a.draft_id
    ]
    assert bound == [committed_execution]


@pytest.mark.parametrize("restart", [False, True], ids=["same-store", "reopened-store"])
def test_changed_resubmission_recovers_after_draft_response_write_fails(
    app_client, monkeypatch, tmp_path, restart
):
    client, store = app_client
    draft, _, legacy_execution = _shared_legacy_drafts(client, store)
    draft_id = draft.draft_id
    review = store.lookup_manager_review_for_draft(draft_id)
    submit_url = f"/portal/review/{draft_id}/submit"
    assert (
        client.post(
            f"/portal/manager/reviews/{review.review_id}/decision",
            headers=auth("manager", (Permission.APPROVE,)),
            data={"action": "request_changes", "rationale": "Correct the traveler name"},
            follow_redirects=False,
        ).status_code
        == 303
    )
    backend = store.store
    save_snapshot = backend.save_snapshot

    def fail_draft_response_write(snapshot, *, replace=False):
        draft_response = snapshot["portal_drafts_by_id"][draft_id]["submission_response"]
        if draft_response["result_payload"]["execution_id"] != legacy_execution:
            raise OSError("draft response write failed")
        return save_snapshot(snapshot, replace=replace)

    with monkeypatch.context() as failure:
        failure.setattr(backend, "save_snapshot", fail_draft_response_write)
        with pytest.raises(OSError, match="draft response write failed"):
            client.post(submit_url, headers=auth())
    saved = store.lookup_portal_draft(draft_id)
    assert saved.submission_response.result_payload["execution_id"] == legacy_execution
    (committed_execution,) = (
        execution_id
        for execution_id in store.proposals_by_execution_id
        if execution_id != legacy_execution
    )

    if restart:
        store.close()
        store = PlannerProposalStore(state_path=_receipt_store_path(tmp_path))
        client = _receipt_client(store)
    try:
        pending = store.lookup_manager_review_for_draft(draft_id)
        assert pending.status.value == "changes_requested"
        assert (
            store.lookup_portal_draft(draft_id).submission_response.result_payload["execution_id"]
            == legacy_execution
        )

        edited = client.post(
            f"/portal/draft/{draft_id}/edit",
            headers=auth(),
            data={**_portal_form_payload(), "traveler_name": "Alex Rivera-Smith"},
            follow_redirects=False,
        )
        assert edited.status_code == 303, edited.text
        retry = client.post(submit_url, headers=auth())
        assert retry.status_code == 200, retry.text
        current = store.lookup_portal_draft(draft_id)
        assert current.submission_response.result_payload["execution_id"] == committed_execution
        stored = store.lookup_submission(committed_execution)
        assert stored.trip_plan.traveler_name == "Alex Rivera-Smith"
        refreshed = store.lookup_manager_review_for_draft(draft_id)
        assert refreshed.review_id == review.review_id
        assert refreshed.status.value == "pending_manager_review"
        assert refreshed.trip_plan.traveler_name == "Alex Rivera-Smith"
    finally:
        if restart:
            store.close()


@pytest.mark.parametrize("include_legacy_draft_id", [True, False], ids=["attributed", "ambiguous"])
def test_surviving_legacy_draft_keeps_evicted_siblings_execution_intact(
    app_client, monkeypatch, tmp_path, include_legacy_draft_id
):
    client, store = app_client
    evicted, survivor, legacy_execution = _shared_legacy_drafts(
        client,
        store,
        subjects=("traveler-a", "traveler-b"),
        include_legacy_draft_id=include_legacy_draft_id,
    )
    original = store.lookup_submission(legacy_execution)
    assert original.request.payload.get("draft_id") == (
        evicted.draft_id if include_legacy_draft_id else None
    )
    monkeypatch.setattr("travel_plan_permission.http_service._PORTAL_MAX_DRAFTS", 2)
    store.save_portal_draft({"traveler_name": "Next traveler"})
    assert store.lookup_portal_draft(evicted.draft_id) is None
    review = store.lookup_manager_review_for_draft(survivor.draft_id)
    assert (
        client.post(
            f"/portal/manager/reviews/{review.review_id}/decision",
            headers=auth("manager", (Permission.APPROVE,)),
            data={"action": "request_changes", "rationale": "Clarify itinerary"},
            follow_redirects=False,
        ).status_code
        == 303
    )
    resubmit = client.post(f"/portal/review/{survivor.draft_id}/submit", headers=auth("traveler-b"))
    assert resubmit.status_code == 200, resubmit.text

    with closing(PlannerProposalStore(state_path=_receipt_store_path(tmp_path))) as reopened:
        _planner(_receipt_client(reopened), "traveler-a").poll_status(
            proposal_id=original.request.proposal_id, execution_id=legacy_execution
        )
        assert reopened.lookup_submission(legacy_execution) == original
        updated = reopened.lookup_portal_draft(survivor.draft_id)
        new_execution = updated.submission_response.result_payload["execution_id"]
        assert new_execution != legacy_execution
        rebound = reopened.lookup_submission(new_execution)
        assert rebound.portal_binding.draft_id == survivor.draft_id
        assert rebound.portal_binding.owner == survivor.owner


def test_bound_submission_retry_with_new_timestamp_succeeds_after_lost_draft_response(
    app_client, monkeypatch
):
    """A retry after a lost draft submission response succeeds despite a new submitted_at."""
    client, store = app_client
    draft_id = _create_ordinary_draft(client, subject="traveler-a")
    assert (
        client.post(f"/portal/review/{draft_id}/submit", headers=auth("traveler-a")).status_code
        == 200
    )
    draft = store.lookup_portal_draft(draft_id)
    execution = draft.submission_response.result_payload["execution_id"]
    stored = store.lookup_submission(execution)
    assert stored is not None and stored.portal_binding is not None
    review = store.lookup_manager_review_for_draft(draft_id)
    assert review is not None

    # Simulate a crash after record_submission persisted the bound proposal but before
    # record_portal_submission and create_manager_review completed.
    store.portal_drafts_by_id[draft_id] = replace(draft, submission_response=None)
    del store.manager_reviews.reviews_by_id[review.review_id]
    store._persist_state()

    # Retrying portal submit builds a fresh request with a newer submitted_at and must succeed.
    retry = client.post(f"/portal/review/{draft_id}/submit", headers=auth("traveler-a"))
    assert retry.status_code == 200, retry.text
    restored_draft = store.lookup_portal_draft(draft_id)
    assert restored_draft.submission_response is not None
    assert restored_draft.submission_response.result_payload["execution_id"] == execution
    assert store.lookup_manager_review_for_draft(draft_id) is not None

    # Planner API replay with a fresh submitted_at succeeds both while live and after eviction,
    # while changed answers still raise 409.
    fresh_request = stored.request.model_copy(
        update={"submitted_at": stored.request.submitted_at + timedelta(minutes=5)}
    )
    mutated_plan = stored.trip_plan.model_dump(mode="json")
    mutated_plan["purpose"] = "Tampered purpose"
    for evict in (False, True):
        if evict:
            monkeypatch.setattr("travel_plan_permission.http_service._PORTAL_MAX_DRAFTS", 1)
            store.save_portal_draft({"traveler_name": "Evicting traveler"})
            assert store.lookup_portal_draft(draft_id) is None
        replay_response = client.post(
            "/api/planner/proposals",
            headers=auth("traveler-a"),
            json={
                "trip_plan": stored.trip_plan.model_dump(mode="json"),
                "request": fresh_request.model_dump(mode="json"),
            },
        )
        assert replay_response.status_code == 200
        expected_response = stored.response.model_dump(mode="json")
        replay_payload = replay_response.json()
        assert replay_payload == expected_response
        result_payload = replay_payload["result_payload"]
        assert result_payload["execution_id"] == execution
        assert replay_payload["request_id"] == stored.response.request_id
        assert replay_payload["received_at"] == expected_response["received_at"]
        assert (
            client.post(
                "/api/planner/proposals",
                headers=auth("traveler-a"),
                json={
                    "trip_plan": mutated_plan,
                    "request": fresh_request.model_dump(mode="json"),
                },
            ).status_code
            == 409
        )


def test_same_owner_same_trip_drafts_decided_after_eviction_stay_independent(
    app_client, monkeypatch, tmp_path
):
    """Same owner's same-trip drafts stay independent even when decisions happen after eviction."""
    client, store = app_client
    shared_answers = _portal_form_payload()
    drafts = []
    for action in ("approve", "reject"):
        draft_id = _create_ordinary_draft(client, subject="traveler-a", answers=shared_answers)
        assert (
            client.post(f"/portal/review/{draft_id}/submit", headers=auth("traveler-a")).status_code
            == 200
        )
        execution = store.lookup_portal_draft(draft_id).submission_response.result_payload[
            "execution_id"
        ]
        review = store.lookup_manager_review_for_draft(draft_id)
        assert review is not None
        drafts.append((draft_id, execution, review.review_id, action))

    assert len({store.lookup_submission(e).trip_plan.trip_id for _, e, _, _ in drafts}) == 1
    assert len({e for _, e, _, _ in drafts}) == 2
    assert len({r for _, _, r, _ in drafts}) == 2

    # Evict both drafts BEFORE manager decisions are recorded.
    monkeypatch.setattr("travel_plan_permission.http_service._PORTAL_MAX_DRAFTS", 1)
    for index in range(3):
        store.save_portal_draft({"traveler_name": f"Evicting traveler {index}"})
    assert all(store.lookup_portal_draft(d) is None for d, _, _, _ in drafts)

    # Manager decisions succeed after eviction while foreign travelers stay blocked.
    for draft_id, _execution, review_id, action in drafts:
        assert (
            client.get(
                f"/portal/manager/reviews/{review_id}", headers=auth("traveler-b")
            ).status_code
            == 404
        )
        decision = client.post(
            f"/portal/manager/reviews/{review_id}/decision",
            headers=auth("manager", (Permission.APPROVE,)),
            data={"action": action, "rationale": f"Post-eviction {action} {draft_id}"},
            follow_redirects=False,
        )
        assert decision.status_code == 303, decision.text

    store.close()
    reloaded = PlannerProposalStore(state_path=_receipt_store_path(tmp_path))
    try:
        reloaded_client = _receipt_client(reloaded)
        planner = _planner(reloaded_client, "traveler-a")
        expected = {"approve": "approved", "reject": "rejected"}
        for _draft_id, execution, _review_id, _action in drafts:
            stored = reloaded.lookup_submission(execution)
            assert stored is not None
            # Repeating planner submission stays idempotent and keeps the other draft intact.
            replay = reloaded_client.post(
                "/api/planner/proposals",
                headers=auth("traveler-a"),
                json={
                    "trip_plan": stored.trip_plan.model_dump(mode="json"),
                    "request": stored.request.model_dump(mode="json"),
                },
            )
            assert replay.status_code == 200, replay.text
            assert replay.json()["result_payload"]["execution_id"] == execution
        for draft_id, execution, _review_id, action in drafts:
            stored = reloaded.lookup_submission(execution)
            status = planner.poll_status(
                proposal_id=stored.request.proposal_id, execution_id=execution
            )
            assert status.proposal_status.status.value == expected[action]
            assert [h.outcome for h in status.proposal_status.approval_history] == [
                expected[action]
            ]
            assert (
                status.proposal_status.approval_history[0].justification
                == f"Post-eviction {action} {draft_id}"
            )
    finally:
        reloaded.close()
