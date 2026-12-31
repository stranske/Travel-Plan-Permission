"""Tests for the durable audit-event log shipped with issue #999."""

from __future__ import annotations

import csv
import io
import json
import sqlite3
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from fastapi.testclient import TestClient

from travel_plan_permission import audit

PLANNER_FIXTURE_ROOT = Path(__file__).resolve().parents[1] / "fixtures" / "planner_integration"
_PLANNER_AUTH_HEADER = {"Authorization": "Bearer dev-token"}

if TYPE_CHECKING:
    from travel_plan_permission import http_service


@pytest.fixture
def store(tmp_path: Path) -> audit.SQLiteAuditEventStore:
    instance = audit.SQLiteAuditEventStore(tmp_path / "audit-events.sqlite3")
    instance.initialize()
    yield instance
    instance.close()


@pytest.fixture(autouse=True)
def isolated_default_store() -> None:
    """Reset the module-level default store before and after each test."""

    audit.reset_default_store()
    yield
    audit.reset_default_store()


def _event(
    event_type: str = audit.EVENT_AUTH_REQUEST,
    *,
    occurred_at: datetime | None = None,
    actor_subject: str = "alice",
    outcome: str = audit.OUTCOME_SUCCESS,
    metadata: dict[str, object] | None = None,
) -> audit.AuditEvent:
    return audit.AuditEvent(
        event_type=event_type,
        actor_subject=actor_subject,
        outcome=outcome,
        actor_role=None,
        target_kind="planner_route",
        target_id="GET /api/itineraries",
        metadata=metadata or {"foo": "bar"},
        occurred_at=occurred_at or datetime(2026, 4, 15, 12, 0, tzinfo=UTC),
    )


@pytest.mark.parametrize(
    ("metadata_json", "expected"),
    [
        pytest.param("", {}, id="empty"),
        pytest.param("   ", {}, id="whitespace"),
        pytest.param("{broken", {}, id="malformed"),
        pytest.param("null", {}, id="json-null"),
        pytest.param(None, {}, id="python-null"),
        pytest.param("[]", {}, id="empty-array"),
        pytest.param('["value"]', {}, id="array"),
        pytest.param('"value"', {}, id="string"),
        pytest.param("42", {}, id="number"),
        pytest.param("true", {}, id="boolean"),
        pytest.param(42, {}, id="non-string-number"),
        pytest.param({"key": "value"}, {}, id="non-string-object"),
        pytest.param("{}", {}, id="empty-object"),
        pytest.param(
            '{"transition":"approved","count":2,"nested":{"value":null}}',
            {"transition": "approved", "count": 2, "nested": {"value": None}},
            id="valid-object",
        ),
    ],
)
def test_pending_event_metadata_recovery_and_delivery(
    store: audit.SQLiteAuditEventStore,
    metadata_json: object,
    expected: dict[str, object],
) -> None:
    original = replace(_event(), actor_role="manager")
    serialized = original.as_row()
    serialized["metadata_json"] = metadata_json

    recovered = audit.pending_event_from_state(serialized)

    assert recovered == replace(original, metadata=expected)
    assert recovered.metadata.get("transition") == expected.get("transition")
    assert serialized["metadata_json"] == metadata_json
    audit.set_default_store(store)
    pending = [recovered]
    audit.flush_pending_outbox(pending)
    assert pending == []
    assert list(store.query()) == [recovered]


def test_pending_event_without_metadata_recovers() -> None:
    original = _event()
    serialized = original.as_row()
    del serialized["metadata_json"]

    assert audit.pending_event_from_state(serialized) == replace(original, metadata={})


class TestSQLiteAuditEventStore:
    def test_write_and_query_round_trip(self, store: audit.SQLiteAuditEventStore) -> None:
        event = _event(metadata={"endpoint": "GET /api/itineraries", "n": 1})
        store.write(event)

        results = list(store.query())
        assert len(results) == 1
        retrieved = results[0]
        assert retrieved.id == event.id
        assert retrieved.event_type == audit.EVENT_AUTH_REQUEST
        assert retrieved.actor_subject == "alice"
        assert retrieved.outcome == audit.OUTCOME_SUCCESS
        assert retrieved.metadata == {"endpoint": "GET /api/itineraries", "n": 1}
        assert retrieved.occurred_at == event.occurred_at

    def test_query_filters_by_window_and_event_type(
        self, store: audit.SQLiteAuditEventStore
    ) -> None:
        store.write(_event(occurred_at=datetime(2026, 4, 1, tzinfo=UTC)))
        store.write(
            _event(
                event_type=audit.EVENT_RBAC_ROLE_CHANGE,
                occurred_at=datetime(2026, 4, 15, tzinfo=UTC),
            )
        )
        store.write(_event(occurred_at=datetime(2026, 5, 1, tzinfo=UTC)))

        windowed = list(
            store.query(
                since=datetime(2026, 4, 10, tzinfo=UTC),
                until=datetime(2026, 4, 30, tzinfo=UTC),
            )
        )
        assert [event.event_type for event in windowed] == [audit.EVENT_RBAC_ROLE_CHANGE]

        all_auth = list(store.query(event_type=audit.EVENT_AUTH_REQUEST))
        assert len(all_auth) == 2

    def test_query_results_are_ordered_ascending(self, store: audit.SQLiteAuditEventStore) -> None:
        store.write(_event(occurred_at=datetime(2026, 5, 1, tzinfo=UTC)))
        store.write(_event(occurred_at=datetime(2026, 4, 1, tzinfo=UTC)))
        store.write(_event(occurred_at=datetime(2026, 4, 15, tzinfo=UTC)))

        ordered = [event.occurred_at for event in store.query()]
        assert ordered == sorted(ordered)

    def test_prune_removes_only_strictly_older_rows(
        self, store: audit.SQLiteAuditEventStore
    ) -> None:
        store.write(_event(occurred_at=datetime(2024, 1, 1, tzinfo=UTC)))
        cutoff_event = _event(occurred_at=datetime(2025, 1, 1, tzinfo=UTC))
        store.write(cutoff_event)
        store.write(_event(occurred_at=datetime(2026, 1, 1, tzinfo=UTC)))

        removed = store.prune(datetime(2025, 1, 1, tzinfo=UTC))
        assert removed == 1

        remaining = [event.occurred_at.year for event in store.query()]
        assert remaining == [2025, 2026]


class TestWriteAuditEventHelper:
    def test_uses_default_store_when_no_explicit_store(
        self, store: audit.SQLiteAuditEventStore
    ) -> None:
        audit.set_default_store(store)
        audit.write_audit_event(
            audit.EVENT_AUTH_REQUEST,
            actor_subject="bob",
            outcome=audit.OUTCOME_FAILURE,
            metadata={"reason_code": "auth.expired"},
        )
        rows = list(store.query())
        assert len(rows) == 1
        assert rows[0].actor_subject == "bob"
        assert rows[0].metadata["reason_code"] == "auth.expired"

    def test_null_default_store_is_silent(self) -> None:
        # No default store is installed; this should not raise and not persist.
        event = audit.write_audit_event(
            audit.EVENT_AUTH_REQUEST,
            actor_subject="charlie",
            outcome=audit.OUTCOME_SUCCESS,
        )
        assert isinstance(event, audit.AuditEvent)


class TestRetentionPrune:
    def test_default_retention_is_seven_years(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv(audit.RETENTION_ENV_VAR, raising=False)
        assert audit.configured_retention_days() == 365 * 7

    @pytest.mark.parametrize("raw", ["0", "-1", "-3650"])
    def test_zero_retention_is_rejected_not_clamped(
        self, monkeypatch: pytest.MonkeyPatch, raw: str
    ) -> None:
        monkeypatch.setenv(audit.RETENTION_ENV_VAR, raw)
        with pytest.raises(ValueError) as error:
            audit.configured_retention_days()
        assert audit.RETENTION_ENV_VAR in str(error.value)
        assert repr(raw) in str(error.value)

    @pytest.mark.parametrize("raw", ["garbage", "90d", "7.5", "", " "])
    def test_unparseable_retention_is_rejected_not_silently_defaulted(
        self, monkeypatch: pytest.MonkeyPatch, raw: str
    ) -> None:
        monkeypatch.setenv(audit.RETENTION_ENV_VAR, raw)
        with pytest.raises(ValueError) as error:
            audit.configured_retention_days()
        assert audit.RETENTION_ENV_VAR in str(error.value)
        assert repr(raw) in str(error.value)

    def test_prune_audit_events_uses_configured_window(
        self,
        monkeypatch: pytest.MonkeyPatch,
        store: audit.SQLiteAuditEventStore,
    ) -> None:
        monkeypatch.setenv(audit.RETENTION_ENV_VAR, "30")
        audit.set_default_store(store)
        now = datetime(2026, 4, 30, tzinfo=UTC)
        store.write(_event(occurred_at=now - timedelta(days=60)))
        store.write(_event(occurred_at=now - timedelta(days=10)))

        removed = audit.prune_audit_events(now=now)
        assert removed == 1
        assert len(list(store.query())) == 1


class TestCSVExport:
    def test_export_to_csv_filters_by_window(self, store: audit.SQLiteAuditEventStore) -> None:
        store.write(_event(occurred_at=datetime(2026, 3, 1, tzinfo=UTC)))
        store.write(
            _event(
                event_type=audit.EVENT_PROPOSAL_STATUS_CHANGE,
                occurred_at=datetime(2026, 4, 15, tzinfo=UTC),
                metadata={"to_status": "approved"},
            )
        )
        store.write(_event(occurred_at=datetime(2026, 5, 1, tzinfo=UTC)))

        buffer = io.StringIO()
        rows_written = audit.export_to_csv(
            buffer,
            since=datetime(2026, 4, 1, tzinfo=UTC),
            until=datetime(2026, 4, 30, tzinfo=UTC),
            store=store,
        )
        assert rows_written == 1
        buffer.seek(0)
        rows = list(csv.DictReader(buffer))
        assert len(rows) == 1
        assert rows[0]["event_type"] == audit.EVENT_PROPOSAL_STATUS_CHANGE
        assert "approved" in rows[0]["metadata_json"]

    def test_export_csv_header_matches_known_fields(
        self, store: audit.SQLiteAuditEventStore
    ) -> None:
        buffer = io.StringIO()
        audit.export_to_csv(buffer, store=store)
        buffer.seek(0)
        reader = csv.reader(buffer)
        header = next(reader)
        assert tuple(header) == audit.CSV_FIELDS


class TestPruneMainCLI:
    @pytest.mark.parametrize("raw", ["0", "-1", "-3650", "garbage", "90d", "7.5", "", " "])
    def test_prune_main_refuses_a_non_positive_env_retention_window(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capfd: pytest.CaptureFixture[str],
        raw: str,
    ) -> None:
        """Reject non-positive and malformed settings without changing stored events."""
        store_path = tmp_path / "audit.sqlite3"
        store = audit.SQLiteAuditEventStore(store_path)
        store.initialize()
        original = _event(occurred_at=datetime.now(UTC) - timedelta(days=2000))
        store.write(original)
        store.close()
        before = store_path.read_bytes()
        monkeypatch.setenv(audit.RETENTION_ENV_VAR, raw)

        rc = audit.prune_main(["--store-path", str(store_path)])

        assert rc != 0
        assert store_path.read_bytes() == before
        captured = capfd.readouterr()
        assert audit.RETENTION_ENV_VAR in captured.err
        assert repr(raw) in captured.err
        assert "pruned" not in captured.err
        reopened = audit.SQLiteAuditEventStore(store_path)
        reopened.initialize()
        try:
            assert list(reopened.query()) == [original]
        finally:
            reopened.close()

    @pytest.mark.parametrize("source, days", [("default", 2555), ("env", 30), ("cli", 365)])
    def test_prune_main_reports_and_applies_exact_cutoff(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capfd: pytest.CaptureFixture[str],
        source: str,
        days: int,
    ) -> None:
        now = datetime(2026, 9, 7, 20, 0, tzinfo=UTC)
        cutoff = now - timedelta(days=days)

        class FixedDatetime(datetime):
            @classmethod
            def now(cls, tz=None):
                return now.astimezone(tz)

        monkeypatch.setattr(audit, "datetime", FixedDatetime)
        monkeypatch.delenv(audit.RETENTION_ENV_VAR, raising=False)
        args = ["--store-path", str(tmp_path / "audit.sqlite3")]
        if source == "env":
            monkeypatch.setenv(audit.RETENTION_ENV_VAR, str(days))
        elif source == "cli":
            monkeypatch.setenv(audit.RETENTION_ENV_VAR, "invalid-but-overridden")
            args += ["--retention-days", str(days)]
        store = audit.SQLiteAuditEventStore(tmp_path / "audit.sqlite3")
        store.initialize()
        boundary = _event(occurred_at=cutoff)
        recent = _event(occurred_at=now)
        for event in [_event(occurred_at=cutoff - timedelta(microseconds=1)), boundary, recent]:
            store.write(event)
        store.close()
        original_prune = audit.SQLiteAuditEventStore.prune

        def inspect_prune(instance, actual_cutoff):
            # The operator sees the exact destructive window before deletion.
            captured = capfd.readouterr()
            assert f"{days} days" in captured.err
            assert cutoff.isoformat() in captured.err
            assert actual_cutoff == cutoff
            return original_prune(instance, actual_cutoff)

        monkeypatch.setattr(audit.SQLiteAuditEventStore, "prune", inspect_prune)
        assert audit.prune_main(args) == 0
        assert "pruned 1 audit events" in capfd.readouterr().err
        reopened = audit.SQLiteAuditEventStore(tmp_path / "audit.sqlite3")
        reopened.initialize()
        try:
            assert list(reopened.query()) == [boundary, recent]
        finally:
            reopened.close()

    @pytest.mark.parametrize("days", ["0", "-1"])
    def test_invalid_cli_retention_does_not_create_store(
        self,
        tmp_path: Path,
        capfd: pytest.CaptureFixture[str],
        days: str,
    ) -> None:
        store_path = tmp_path / "absent.sqlite3"
        assert (
            audit.prune_main(
                [
                    "--store-path",
                    str(store_path),
                    "--retention-days",
                    days,
                ]
            )
            != 0
        )
        assert not store_path.exists()
        assert "retention_days must be positive" in capfd.readouterr().err

    def test_prune_main_removes_events_outside_retention_window(
        self, tmp_path: Path, capfd: pytest.CaptureFixture[str]
    ) -> None:
        store_path = tmp_path / "audit.sqlite3"
        store = audit.SQLiteAuditEventStore(store_path)
        store.initialize()
        # 2019-01-01 is well beyond any reasonable retention window from "now"
        store.write(_event(occurred_at=datetime(2019, 1, 1, tzinfo=UTC)))
        store.write(_event(occurred_at=datetime(2026, 4, 28, tzinfo=UTC)))
        store.close()

        rc = audit.prune_main(["--retention-days", "365", "--store-path", str(store_path)])
        assert rc == 0
        captured = capfd.readouterr()
        assert "pruned 1 audit events" in captured.err

        store2 = audit.SQLiteAuditEventStore(store_path)
        store2.initialize()
        remaining = list(store2.query())
        store2.close()
        assert len(remaining) == 1
        assert remaining[0].occurred_at.year == 2026

    def test_prune_main_uses_default_store_path_env(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        store_path = tmp_path / "audit.sqlite3"
        store = audit.SQLiteAuditEventStore(store_path)
        store.initialize()
        store.write(_event(occurred_at=datetime(2019, 1, 1, tzinfo=UTC)))
        store.close()

        monkeypatch.setenv(audit.AUDIT_PATH_ENV_VAR, str(store_path))
        rc = audit.prune_main(["--retention-days", "365"])
        assert rc == 0

    def test_prune_main_no_events_pruned_when_all_recent(
        self, tmp_path: Path, capfd: pytest.CaptureFixture[str]
    ) -> None:
        store_path = tmp_path / "audit.sqlite3"
        store = audit.SQLiteAuditEventStore(store_path)
        store.initialize()
        store.write(_event(occurred_at=datetime(2026, 4, 28, tzinfo=UTC)))
        store.close()

        rc = audit.prune_main(["--retention-days", "365", "--store-path", str(store_path)])
        assert rc == 0
        captured = capfd.readouterr()
        assert "pruned 0 audit events" in captured.err


class TestExportCLI:
    def test_export_main_writes_csv_for_window(
        self,
        tmp_path: Path,
        capfd: pytest.CaptureFixture[str],
    ) -> None:
        store_path = tmp_path / "audit.sqlite3"
        store = audit.SQLiteAuditEventStore(store_path)
        store.initialize()
        try:
            store.write(_event(occurred_at=datetime(2026, 4, 15, tzinfo=UTC)))
            store.write(_event(occurred_at=datetime(2026, 5, 5, tzinfo=UTC)))
        finally:
            store.close()

        out_path = tmp_path / "out.csv"
        rc = audit.export_main(
            [
                "--since",
                "2026-04-01",
                "--until",
                "2026-04-30",
                "--store-path",
                str(store_path),
                "--output",
                str(out_path),
            ]
        )
        assert rc == 0
        captured = capfd.readouterr()
        assert "exported 1 audit events" in captured.err
        rows = list(csv.DictReader(out_path.read_text(encoding="utf-8").splitlines()))
        assert len(rows) == 1

    def test_export_main_rejects_inverted_window(self, tmp_path: Path) -> None:
        store_path = tmp_path / "audit.sqlite3"
        store = audit.SQLiteAuditEventStore(store_path)
        store.initialize()
        store.close()

        with pytest.raises(SystemExit):
            audit.export_main(
                [
                    "--since",
                    "2026-04-30",
                    "--until",
                    "2026-04-01",
                    "--store-path",
                    str(store_path),
                ]
            )

    def test_export_main_returns_nonzero_when_store_missing(self, tmp_path: Path) -> None:
        rc = audit.export_main(
            [
                "--since",
                "2026-04-01",
                "--until",
                "2026-04-30",
                "--store-path",
                str(tmp_path / "missing.sqlite3"),
            ]
        )
        assert rc == 2

    def test_export_main_returns_3_on_schema_mismatch(self, tmp_path: Path) -> None:
        store_path = tmp_path / "bad.sqlite3"
        store_path.write_bytes(b"not a valid sqlite database file")

        rc = audit.export_main(
            [
                "--since",
                "2026-04-01",
                "--until",
                "2026-04-30",
                "--store-path",
                str(store_path),
            ]
        )
        assert rc == 3

    def test_export_main_returns_3_when_audit_events_columns_mismatch(self, tmp_path: Path) -> None:
        store_path = tmp_path / "bad-schema.sqlite3"
        conn = sqlite3.connect(store_path)
        try:
            conn.execute("CREATE TABLE audit_events (id TEXT PRIMARY KEY, occurred_at TEXT)")
        finally:
            conn.close()

        rc = audit.export_main(
            [
                "--since",
                "2026-04-01",
                "--until",
                "2026-04-30",
                "--store-path",
                str(store_path),
            ]
        )
        assert rc == 3

    def test_export_main_writes_to_stdout_by_default(
        self,
        tmp_path: Path,
        capfd: pytest.CaptureFixture[str],
    ) -> None:
        store_path = tmp_path / "audit.sqlite3"
        store = audit.SQLiteAuditEventStore(store_path)
        store.initialize()
        try:
            store.write(_event(occurred_at=datetime(2026, 4, 15, tzinfo=UTC)))
        finally:
            store.close()

        rc = audit.export_main(
            [
                "--since",
                "2026-04-01",
                "--until",
                "2026-04-30",
                "--store-path",
                str(store_path),
                # --output defaults to "-" (stdout)
            ]
        )
        assert rc == 0
        captured = capfd.readouterr()
        assert "event_type" in captured.out

    def test_export_main_warns_on_unknown_event_type(
        self,
        tmp_path: Path,
        capfd: pytest.CaptureFixture[str],
    ) -> None:
        store_path = tmp_path / "audit.sqlite3"
        store = audit.SQLiteAuditEventStore(store_path)
        store.initialize()
        store.close()

        rc = audit.export_main(
            [
                "--since",
                "2026-04-01",
                "--until",
                "2026-04-30",
                "--store-path",
                str(store_path),
                "--event-type",
                "unknown.custom_type",
            ]
        )
        assert rc == 0
        captured = capfd.readouterr()
        assert "warning" in captured.err
        assert "unknown.custom_type" in captured.err


class TestEmitPoints:
    """Integration checks that the listed boundaries write durable events."""

    def test_mint_bootstrap_token_emits_audit_event(
        self, store: audit.SQLiteAuditEventStore
    ) -> None:
        from travel_plan_permission import planner_auth

        audit.set_default_store(store)
        token = planner_auth.mint_bootstrap_token(
            subject="trip-planner-local",
            permissions=(planner_auth.Permission.VIEW, planner_auth.Permission.CREATE),
            provider="azure_ad",
            secret="x" * 32,
            expires_in_seconds=300,
        )
        assert token

        rows = list(store.query(event_type=audit.EVENT_AUTH_BOOTSTRAP_MINT))
        assert len(rows) == 1
        assert rows[0].actor_subject == "trip-planner-local"
        assert rows[0].metadata["provider"] == "azure_ad"
        assert rows[0].metadata["audience"] == "planner-service"

    def test_authenticate_request_failure_emits_failure_event(
        self,
        store: audit.SQLiteAuditEventStore,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from travel_plan_permission import planner_auth

        audit.set_default_store(store)
        monkeypatch.setenv("TPP_BASE_URL", "https://tpp.example/")
        monkeypatch.setenv("TPP_OIDC_PROVIDER", "azure_ad")
        monkeypatch.setenv("TPP_AUTH_MODE", "static-token")
        monkeypatch.setenv("TPP_ACCESS_TOKEN", "secret-token")
        monkeypatch.setenv("TPP_OIDC_ISSUER", "https://login.microsoftonline.com/tenant/v2.0")
        monkeypatch.setenv(
            "TPP_OIDC_JWKS_URL",
            "https://login.microsoftonline.com/common/discovery/v2.0/keys",
        )
        monkeypatch.setenv("TPP_OIDC_AUDIENCE", "planner-service")

        config = planner_auth.PlannerAuthConfig.from_env()
        with pytest.raises(PermissionError):
            planner_auth.authenticate_request(
                "Bearer wrong-token",
                config=config,
                required_permission=planner_auth.Permission.VIEW,
                route="GET /api/itineraries",
            )

        rows = list(store.query(event_type=audit.EVENT_AUTH_REQUEST))
        assert len(rows) == 1
        assert rows[0].outcome == audit.OUTCOME_FAILURE
        assert rows[0].metadata["reason_code"] == "auth.invalid_bearer"
        assert rows[0].metadata["auth_mode"] == "static-token"
        assert rows[0].target_id == "GET /api/itineraries"

    def test_authenticate_request_success_emits_success_event(
        self,
        store: audit.SQLiteAuditEventStore,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from travel_plan_permission import planner_auth

        audit.set_default_store(store)
        monkeypatch.setenv("TPP_BASE_URL", "https://tpp.example/")
        monkeypatch.setenv("TPP_OIDC_PROVIDER", "azure_ad")
        monkeypatch.setenv("TPP_AUTH_MODE", "static-token")
        monkeypatch.setenv("TPP_ACCESS_TOKEN", "secret-token")
        monkeypatch.setenv("TPP_OIDC_ISSUER", "https://login.microsoftonline.com/tenant/v2.0")
        monkeypatch.setenv(
            "TPP_OIDC_JWKS_URL",
            "https://login.microsoftonline.com/common/discovery/v2.0/keys",
        )
        monkeypatch.setenv("TPP_OIDC_AUDIENCE", "planner-service")
        config = planner_auth.PlannerAuthConfig.from_env()

        context = planner_auth.authenticate_request(
            "Bearer secret-token",
            config=config,
            required_permission=planner_auth.Permission.VIEW,
            route="GET /api/itineraries",
        )
        assert context.subject  # sanity

        rows = list(store.query(event_type=audit.EVENT_AUTH_REQUEST))
        assert len(rows) == 1
        assert rows[0].outcome == audit.OUTCOME_SUCCESS
        assert rows[0].target_id == "GET /api/itineraries"
        assert rows[0].metadata["auth_mode"] == "static-token"

    def test_authenticate_request_known_subject_failure_records_subject(
        self,
        store: audit.SQLiteAuditEventStore,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from travel_plan_permission import planner_auth

        audit.set_default_store(store)
        monkeypatch.setenv("TPP_BASE_URL", "https://tpp.example/")
        monkeypatch.setenv("TPP_OIDC_PROVIDER", "azure_ad")
        monkeypatch.setenv("TPP_AUTH_MODE", "static-token")
        monkeypatch.setenv("TPP_ACCESS_TOKEN", "secret-token")

        config = planner_auth.PlannerAuthConfig.from_env()
        with pytest.raises(PermissionError):
            planner_auth.authenticate_request(
                "Bearer secret-token",
                config=config,
                required_permission=planner_auth.Permission.APPROVE,
                route="POST /portal/manager/reviews/{review_id}/decision",
            )

        rows = list(store.query(event_type=audit.EVENT_AUTH_REQUEST))
        assert len(rows) == 1
        assert rows[0].outcome == audit.OUTCOME_FAILURE
        assert rows[0].actor_subject == "planner-static-client"
        assert rows[0].metadata["reason_code"] == "auth.insufficient_permission"
        assert rows[0].metadata["permissions"] == ["view", "create"]
        assert rows[0].target_id == "POST /portal/manager/reviews/{review_id}/decision"

    def test_authenticate_request_config_error_emits_failure_event(
        self,
        store: audit.SQLiteAuditEventStore,
    ) -> None:
        from travel_plan_permission import planner_auth

        audit.set_default_store(store)
        # Build a config that is not ready (auth_mode is None → config.is_ready is False)
        config = planner_auth.PlannerAuthConfig(
            base_url="https://tpp.example/",
            oidc_provider="google",
            auth_mode=None,
            access_token_configured=False,
            bootstrap_secret_configured=False,
            bootstrap_ttl_seconds=900,
            oidc_audience=None,
            oidc_role_map_configured=False,
            oidc_role_map={},
            oidc_subject_claim="sub",
            missing_config=("TPP_AUTH_MODE",),
            invalid_config=(),
        )

        with pytest.raises(ValueError, match="not ready"):
            planner_auth.authenticate_request(
                "Bearer some-token",
                config=config,
                required_permission=planner_auth.Permission.VIEW,
                route="GET /planner/policy/snapshot",
            )

        rows = list(store.query(event_type=audit.EVENT_AUTH_REQUEST))
        assert len(rows) == 1
        assert rows[0].outcome == audit.OUTCOME_FAILURE
        assert rows[0].metadata["reason_code"] == "config.not_ready"
        assert rows[0].metadata["auth_mode"] == "unconfigured"
        assert rows[0].target_id == "GET /planner/policy/snapshot"

    def test_role_change_request_emits_event(self, store: audit.SQLiteAuditEventStore) -> None:
        from travel_plan_permission.security import RoleName, SecurityModel

        audit.set_default_store(store)
        model = SecurityModel()
        request = model.request_role_change("alice", "bob", RoleName.APPROVER)

        rows = list(store.query(event_type=audit.EVENT_RBAC_ROLE_CHANGE))
        assert len(rows) == 1
        assert rows[0].actor_subject == "alice"
        assert rows[0].target_id == "bob"
        assert rows[0].metadata["transition"] == "requested"
        assert rows[0].metadata["request_id"] == request.request_id

    def test_role_change_approve_emits_event(self, store: audit.SQLiteAuditEventStore) -> None:
        from travel_plan_permission.security import RoleName, SecurityModel

        audit.set_default_store(store)
        model = SecurityModel(user_roles={"admin": RoleName.SYSTEM_ADMIN})
        request = model.request_role_change("alice", "bob", RoleName.APPROVER)
        model.approve_role_change("admin", RoleName.SYSTEM_ADMIN, request.request_id)

        approvals = [
            row
            for row in store.query(event_type=audit.EVENT_RBAC_ROLE_CHANGE)
            if row.metadata.get("transition") == "approved"
        ]
        assert len(approvals) == 1
        assert approvals[0].actor_role == RoleName.SYSTEM_ADMIN.value

    def test_spoofed_role_change_admin_role_emits_failure(
        self, store: audit.SQLiteAuditEventStore
    ) -> None:
        from travel_plan_permission.security import (
            RoleChangeState,
            RoleName,
            SecurityModel,
        )

        audit.set_default_store(store)
        model = SecurityModel(user_roles={"eve": RoleName.APPROVER})
        request = model.request_role_change("alice", "bob", RoleName.FINANCE_ADMIN)

        with pytest.raises(PermissionError, match="matching assigned admin role"):
            model.approve_role_change("eve", RoleName.SYSTEM_ADMIN, request.request_id)

        failures = [
            row
            for row in store.query(event_type=audit.EVENT_RBAC_ROLE_CHANGE)
            if row.metadata.get("transition") == "approve"
        ]
        assert len(failures) == 1
        assert failures[0].outcome == audit.OUTCOME_FAILURE
        assert failures[0].actor_role == RoleName.APPROVER.value
        assert failures[0].metadata["reason_code"] == "rbac.role_claim_mismatch"
        assert failures[0].metadata["claimed_role"] == RoleName.SYSTEM_ADMIN.value
        assert failures[0].metadata["assigned_role"] == RoleName.APPROVER.value
        assert request.state == RoleChangeState.PENDING_APPROVAL

    def test_proposal_status_change_emits_from_to_status(
        self, store: audit.SQLiteAuditEventStore
    ) -> None:
        from decimal import Decimal

        from travel_plan_permission.http_service import PlannerProposalStore
        from travel_plan_permission.models import TripPlan
        from travel_plan_permission.policy_api import (
            PlannerPolicySnapshot,
            PolicyCheckResult,
        )
        from travel_plan_permission.review_workflow import ReviewAction, ReviewStatus

        audit.set_default_store(store)

        trip = TripPlan(
            trip_id="T-001",
            traveler_name="Alice",
            destination="New York",
            departure_date=datetime(2026, 5, 1, tzinfo=UTC).date(),
            return_date=datetime(2026, 5, 5, tzinfo=UTC).date(),
            purpose="Conference",
            estimated_cost=Decimal("1500.00"),
        )
        policy_result = PolicyCheckResult(status="pass", issues=[], policy_version="v1")
        from travel_plan_permission.policy_api import PlannerAuthContract, PlannerVersionContract

        policy_snapshot = PlannerPolicySnapshot(
            trip_id="T-001",
            freshness="current",
            generated_at=datetime(2026, 4, 30, tzinfo=UTC),
            expires_at=datetime(2026, 5, 30, tzinfo=UTC),
            policy_status="pass",
            auth=PlannerAuthContract(
                endpoint="/planner/policy/snapshot",
                required_permission="view",
                auth_scheme="bearer",
            ),
            versioning=PlannerVersionContract(
                contract_version="1.0",
                policy_version="v1",
                compatible_with_planner_cache=True,
                etag="abc123",
            ),
        )

        proposal_store = PlannerProposalStore()
        review = proposal_store.manager_reviews.create_or_get(
            draft_id="draft-001",
            trip_plan=trip,
            policy_snapshot=policy_snapshot,
            policy_result=policy_result,
        )
        assert review.status == ReviewStatus.PENDING_MANAGER_REVIEW

        proposal_store.apply_manager_review_action(
            review.review_id,
            action=ReviewAction.APPROVE,
            actor_id="manager-alice",
            rationale="Approved per budget policy.",
        )

        rows = list(store.query(event_type=audit.EVENT_PROPOSAL_STATUS_CHANGE))
        assert len(rows) == 1
        row = rows[0]
        assert row.outcome == ReviewStatus.APPROVED.value
        assert row.metadata["from_status"] == ReviewStatus.PENDING_MANAGER_REVIEW.value
        assert row.metadata["to_status"] == ReviewStatus.APPROVED.value
        assert row.target_kind == "manager_review"
        assert row.target_id == review.review_id


def _seed_pending_manager_review(
    store: http_service.PlannerProposalStore,
    *,
    review_id: str = "audit-atomicity-review",
    draft_id: str = "audit-atomicity-draft",
) -> str:
    from decimal import Decimal

    from travel_plan_permission.models import TripPlan
    from travel_plan_permission.policy_api import (
        PlannerAuthContract,
        PlannerPolicySnapshot,
        PlannerVersionContract,
        PolicyCheckResult,
    )
    from travel_plan_permission.review_workflow import ReviewRequest, ReviewStatus

    trip = TripPlan(
        trip_id="T-atomic",
        traveler_name="Alice",
        destination="New York",
        departure_date=datetime(2026, 5, 1, tzinfo=UTC).date(),
        return_date=datetime(2026, 5, 5, tzinfo=UTC).date(),
        purpose="Conference",
        estimated_cost=Decimal("1500.00"),
    )
    policy_result = PolicyCheckResult(status="pass", issues=[], policy_version="v1")
    policy_snapshot = PlannerPolicySnapshot(
        trip_id="T-atomic",
        freshness="current",
        generated_at=datetime(2026, 4, 30, tzinfo=UTC),
        expires_at=datetime(2026, 5, 30, tzinfo=UTC),
        policy_status="pass",
        auth=PlannerAuthContract(
            endpoint="/planner/policy/snapshot",
            required_permission="view",
            auth_scheme="bearer",
        ),
        versioning=PlannerVersionContract(
            contract_version="1.0",
            policy_version="v1",
            compatible_with_planner_cache=True,
            etag="abc123",
        ),
    )
    now = datetime.now(UTC)
    review = ReviewRequest(
        review_id=review_id,
        draft_id=draft_id,
        trip_plan=trip,
        policy_snapshot=policy_snapshot,
        policy_result=policy_result,
        status=ReviewStatus.PENDING_MANAGER_REVIEW,
        submitted_at=now,
        updated_at=now,
        history=(),
    )
    store.manager_reviews.reviews_by_id[review.review_id] = review
    store.manager_reviews.review_ids_by_draft_id[review.draft_id] = review.review_id
    return review.review_id


def test_audit_event_is_discarded_when_state_persistence_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from travel_plan_permission import http_service
    from travel_plan_permission.review_workflow import ReviewAction, ReviewStatus

    state_path = tmp_path / "portal-state.sqlite3"
    audit_path = tmp_path / "audit.sqlite3"
    monkeypatch.setenv(audit.AUDIT_PATH_ENV_VAR, str(audit_path))
    audit.open_default_store(audit_path)
    store = http_service.PlannerProposalStore(state_path=state_path)
    review_id = _seed_pending_manager_review(store)
    store._persist_state()
    assert store.store is not None

    def fail_save_snapshot(_snapshot: dict[str, object], *, replace: bool = False) -> None:
        del replace
        raise RuntimeError("forced portal-state persistence failure")

    store.store.save_snapshot = fail_save_snapshot  # type: ignore[method-assign]

    with pytest.raises(RuntimeError, match="forced portal-state persistence failure"):
        store.apply_manager_review_action(
            review_id,
            action=ReviewAction.APPROVE,
            actor_id="manager-17",
            rationale="Approved by the atomicity test.",
        )

    in_memory = store.lookup_manager_review(review_id)
    reloaded = http_service.PlannerProposalStore(state_path=state_path)
    restored = reloaded.lookup_manager_review(review_id)
    durable = audit.get_default_store()
    action_events = list(durable.query(event_type=audit.EVENT_PROPOSAL_STATUS_CHANGE))

    assert in_memory is not None
    assert in_memory.status == ReviewStatus.PENDING_MANAGER_REVIEW
    assert restored is not None
    assert restored.status == ReviewStatus.PENDING_MANAGER_REVIEW
    assert len(action_events) == 0


def test_proposal_submission_rolls_back_when_state_persistence_fails(
    tmp_path: Path,
) -> None:
    """A rejected durable write must not leave a queryable in-memory proposal."""
    from decimal import Decimal

    from travel_plan_permission import http_service
    from travel_plan_permission.models import TripPlan
    from travel_plan_permission.policy_api import (
        PlannerProposalSubmissionRequest,
        submit_proposal,
    )

    state_path = tmp_path / "portal-state.sqlite3"
    store = http_service.PlannerProposalStore(state_path=state_path)
    trip = TripPlan(
        trip_id="T-submission-atomicity",
        traveler_name="Alice",
        destination="New York",
        departure_date=datetime(2026, 5, 1, tzinfo=UTC).date(),
        return_date=datetime(2026, 5, 5, tzinfo=UTC).date(),
        purpose="Conference",
        estimated_cost=Decimal("1500.00"),
    )
    request = PlannerProposalSubmissionRequest(
        trip_id=trip.trip_id,
        proposal_id="proposal-submission-atomicity",
        proposal_version="v1",
    )
    response = submit_proposal(trip, request)
    execution_id = response.result_payload["execution_id"]
    assert isinstance(execution_id, str)
    assert store.store is not None

    def fail_save_snapshot(_snapshot: dict[str, object], *, replace: bool = False) -> None:
        del replace
        raise RuntimeError("forced proposal-state persistence failure")

    store.store.save_snapshot = fail_save_snapshot  # type: ignore[method-assign]

    with pytest.raises(RuntimeError, match="forced proposal-state persistence failure"):
        store.record_submission(trip, request, response)

    assert store.lookup_trip_plan(trip.trip_id) is None
    assert store.lookup_submission(execution_id) is None
    assert store.pending_audit_events == []

    reloaded = http_service.PlannerProposalStore(state_path=state_path)
    assert reloaded.lookup_trip_plan(trip.trip_id) is None
    assert reloaded.lookup_submission(execution_id) is None


def test_manager_action_retries_durable_audit_outbox_after_delivery_failure(
    tmp_path: Path,
) -> None:
    from travel_plan_permission import http_service
    from travel_plan_permission.review_workflow import ReviewAction, ReviewStatus

    class FailingAuditStore:
        def write(self, _event: audit.AuditEvent) -> None:
            raise OSError("forced audit delivery failure")

    state_path = tmp_path / "portal-state.sqlite3"
    proposal_store = http_service.PlannerProposalStore(state_path=state_path)
    review_id = _seed_pending_manager_review(proposal_store)
    proposal_store._persist_state()
    audit.set_default_store(FailingAuditStore())  # type: ignore[arg-type]

    updated = proposal_store.apply_manager_review_action(
        review_id,
        action=ReviewAction.APPROVE,
        actor_id="manager-17",
        rationale="Approve while audit delivery is unavailable.",
    )

    assert updated.status == ReviewStatus.APPROVED
    reloaded = http_service.PlannerProposalStore(state_path=state_path)
    restored = reloaded.lookup_manager_review(review_id)
    assert restored is not None
    assert restored.status == ReviewStatus.APPROVED
    assert len(reloaded.pending_audit_events) == 1

    durable = audit.SQLiteAuditEventStore(tmp_path / "audit.sqlite3")
    durable.initialize()
    audit.set_default_store(durable)
    reloaded._flush_pending_audit_events()

    assert len(reloaded.pending_audit_events) == 0
    assert len(list(durable.query(event_type=audit.EVENT_PROPOSAL_STATUS_CHANGE))) == 1
    durable.close()


def test_audit_event_survives_a_successful_action(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from travel_plan_permission import http_service
    from travel_plan_permission.review_workflow import ReviewAction, ReviewStatus

    state_path = tmp_path / "portal-state.sqlite3"
    audit_path = tmp_path / "audit.sqlite3"
    monkeypatch.setenv(audit.AUDIT_PATH_ENV_VAR, str(audit_path))
    audit.open_default_store(audit_path)
    store = http_service.PlannerProposalStore(state_path=state_path)
    review_id = _seed_pending_manager_review(store)
    store._persist_state()

    store.apply_manager_review_action(
        review_id,
        action=ReviewAction.APPROVE,
        actor_id="manager-17",
        rationale="Approved by the atomicity test.",
    )

    reloaded = http_service.PlannerProposalStore(state_path=state_path)
    restored = reloaded.lookup_manager_review(review_id)
    durable = audit.get_default_store()
    action_events = list(durable.query(event_type=audit.EVENT_PROPOSAL_STATUS_CHANGE))

    assert restored is not None
    assert restored.status == ReviewStatus.APPROVED
    assert len(action_events) == 1
    assert action_events[0].metadata["to_status"] == ReviewStatus.APPROVED.value


def test_proposal_submission_events_maps_dispositions_to_audit_rows() -> None:
    """Blocked refusals emit one non-retryable attempt; accepted paths emit created+submitted."""

    blocked = audit.proposal_submission_events(
        proposal_id="proposal-blocked",
        trip_id="trip-blocked",
        execution_id="exec-blocked",
        disposition="blocked_by_policy",
        blocking_codes=["fare_evidence"],
    )
    assert len(blocked) == 1
    blocked_event = blocked[0]
    assert blocked_event.event_type == audit.EVENT_PROPOSAL_SUBMISSION_ATTEMPT
    assert blocked_event.outcome == "blocked_by_policy"
    assert blocked_event.target_id == "proposal-blocked"
    assert blocked_event.metadata == {
        "trip_id": "trip-blocked",
        "execution_id": "exec-blocked",
        "retryable": False,
        "blocking_codes": ["fare_evidence"],
    }

    unavailable = audit.proposal_submission_events(
        proposal_id="proposal-unavailable",
        trip_id="trip-unavailable",
        execution_id="exec-unavailable",
        disposition="unavailable",
    )
    assert len(unavailable) == 1
    assert unavailable[0].event_type == audit.EVENT_PROPOSAL_SUBMISSION_ATTEMPT
    assert unavailable[0].outcome == "unavailable"
    assert unavailable[0].metadata["retryable"] is True
    assert "blocking_codes" not in unavailable[0].metadata

    submitted = audit.proposal_submission_events(
        proposal_id="proposal-accepted",
        trip_id="trip-accepted",
        execution_id="exec-accepted",
        disposition="submitted",
    )
    assert [(event.event_type, event.outcome) for event in submitted] == [
        (audit.EVENT_PROPOSAL_CREATED, audit.OUTCOME_SUCCESS),
        (audit.EVENT_PROPOSAL_STATUS_CHANGE, "submitted"),
    ]
    assert submitted[0].metadata["trip_id"] == "trip-accepted"
    assert submitted[0].metadata["execution_id"] == "exec-accepted"


def _dated_planner_trip_plan(*, fare_evidence_attached: bool) -> dict[str, object]:
    trip_plan = json.loads(
        (PLANNER_FIXTURE_ROOT / "proposal_submission.json").read_text(encoding="utf-8")
    )
    departure = date.today() + timedelta(days=45)
    trip_plan.update(
        {
            "departure_date": departure.isoformat(),
            "return_date": (departure + timedelta(days=2)).isoformat(),
            "booking_date": date.today().isoformat(),
            "fare_evidence_attached": fare_evidence_attached,
        }
    )
    return trip_plan


def _proposal_audit_events_on_disk(
    audit_path: Path,
    proposal_id: str,
) -> list[audit.AuditEvent]:
    audit.get_default_store().close()
    audit.reset_default_store()
    audit_store = audit.SQLiteAuditEventStore(audit_path)
    audit_store.initialize()
    try:
        return [event for event in audit_store.query() if event.target_id == proposal_id]
    finally:
        audit_store.close()


def _set_planner_http_test_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TPP_BASE_URL", "http://127.0.0.1:8000")
    monkeypatch.setenv("TPP_OIDC_PROVIDER", "google")
    monkeypatch.setenv("TPP_AUTH_MODE", "static-token")
    monkeypatch.setenv("TPP_ACCESS_TOKEN", "dev-token")
    monkeypatch.setenv("TPP_HANDOFF_SIGNING_SECRET", "test-handoff-signing-secret")


def test_http_proposal_submission_audit_rows_distinguish_outcomes(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """HTTP submissions must map blocked, accepted, and unavailable rows in SQLite."""
    from travel_plan_permission.http_service import PlannerProposalStore, create_app

    _set_planner_http_test_env(monkeypatch)
    state_path = tmp_path / "proposal-audit-state.sqlite3"
    audit_path = tmp_path / "proposal-audit-events.sqlite3"
    monkeypatch.setenv(audit.AUDIT_PATH_ENV_VAR, str(audit_path))

    accepted_plan = _dated_planner_trip_plan(fare_evidence_attached=True)
    blocked_plan = _dated_planner_trip_plan(fare_evidence_attached=False)
    unavailable_plan = _dated_planner_trip_plan(fare_evidence_attached=True)

    accepted_request = {
        "trip_id": accepted_plan["trip_id"],
        "proposal_id": "proposal-accepted-control",
        "proposal_version": "v1",
    }
    blocked_request = {
        "trip_id": blocked_plan["trip_id"],
        "proposal_id": "proposal-blocked-fare",
        "proposal_version": "v1",
        "request_id": "submit-blocked-fare",
    }
    unavailable_request = {
        "trip_id": unavailable_plan["trip_id"],
        "proposal_id": "proposal-unavailable-transport",
        "proposal_version": "v1",
        "request_id": "submit-unavailable-transport",
        "service_available": False,
    }

    with TestClient(create_app(PlannerProposalStore(state_path=state_path))) as client:
        accepted = client.post(
            "/api/planner/proposals",
            headers=_PLANNER_AUTH_HEADER,
            json={"trip_plan": accepted_plan, "request": accepted_request},
        )
        blocked = client.post(
            "/api/planner/proposals",
            headers=_PLANNER_AUTH_HEADER,
            json={"trip_plan": blocked_plan, "request": blocked_request},
        )
        unavailable = client.post(
            "/api/planner/proposals",
            headers=_PLANNER_AUTH_HEADER,
            json={"trip_plan": unavailable_plan, "request": unavailable_request},
        )

    assert accepted.status_code == 200
    assert accepted.json()["submission_status"] == "pending"
    assert blocked.status_code == 200
    blocked_body = blocked.json()
    assert blocked_body["submission_status"] == "failed"
    assert blocked_body["result_payload"]["queue_state"] == "blocked_by_policy"
    blocked_execution_id = blocked_body["result_payload"]["execution_id"]
    assert unavailable.status_code == 503
    assert unavailable.json()["submission_status"] == "unavailable"

    accepted_events = _proposal_audit_events_on_disk(audit_path, accepted_request["proposal_id"])
    blocked_events = _proposal_audit_events_on_disk(audit_path, blocked_request["proposal_id"])
    unavailable_events = _proposal_audit_events_on_disk(
        audit_path, unavailable_request["proposal_id"]
    )

    assert [(event.event_type, event.outcome) for event in accepted_events] == [
        (audit.EVENT_PROPOSAL_CREATED, audit.OUTCOME_SUCCESS),
        (audit.EVENT_PROPOSAL_STATUS_CHANGE, "submitted"),
    ]
    assert [(event.event_type, event.outcome) for event in unavailable_events] == [
        (audit.EVENT_PROPOSAL_SUBMISSION_ATTEMPT, "unavailable"),
    ]
    assert unavailable_events[0].metadata["retryable"] is True

    assert len(blocked_events) == 1
    blocked_event = blocked_events[0]
    assert blocked_event.event_type == audit.EVENT_PROPOSAL_SUBMISSION_ATTEMPT
    assert blocked_event.outcome == "blocked_by_policy"
    assert blocked_event.metadata["trip_id"] == blocked_plan["trip_id"]
    assert blocked_event.metadata["execution_id"] == blocked_execution_id
    assert blocked_event.metadata["retryable"] is False
    assert "fare_evidence" in blocked_event.metadata["blocking_codes"]
    assert all(
        event.event_type not in {audit.EVENT_PROPOSAL_CREATED, audit.EVENT_PROPOSAL_STATUS_CHANGE}
        for event in blocked_events
    )

    with TestClient(create_app(PlannerProposalStore(state_path=state_path))) as client:
        retry_blocked = client.post(
            "/api/planner/proposals",
            headers=_PLANNER_AUTH_HEADER,
            json={"trip_plan": blocked_plan, "request": blocked_request},
        )
        assert retry_blocked.status_code == 200
        assert retry_blocked.json() == blocked_body

    blocked_events_after_retry = _proposal_audit_events_on_disk(
        audit_path, blocked_request["proposal_id"]
    )
    assert blocked_events_after_retry == blocked_events


def test_invalid_request_writes_no_action_audit_event(
    store: audit.SQLiteAuditEventStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from travel_plan_permission import planner_auth

    audit.set_default_store(store)
    monkeypatch.setenv("TPP_BASE_URL", "https://tpp.example/")
    monkeypatch.setenv("TPP_OIDC_PROVIDER", "azure_ad")
    monkeypatch.setenv("TPP_AUTH_MODE", "static-token")
    monkeypatch.setenv("TPP_ACCESS_TOKEN", "secret-token")

    config = planner_auth.PlannerAuthConfig.from_env()
    with pytest.raises(PermissionError):
        planner_auth.authenticate_request(
            "Bearer wrong-token",
            config=config,
            required_permission=planner_auth.Permission.VIEW,
            route="GET /api/itineraries",
        )

    auth_events = list(store.query(event_type=audit.EVENT_AUTH_REQUEST))
    action_events = list(store.query(event_type=audit.EVENT_PROPOSAL_STATUS_CHANGE))
    assert len(auth_events) == 1
    assert auth_events[0].outcome == audit.OUTCOME_FAILURE
    assert len(action_events) == 0
