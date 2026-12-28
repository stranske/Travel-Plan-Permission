"""Tests for the portal state persistence backends and resolver."""

from __future__ import annotations

import json
import os
import queue
import sqlite3
import subprocess
import sys
import threading
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from fastapi import HTTPException

from travel_plan_permission import http_service
from travel_plan_permission.http_contract_models import PortalReceiptBinding
from travel_plan_permission.http_service import _PORTAL_MAX_DRAFTS, PlannerProposalStore
from travel_plan_permission.models import (
    ExceptionApprovalLevel,
    ExceptionRequest,
    ExceptionStatus,
    ExceptionType,
    InvalidExceptionTransition,
)
from travel_plan_permission.persistence import (
    JsonPortalStateStore,
    SQLitePortalStateStore,
    maybe_import_legacy_state,
    resolve_portal_state_store,
)
from travel_plan_permission.persistence.resolver import (
    PORTAL_BACKEND_ENV,
    PORTAL_DATABASE_URL_ENV,
)
from travel_plan_permission.planner_auth import PlannerAuthContext, PlannerAuthMode
from travel_plan_permission.security import EXCEPTION_TIER_ENTITLEMENT_ENV_VAR, Permission


def _draft_payload(answers: dict[str, object]) -> dict[str, object]:
    return {
        "answers": dict(answers),
        "updated_at": "2026-01-01T00:00:00+00:00",
        "cached_artifacts": {},
        "submission_response": None,
    }


class TestSQLitePortalStateStore:
    def test_save_and_load_round_trip(self, tmp_path: Path) -> None:
        store = SQLitePortalStateStore(tmp_path / "state.sqlite3")
        store.initialize()
        snapshot = {
            "portal_drafts_by_id": {
                "abc": _draft_payload({"traveler_name": "Sam"}),
                "def": _draft_payload({"traveler_name": "Riley"}),
            },
            "review_ids_by_draft_id": {"abc": "rev-1"},
        }
        store.save_snapshot(snapshot)

        reopened = SQLitePortalStateStore(tmp_path / "state.sqlite3")
        reopened.initialize()
        loaded = reopened.load_snapshot()
        assert loaded is not None
        assert loaded["portal_drafts_by_id"]["abc"]["answers"]["traveler_name"] == "Sam"
        assert loaded["portal_drafts_by_id"]["def"]["answers"]["traveler_name"] == "Riley"
        assert loaded["review_ids_by_draft_id"] == {"abc": "rev-1"}
        store.close()
        reopened.close()

    def test_wal_journal_mode_active(self, tmp_path: Path) -> None:
        store = SQLitePortalStateStore(tmp_path / "wal-check.sqlite3")
        store.initialize()
        try:
            assert store.journal_mode() == "wal"
        finally:
            store.close()

    def test_load_returns_none_when_empty(self, tmp_path: Path) -> None:
        store = SQLitePortalStateStore(tmp_path / "empty.sqlite3")
        store.initialize()
        try:
            assert store.load_snapshot() is None
        finally:
            store.close()

    def test_replace_snapshot_reconciles_absent_records(self, tmp_path: Path) -> None:
        path = tmp_path / "concurrent.sqlite3"
        store_a = SQLitePortalStateStore(path)
        store_a.initialize()
        store_a.save_snapshot({"portal_drafts_by_id": {"alpha": _draft_payload({"who": "a"})}})

        store_b = SQLitePortalStateStore(path)
        store_b.initialize()
        store_b.save_snapshot(
            {"portal_drafts_by_id": {"beta": _draft_payload({"who": "b"})}}, replace=True
        )

        loaded = SQLitePortalStateStore(path)
        loaded.initialize()
        snapshot = loaded.load_snapshot()
        assert snapshot is not None
        assert set(snapshot["portal_drafts_by_id"].keys()) == {"beta"}
        store_a.close()
        store_b.close()
        loaded.close()

    def test_trip_state_records_round_trip_by_execution_id(self, tmp_path: Path) -> None:
        path = tmp_path / "trip-states.sqlite3"
        store = SQLitePortalStateStore(path)
        store.initialize()
        trip_state = {
            "plan_json": {
                "trip_id": "trip-001",
                "traveler_name": "Sam Parker",
                "destination": "Chicago, IL",
                "departure_date": "2026-03-10",
                "return_date": "2026-03-12",
                "purpose": "Client meeting",
                "estimated_cost": "840.00",
            },
            "planner_turn": {"source": "trip_planner", "execution_id": "exec-001"},
            "policy_result": {"policy_version": "test", "status": "fail", "issues": []},
            "checkpoint_metadata": {
                "state_model": "TripState",
                "trip_id": "trip-001",
                "policy_status": "fail",
            },
            "follow_up_action": {
                "source": "policy_check",
                "execution_id": "exec-001",
                "trip_id": "trip-001",
                "policy_status": "fail",
            },
        }
        store.save_snapshot({"trip_states_by_execution_id": {"exec-001": trip_state}})

        reopened = SQLitePortalStateStore(path)
        reopened.initialize()
        loaded = reopened.load_snapshot()
        assert loaded is not None
        assert loaded["trip_states_by_execution_id"]["exec-001"] == trip_state
        store.close()
        reopened.close()

    def test_trip_state_namespace_reconciles_absent_records(self, tmp_path: Path) -> None:
        path = tmp_path / "trip-state-reconcile.sqlite3"
        store_a = SQLitePortalStateStore(path)
        store_a.initialize()
        store_a.save_snapshot(
            {
                "trip_states_by_execution_id": {
                    "exec-a": {
                        "plan_json": {"trip_id": "trip-a"},
                        "planner_turn": {"source": "trip_planner"},
                    }
                }
            }
        )

        store_b = SQLitePortalStateStore(path)
        store_b.initialize()
        store_b.save_snapshot({"trip_states_by_execution_id": {}}, replace=True)

        loaded = SQLitePortalStateStore(path)
        loaded.initialize()
        snapshot = loaded.load_snapshot()
        assert snapshot is None or snapshot["trip_states_by_execution_id"] == {}
        store_a.close()
        store_b.close()
        loaded.close()

    def test_empty_record_namespace_removes_all_records(self, tmp_path: Path) -> None:
        path = tmp_path / "expense-concurrent.sqlite3"
        store_a = SQLitePortalStateStore(path)
        store_a.initialize()
        store_a.save_snapshot({"expense_drafts_by_id": {"exp-a": _draft_payload({"who": "a"})}})

        store_b = SQLitePortalStateStore(path)
        store_b.initialize()
        store_b.save_snapshot({"expense_drafts_by_id": {}}, replace=True)

        loaded = SQLitePortalStateStore(path)
        loaded.initialize()
        snapshot = loaded.load_snapshot()
        assert snapshot is None or snapshot["expense_drafts_by_id"] == {}
        store_a.close()
        store_b.close()
        loaded.close()

    def test_shared_singleton_store_survives_concurrent_writes(self, tmp_path: Path) -> None:
        path = tmp_path / "threads.sqlite3"
        bootstrap = SQLitePortalStateStore(path)
        bootstrap.initialize()
        store = bootstrap

        errors: list[BaseException] = []

        def worker(draft_id: str) -> None:
            try:
                store.save_snapshot(
                    {"portal_drafts_by_id": {draft_id: _draft_payload({"id": draft_id})}}
                )
            except BaseException as exc:  # pragma: no cover — surfaced via assertion
                errors.append(exc)

        ids = [f"t-{i:03d}" for i in range(12)]
        threads = [threading.Thread(target=worker, args=(draft_id,)) for draft_id in ids]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert not errors

        snapshot = store.load_snapshot()
        store.close()
        assert snapshot is not None
        assert set(snapshot["portal_drafts_by_id"]) == set(ids)

    def test_concurrent_writers_do_not_lose_each_others_records(self, tmp_path: Path) -> None:
        path = tmp_path / "concurrent-merge.sqlite3"
        store = SQLitePortalStateStore(path)
        store.initialize()
        barrier = threading.Barrier(2)
        errors: list[BaseException] = []

        def worker(draft_id: str) -> None:
            try:
                barrier.wait()
                store.save_snapshot(
                    {"portal_drafts_by_id": {draft_id: _draft_payload({"id": draft_id})}}
                )
            except BaseException as exc:  # pragma: no cover — surfaced via assertion
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(draft_id,)) for draft_id in ("A", "B")]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        assert not errors
        snapshot = store.load_snapshot()
        store.close()
        assert snapshot is not None
        assert set(snapshot["portal_drafts_by_id"]) == {"A", "B"}

    def test_lru_evicted_portal_drafts_stay_evicted_after_restart(self, tmp_path: Path) -> None:
        state_path = tmp_path / "portal-runtime-state.sqlite3"
        first_store = PlannerProposalStore(state_path=state_path)

        for index in range(_PORTAL_MAX_DRAFTS + 1):
            first_store.save_portal_draft({"traveler_name": f"Traveler {index}"})

        expected_keys = set(first_store.portal_drafts_by_id)

        reopened = PlannerProposalStore(state_path=state_path)
        assert set(reopened.portal_drafts_by_id) == expected_keys
        assert len(reopened.portal_drafts_by_id) == _PORTAL_MAX_DRAFTS


class TestJsonPortalStateStore:
    def test_round_trip(self, tmp_path: Path) -> None:
        store = JsonPortalStateStore(tmp_path / "legacy.json", warn_on_use=False)
        store.initialize()
        store.save_snapshot({"portal_drafts_by_id": {"x": _draft_payload({"k": 1})}})
        loaded = store.load_snapshot()
        assert loaded is not None
        assert loaded["portal_drafts_by_id"]["x"]["answers"] == {"k": 1}

    def test_initialize_warns_by_default(self, tmp_path: Path) -> None:
        store = JsonPortalStateStore(tmp_path / "warn.json")
        with pytest.warns(DeprecationWarning):
            store.initialize()


class TestImporter:
    def test_imports_legacy_json_into_sqlite(self, tmp_path: Path) -> None:
        legacy = tmp_path / "portal-runtime-state.json"
        legacy.write_text(
            json.dumps(
                {
                    "portal_drafts_by_id": {"legacy": _draft_payload({"who": "history"})},
                    "review_ids_by_draft_id": {"legacy": "rev-legacy"},
                }
            ),
            encoding="utf-8",
        )

        sqlite_path = tmp_path / "portal-runtime-state.sqlite3"
        store = SQLitePortalStateStore(sqlite_path)
        store.initialize()
        assert maybe_import_legacy_state(store, legacy) is True

        snapshot = store.load_snapshot()
        store.close()
        assert snapshot is not None
        assert snapshot["portal_drafts_by_id"]["legacy"]["answers"]["who"] == "history"
        assert snapshot["review_ids_by_draft_id"] == {"legacy": "rev-legacy"}

    def test_no_op_when_sqlite_already_has_state(self, tmp_path: Path) -> None:
        legacy = tmp_path / "legacy.json"
        legacy.write_text(json.dumps({"portal_drafts_by_id": {"legacy": _draft_payload({})}}))
        sqlite_path = tmp_path / "state.sqlite3"
        store = SQLitePortalStateStore(sqlite_path)
        store.initialize()
        store.save_snapshot({"portal_drafts_by_id": {"present": _draft_payload({})}})

        assert maybe_import_legacy_state(store, legacy) is False
        snapshot = store.load_snapshot()
        store.close()
        assert snapshot is not None
        assert "legacy" not in snapshot["portal_drafts_by_id"]
        assert "present" in snapshot["portal_drafts_by_id"]

    def test_no_op_when_legacy_file_missing(self, tmp_path: Path) -> None:
        store = SQLitePortalStateStore(tmp_path / "fresh.sqlite3")
        store.initialize()
        assert maybe_import_legacy_state(store, tmp_path / "absent.json") is False
        store.close()


class TestResolver:
    def test_default_path_picks_sqlite(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv(PORTAL_DATABASE_URL_ENV, raising=False)
        monkeypatch.delenv(PORTAL_BACKEND_ENV, raising=False)
        store = resolve_portal_state_store(tmp_path / "fresh.sqlite3")
        assert isinstance(store, SQLitePortalStateStore)
        store.close()

    def test_json_suffix_uses_json_backend(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv(PORTAL_DATABASE_URL_ENV, raising=False)
        monkeypatch.delenv(PORTAL_BACKEND_ENV, raising=False)
        with pytest.warns(DeprecationWarning, match="TPP_PORTAL_STATE_PATH"):
            store = resolve_portal_state_store(tmp_path / "legacy.json")
        assert isinstance(store, JsonPortalStateStore)

    def test_json_suffix_deprecation_hints_sqlite_path(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv(PORTAL_DATABASE_URL_ENV, raising=False)
        monkeypatch.delenv(PORTAL_BACKEND_ENV, raising=False)
        with pytest.warns(DeprecationWarning, match=r"\.sqlite3"):
            resolve_portal_state_store(tmp_path / "portal-runtime-state.json")

    def test_backend_env_json_emits_deprecation_warning(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv(PORTAL_DATABASE_URL_ENV, raising=False)
        monkeypatch.setenv(PORTAL_BACKEND_ENV, "json")
        with pytest.warns(DeprecationWarning, match="TPP_PORTAL_STATE_PATH"):
            store = resolve_portal_state_store(tmp_path / "explicit.json")
        assert isinstance(store, JsonPortalStateStore)

    def test_state_path_none_returns_none(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv(PORTAL_DATABASE_URL_ENV, raising=False)
        assert resolve_portal_state_store(None) is None

    def test_legacy_json_imported_on_first_sqlite_open(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv(PORTAL_DATABASE_URL_ENV, raising=False)
        monkeypatch.delenv(PORTAL_BACKEND_ENV, raising=False)
        legacy = tmp_path / "portal-runtime-state.json"
        legacy.write_text(
            json.dumps({"portal_drafts_by_id": {"old": _draft_payload({"k": "v"})}}),
            encoding="utf-8",
        )
        store = resolve_portal_state_store(tmp_path / "portal-runtime-state.sqlite3")
        assert isinstance(store, SQLitePortalStateStore)
        snapshot = store.load_snapshot()
        store.close()
        assert snapshot is not None
        assert "old" in snapshot["portal_drafts_by_id"]


class TestPlannerProposalStoreOnSqlite:
    def test_drafts_round_trip_through_sqlite_default(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv(PORTAL_DATABASE_URL_ENV, raising=False)
        monkeypatch.delenv(PORTAL_BACKEND_ENV, raising=False)
        path = tmp_path / "portal-runtime-state.sqlite3"

        first = PlannerProposalStore(state_path=path)
        draft = first.save_portal_draft({"traveler_name": "Riley"})

        second = PlannerProposalStore(state_path=path)
        restored = second.lookup_portal_draft(draft.draft_id)
        assert restored is not None
        assert restored.answers == {"traveler_name": "Riley"}

    def test_submission_response_survives_restart(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Acceptance criterion: restart preserves draft and submission response (review URL)."""
        from travel_plan_permission.policy_api import (
            PlannerCorrelationId,
            PlannerProposalOperationResponse,
        )

        monkeypatch.delenv(PORTAL_DATABASE_URL_ENV, raising=False)
        monkeypatch.delenv(PORTAL_BACKEND_ENV, raising=False)
        path = tmp_path / "portal-runtime-state.sqlite3"
        review_url = "http://localhost/portal/review/test-draft"

        first = PlannerProposalStore(state_path=path)
        draft = first.save_portal_draft({"traveler_name": "Jordan"})
        from datetime import datetime

        response = PlannerProposalOperationResponse(
            operation="submit_proposal",
            submission_status="pending",
            request_id="req-restart-test",
            correlation_id=PlannerCorrelationId(value="corr-1"),
            transport_pattern="async",
            result_payload={"review_url": review_url},
            received_at=datetime(2026, 1, 1, tzinfo=UTC),
        )
        updated = first.record_portal_submission(draft.draft_id, response)
        assert updated is not None
        assert updated.submission_response is not None

        second = PlannerProposalStore(state_path=path)
        restored = second.lookup_portal_draft(draft.draft_id)
        assert restored is not None
        assert restored.answers == {"traveler_name": "Jordan"}
        assert restored.submission_response is not None
        assert restored.submission_response.result_payload["review_url"] == review_url

    def test_legacy_json_imported_through_planner_store(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Acceptance criterion: legacy JSON is imported into SQL store on first start."""
        monkeypatch.delenv(PORTAL_DATABASE_URL_ENV, raising=False)
        monkeypatch.delenv(PORTAL_BACKEND_ENV, raising=False)
        legacy = tmp_path / "portal-runtime-state.json"
        legacy.write_text(
            json.dumps(
                {
                    "portal_drafts_by_id": {
                        "legacy-draft": _draft_payload({"traveler_name": "Legacy User"}),
                    }
                }
            ),
            encoding="utf-8",
        )

        store = PlannerProposalStore(state_path=tmp_path / "portal-runtime-state.sqlite3")
        draft = store.lookup_portal_draft("legacy-draft")
        assert draft is not None
        assert draft.answers["traveler_name"] == "Legacy User"

        second = PlannerProposalStore(state_path=tmp_path / "portal-runtime-state.sqlite3")
        draft_again = second.lookup_portal_draft("legacy-draft")
        assert draft_again is not None, "Legacy data survives on second open (not re-imported)"


class TestSQLitePortalStateStoreExtras:
    def test_path_property(self, tmp_path: Path) -> None:
        path = tmp_path / "check.sqlite3"
        store = SQLitePortalStateStore(path)
        assert store.path == path
        store.close()

    def test_close_when_never_connected(self, tmp_path: Path) -> None:
        store = SQLitePortalStateStore(tmp_path / "unused.sqlite3")
        store.close()  # must not raise

    def test_transaction_rollback_on_exception(self) -> None:
        import sqlite3

        from travel_plan_permission.persistence.sqlite_store import _transaction

        conn = sqlite3.connect(":memory:", isolation_level=None)
        conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, val TEXT NOT NULL)")
        conn.execute("PRAGMA journal_mode=WAL")
        with pytest.raises(ValueError), _transaction(conn):
            conn.execute("INSERT INTO t VALUES (1, 'a')")
            raise ValueError("force rollback")
        row = conn.execute("SELECT * FROM t").fetchone()
        assert row is None
        conn.close()


class TestJsonPortalStateStoreExtras:
    def test_path_property(self, tmp_path: Path) -> None:
        path = tmp_path / "test.json"
        store = JsonPortalStateStore(path, warn_on_use=False)
        assert store.path == path

    def test_load_when_file_missing(self, tmp_path: Path) -> None:
        store = JsonPortalStateStore(tmp_path / "absent.json", warn_on_use=False)
        assert store.load_snapshot() is None

    def test_close_is_noop(self, tmp_path: Path) -> None:
        store = JsonPortalStateStore(tmp_path / "x.json", warn_on_use=False)
        store.close()  # must not raise


class TestImporterEdgeCases:
    def test_no_op_on_oserror(self, tmp_path: Path) -> None:
        legacy = tmp_path / "unreadable.json"
        legacy.write_text("{}")
        legacy.chmod(0o000)
        store = SQLitePortalStateStore(tmp_path / "state.sqlite3")
        store.initialize()
        try:
            result = maybe_import_legacy_state(store, legacy)
        finally:
            legacy.chmod(0o644)
        assert result is False
        store.close()

    def test_no_op_on_invalid_json(self, tmp_path: Path) -> None:
        legacy = tmp_path / "bad.json"
        legacy.write_text("not json", encoding="utf-8")
        store = SQLitePortalStateStore(tmp_path / "state.sqlite3")
        store.initialize()
        assert maybe_import_legacy_state(store, legacy) is False
        store.close()

    def test_no_op_on_empty_dict(self, tmp_path: Path) -> None:
        legacy = tmp_path / "empty.json"
        legacy.write_text("{}", encoding="utf-8")
        store = SQLitePortalStateStore(tmp_path / "state.sqlite3")
        store.initialize()
        assert maybe_import_legacy_state(store, legacy) is False
        store.close()

    def test_no_op_on_non_dict_payload(self, tmp_path: Path) -> None:
        legacy = tmp_path / "list.json"
        legacy.write_text("[]", encoding="utf-8")
        store = SQLitePortalStateStore(tmp_path / "state.sqlite3")
        store.initialize()
        assert maybe_import_legacy_state(store, legacy) is False
        store.close()


class TestResolverExtras:
    def test_coerce_sqlite_path_with_no_suffix(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv(PORTAL_DATABASE_URL_ENV, raising=False)
        monkeypatch.delenv(PORTAL_BACKEND_ENV, raising=False)
        path = tmp_path / "mystate"
        store = resolve_portal_state_store(path)
        assert isinstance(store, SQLitePortalStateStore)
        assert store.path.suffix == ".sqlite3"
        store.close()

    def test_coerce_sqlite_path_with_other_suffix(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv(PORTAL_DATABASE_URL_ENV, raising=False)
        monkeypatch.delenv(PORTAL_BACKEND_ENV, raising=False)
        path = tmp_path / "mystate.db"
        store = resolve_portal_state_store(path)
        assert isinstance(store, SQLitePortalStateStore)
        assert store.path.suffix == ".sqlite3"
        store.close()


class TestPostgresPortalStateStore:
    """Tests for PostgresPortalStateStore — psycopg mocked via sys.modules."""

    @staticmethod
    def _make_mock_psycopg() -> tuple[MagicMock, MagicMock, MagicMock]:
        mock_cur = MagicMock()
        mock_cur.fetchone.return_value = None
        mock_cur.__enter__ = lambda s: s
        mock_cur.__exit__ = MagicMock(return_value=False)
        mock_cur.fetchall.return_value = []

        mock_tx = MagicMock()
        mock_tx.__enter__ = lambda _: None
        mock_tx.__exit__ = MagicMock(return_value=False)

        mock_conn = MagicMock()
        mock_conn.cursor.return_value = mock_cur
        mock_conn.transaction.return_value = mock_tx

        mock_pg = MagicMock()
        mock_pg.connect.return_value = mock_conn
        return mock_pg, mock_conn, mock_cur

    def test_missing_psycopg_raises_runtime_error(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setitem(sys.modules, "psycopg", None)

        from travel_plan_permission.persistence.postgres_store import PostgresPortalStateStore

        store = PostgresPortalStateStore("postgresql://test/db")
        with pytest.raises(RuntimeError, match="psycopg.*not installed"):
            store._connection()

    def test_initialize_creates_schema(self, monkeypatch: pytest.MonkeyPatch) -> None:
        mock_pg, mock_conn, mock_cur = self._make_mock_psycopg()
        monkeypatch.setitem(sys.modules, "psycopg", mock_pg)

        from travel_plan_permission.persistence.postgres_store import PostgresPortalStateStore

        store = PostgresPortalStateStore("postgresql://test/db")
        store.initialize()
        mock_pg.connect.assert_called_once_with("postgresql://test/db", autocommit=False)
        assert mock_cur.execute.call_count >= 5
        store.close()
        assert mock_conn.close.called

    def test_load_snapshot_returns_none_when_empty(self, monkeypatch: pytest.MonkeyPatch) -> None:
        mock_pg, mock_conn, mock_cur = self._make_mock_psycopg()
        mock_cur.fetchall.return_value = []
        monkeypatch.setitem(sys.modules, "psycopg", mock_pg)

        from travel_plan_permission.persistence.postgres_store import PostgresPortalStateStore

        store = PostgresPortalStateStore("postgresql://test/db")
        assert store.load_snapshot() is None
        store.close()

    def test_load_snapshot_returns_records(self, monkeypatch: pytest.MonkeyPatch) -> None:
        mock_pg, mock_conn, mock_cur = self._make_mock_psycopg()
        mock_cur.fetchall.side_effect = [
            [("portal_drafts_by_id", "abc", {"answers": {"name": "Sam"}})],
            [("review_ids_by_draft_id", '{"abc": "rev-1"}')],
        ]
        monkeypatch.setitem(sys.modules, "psycopg", mock_pg)

        from travel_plan_permission.persistence.postgres_store import PostgresPortalStateStore

        store = PostgresPortalStateStore("postgresql://test/db")
        snapshot = store.load_snapshot()
        assert snapshot is not None
        assert snapshot["portal_drafts_by_id"]["abc"]["answers"]["name"] == "Sam"
        store.close()

    def test_save_snapshot_upserts_records(self, monkeypatch: pytest.MonkeyPatch) -> None:
        mock_pg, mock_conn, mock_cur = self._make_mock_psycopg()
        monkeypatch.setitem(sys.modules, "psycopg", mock_pg)

        from travel_plan_permission.persistence.postgres_store import PostgresPortalStateStore

        store = PostgresPortalStateStore("postgresql://test/db")
        store.save_snapshot(
            {
                "portal_drafts_by_id": {"d1": {"answers": {}}},
                "review_ids_by_draft_id": {"d1": "r1"},
            }
        )
        assert mock_cur.execute.call_count >= 2
        store.close()

    def test_save_snapshot_deletes_stale_postgres_records(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        mock_pg, mock_conn, mock_cur = self._make_mock_psycopg()
        monkeypatch.setitem(sys.modules, "psycopg", mock_pg)

        from travel_plan_permission.persistence.postgres_store import PostgresPortalStateStore

        store = PostgresPortalStateStore("postgresql://test/db")
        store.save_snapshot(
            {
                "portal_drafts_by_id": {
                    "d1": {"answers": {}},
                    "d2": {"answers": {}},
                },
                "exception_requests_by_draft_id": {},
            },
            replace=True,
        )

        delete_calls = [
            call
            for call in mock_cur.execute.call_args_list
            if call.args and str(call.args[0]).startswith("DELETE FROM tpp.portal_records")
        ]
        assert len(delete_calls) == 2
        assert delete_calls[0].args[1] == ("portal_drafts_by_id", ["d1", "d2"])
        assert delete_calls[1].args[1] == ("exception_requests_by_draft_id",)
        store.close()

    def test_close_when_never_connected(self) -> None:
        from travel_plan_permission.persistence.postgres_store import PostgresPortalStateStore

        store = PostgresPortalStateStore("postgresql://test/db")
        store.close()  # must not raise

    def test_resolver_uses_postgres_when_url_set(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        mock_pg, mock_conn, mock_cur = self._make_mock_psycopg()
        monkeypatch.setitem(sys.modules, "psycopg", mock_pg)
        monkeypatch.setenv(PORTAL_DATABASE_URL_ENV, "postgresql://test/db")

        from travel_plan_permission.persistence.postgres_store import PostgresPortalStateStore

        store = resolve_portal_state_store(tmp_path / "ignored.sqlite3")
        assert isinstance(store, PostgresPortalStateStore)
        store.close()

    def test_database_url_property(self, monkeypatch: pytest.MonkeyPatch) -> None:
        mock_pg, _, _ = self._make_mock_psycopg()
        monkeypatch.setitem(sys.modules, "psycopg", mock_pg)

        from travel_plan_permission.persistence.postgres_store import PostgresPortalStateStore

        store = PostgresPortalStateStore("postgresql://user:pass@host/mydb")
        assert store.database_url == "postgresql://user:pass@host/mydb"

    def test_cached_connection_reused(self, monkeypatch: pytest.MonkeyPatch) -> None:
        mock_pg, mock_conn, mock_cur = self._make_mock_psycopg()
        mock_cur.fetchall.return_value = []
        monkeypatch.setitem(sys.modules, "psycopg", mock_pg)

        from travel_plan_permission.persistence.postgres_store import PostgresPortalStateStore

        store = PostgresPortalStateStore("postgresql://test/db")
        store.initialize()
        store.load_snapshot()
        assert mock_pg.connect.call_count == 1
        store.close()

    def test_coerce_jsonb_fallthrough(self) -> None:
        from travel_plan_permission.persistence.postgres_store import _coerce_jsonb

        assert _coerce_jsonb(42) == 42
        assert _coerce_jsonb(None) is None
        assert _coerce_jsonb("cf0febfd1933") == "cf0febfd1933"
        # Numeric-looking hex review IDs must stay strings.
        assert _coerce_jsonb("483920571634") == "483920571634"
        assert _coerce_jsonb("12345e678901") == "12345e678901"
        assert _coerce_jsonb(b'{"draft": "ok"}') == {"draft": "ok"}


def test_sqlite_replacement_works_with_small_variable_limit(tmp_path: Path) -> None:
    import sqlite3

    store = SQLitePortalStateStore(tmp_path / "bounded.sqlite3")
    store.initialize()
    store.save_snapshot({"portal_drafts_by_id": {"stale": {"name": "stale"}}})
    connection = store._connection()
    old_limit = connection.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 32)
    records = {str(index): {"name": str(index)} for index in range(80)}
    try:
        store.save_snapshot({"portal_drafts_by_id": records}, replace=True)
        snapshot = store.load_snapshot()
        assert snapshot is not None
        assert snapshot["portal_drafts_by_id"] == records
        store.save_snapshot({"portal_drafts_by_id": {}}, replace=True)
        snapshot = store.load_snapshot()
        assert snapshot is None or snapshot["portal_drafts_by_id"] == {}
    finally:
        connection.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, old_limit)
        store.close()


@pytest.mark.parametrize("backend", ["sqlite", "postgres"])
def test_snapshot_reads_wait_for_shared_connection_transaction(tmp_path, backend):
    """A read must not use or commit another thread's open write transaction."""
    from travel_plan_permission.persistence.postgres_store import PostgresPortalStateStore

    store = (
        SQLitePortalStateStore(tmp_path / "locked.sqlite3")
        if backend == "sqlite"
        else PostgresPortalStateStore("postgresql://unused")
    )
    if backend == "sqlite":
        store.initialize()
    else:
        store._conn = MagicMock()
        store._conn.cursor.return_value.__enter__.return_value.fetchall.return_value = []
    started = threading.Event()
    finished = threading.Event()
    errors = []

    def reader():
        started.set()
        try:
            store.load_snapshot()
        except BaseException as exc:
            errors.append(exc)
        finally:
            finished.set()

    with store._transaction():
        thread = threading.Thread(target=reader)
        thread.start()
        assert started.wait(2)
        blocked = not finished.wait(0.15)
    thread.join(2)
    store.close()
    assert blocked, "reader entered the shared connection during another thread's transaction"
    assert finished.is_set() and not errors


def test_distinct_review_index_records_survive_independent_writers(tmp_path):
    path = tmp_path / "review-index.sqlite3"
    first, second = SQLitePortalStateStore(path), SQLitePortalStateStore(path)
    first.initialize()
    second.initialize()
    first.save_snapshot({"review_ids_by_draft_id": {"draft-a": "review-a"}})
    second.save_snapshot({"review_ids_by_draft_id": {"draft-b": "review-b"}})
    try:
        assert first.load_snapshot()["review_ids_by_draft_id"] == {
            "draft-a": "review-a",
            "draft-b": "review-b",
        }
    finally:
        first.close()
        second.close()


def test_distinct_evicted_submission_records_survive_independent_writers(tmp_path):
    path = tmp_path / "evicted-index.sqlite3"
    first, second = SQLitePortalStateStore(path), SQLitePortalStateStore(path)
    first.initialize()
    second.initialize()
    first.save_snapshot({"evicted_submission_draft_ids_by_request_id": {"req-a": "draft-a"}})
    second.save_snapshot({"evicted_submission_draft_ids_by_request_id": {"req-b": "draft-b"}})
    try:
        assert first.load_snapshot()["evicted_submission_draft_ids_by_request_id"] == {
            "req-a": "draft-a",
            "req-b": "draft-b",
        }
    finally:
        first.close()
        second.close()


def test_app_lifespan_closes_portal_database(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from travel_plan_permission.http_service import create_app

    monkeypatch.delenv("TPP_DEMO_MODE", raising=False)
    backend = SQLitePortalStateStore(tmp_path / "lifecycle.sqlite3")
    backend.initialize()
    planner = PlannerProposalStore(store=backend)
    with TestClient(create_app(planner)):
        assert backend._conn is not None
    assert backend._conn is None


def test_legacy_review_index_is_migrated_without_resurrection(tmp_path):
    store = SQLitePortalStateStore(tmp_path / "legacy-index.sqlite3")
    store.initialize()
    conn = store._connection()
    conn.execute(
        "INSERT INTO portal_singletons VALUES (?, ?, ?)",
        ("review_ids_by_draft_id", json.dumps({"old": "review-old"}), "2026-01-01"),
    )
    store.initialize()
    assert store.load_snapshot()["review_ids_by_draft_id"] == {"old": "review-old"}
    store.save_snapshot({"review_ids_by_draft_id": {"new": "review-new"}}, replace=True)
    assert store.load_snapshot()["review_ids_by_draft_id"] == {"new": "review-new"}
    assert (
        conn.execute(
            "SELECT COUNT(*) FROM portal_singletons WHERE namespace = ?",
            ("review_ids_by_draft_id",),
        ).fetchone()[0]
        == 0
    )
    store.close()


def test_postgres_legacy_review_index_migration(monkeypatch):
    mock_pg, mock_conn, mock_cur = TestPostgresPortalStateStore()._make_mock_psycopg()
    mock_cur.fetchone.return_value = ({"draft-a": "review-a"},)
    monkeypatch.setitem(sys.modules, "psycopg", mock_pg)
    from travel_plan_permission.persistence.postgres_store import PostgresPortalStateStore

    store = PostgresPortalStateStore("postgresql://test/db")
    store.initialize()
    calls = [
        (call.args[0], call.args[1] if len(call.args) > 1 else None)
        for call in mock_cur.execute.call_args_list
    ]
    assert any(
        "INSERT INTO tpp.portal_records" in sql
        and params[:3] == ("review_ids_by_draft_id", "draft-a", '"review-a"')
        for sql, params in calls
    )
    assert any(
        "DELETE FROM tpp.portal_singletons" in sql and params == ("review_ids_by_draft_id",)
        for sql, params in calls
    )
    store.close()


def test_two_live_service_instances_refresh_and_preserve_drafts(tmp_path):
    path = tmp_path / "service-shared.sqlite3"
    first = PlannerProposalStore(state_path=path)
    second = PlannerProposalStore(state_path=path)
    draft_a = first.save_portal_draft({"traveler_name": "first"})
    observed = second.lookup_portal_draft(draft_a.draft_id)
    assert observed is not None and observed.answers["traveler_name"] == "first"
    draft_b = second.save_portal_draft({"traveler_name": "second"})
    observed = first.lookup_portal_draft(draft_b.draft_id)
    assert observed is not None and observed.answers["traveler_name"] == "second"
    reopened = PlannerProposalStore(state_path=path)
    assert set(reopened.portal_drafts_by_id) == {draft_a.draft_id, draft_b.draft_id}
    first.close()
    second.close()
    reopened.close()


def test_two_live_service_instances_resolve_evicted_submission_request_id(tmp_path):
    from travel_plan_permission.expense_linkage import resolve_expense_linkage
    from travel_plan_permission.models import TripPlan
    from travel_plan_permission.policy_api import (
        PlannerCorrelationId,
        PlannerProposalOperationResponse,
        check_trip_plan,
        get_policy_snapshot,
    )

    fixture_path = (
        Path(__file__).resolve().parents[1]
        / "fixtures"
        / "planner_integration"
        / "proposal_submission.json"
    )
    trip_plan = TripPlan.model_validate(json.loads(fixture_path.read_text(encoding="utf-8")))
    trip_plan = trip_plan.model_copy(
        update={"trip_id": "TRIP-LIVE-EVICT", "traveler_name": "Alex Rivera"}
    )
    timestamp = datetime.now(UTC)
    request_id = "req-live-evicted"

    path = tmp_path / "service-evicted-linkage.sqlite3"
    first = PlannerProposalStore(state_path=path)
    second = PlannerProposalStore(state_path=path)
    try:
        draft = first.save_portal_draft(
            {"traveler_name": "Alex Rivera", "trip_id": "TRIP-LIVE-EVICT"}
        )
        first.record_portal_submission(
            draft.draft_id,
            PlannerProposalOperationResponse(
                operation="submit_proposal",
                submission_status="pending",
                request_id=request_id,
                correlation_id=PlannerCorrelationId(value="corr-live-evicted"),
                transport_pattern="async",
                result_payload={"trip_id": "TRIP-LIVE-EVICT"},
                received_at=timestamp,
            ),
        )
        review = http_service.ReviewRequest(
            review_id="rev-live-evicted",
            draft_id=draft.draft_id,
            trip_plan=trip_plan,
            policy_snapshot=get_policy_snapshot(trip_plan),
            policy_result=check_trip_plan(trip_plan),
            status=http_service.ReviewStatus.APPROVED,
            submitted_at=timestamp,
            updated_at=timestamp,
            history=(),
        )
        first.manager_reviews.reviews_by_id[review.review_id] = review
        first.manager_reviews.review_ids_by_draft_id[draft.draft_id] = review.review_id
        first._persist_state()

        for index in range(_PORTAL_MAX_DRAFTS):
            first.save_portal_draft({"traveler_name": f"Newer Traveler {index}"})

        assert second.lookup_portal_draft(draft.draft_id) is None
        resolution = resolve_expense_linkage(second, request_id)
        assert resolution is not None
        assert resolution.kind == "manager_review"
        assert resolution.is_approved is True
        assert resolution.traveler_name == "Alex Rivera"
        assert resolution.trip_id == "TRIP-LIVE-EVICT"
    finally:
        first.close()
        second.close()


def test_shared_service_operation_preserves_concurrent_writers(tmp_path):
    path = tmp_path / "concurrent-service.sqlite3"
    first = PlannerProposalStore(state_path=path)
    second = PlannerProposalStore(state_path=path)
    barrier = threading.Barrier(2)
    errors = []
    ids = []

    def writer(store, name):
        try:
            barrier.wait()
            for index in range(5):
                draft = store.save_portal_draft({"traveler_name": f"{name}-{index}"})
                ids.append(draft.draft_id)
        except BaseException as exc:
            errors.append(exc)

    threads = [
        threading.Thread(target=writer, args=(first, "a")),
        threading.Thread(target=writer, args=(second, "b")),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(5)
    assert not errors and all(not thread.is_alive() for thread in threads)
    reopened = PlannerProposalStore(state_path=path)
    assert len(ids) == 10 and set(reopened.portal_drafts_by_id) == set(ids)
    first.close()
    second.close()
    reopened.close()


@pytest.mark.parametrize("approved", [False, True], ids=["reject", "approve"])
@pytest.mark.parametrize("peer_action", ["escalate", "decide"])
def test_exception_decision_serializes_two_sqlite_stores(
    tmp_path, monkeypatch, approved, peer_action
):
    """A peer must refresh routing and finality after the first decision commits."""
    path = tmp_path / "serialized-exceptions.sqlite3"
    first = PlannerProposalStore(state_path=path)
    second = PlannerProposalStore(state_path=path)
    first.exception_requests_by_draft_id["draft"] = [
        ExceptionRequest(
            type=ExceptionType.ADVANCE_BOOKING,
            justification="Documented business need requires this travel exception. " * 2,
            requestor="traveler",
            amount="250",
            requested_at=datetime.now(UTC) - timedelta(hours=49),
        )
    ]
    first._persist_state()
    assert second.lookup_exception_request("draft", exception_index=0).status is (
        ExceptionStatus.PENDING
    )
    monkeypatch.setenv(EXCEPTION_TIER_ENTITLEMENT_ENV_VAR, '{"director": "director"}')
    auth = PlannerAuthContext(
        subject="director",
        permissions=(Permission.APPROVE,),
        provider="google",
        expires_at=None,
        auth_mode=PlannerAuthMode.BOOTSTRAP_TOKEN,
    )
    authorized, resume_decision, resume_peer = (threading.Event() for _ in range(3))
    observed = queue.Queue()
    errors, decisions = [], []
    authorize = http_service.authorize_exception_tier
    connect = sqlite3.connect
    load_peer = second._load_state
    save = MagicMock(wraps=first.store.save_snapshot)
    peer_save = MagicMock(wraps=second.store.save_snapshot)
    monkeypatch.setattr(first.store, "save_snapshot", save)
    monkeypatch.setattr(second.store, "save_snapshot", peer_save)

    def pause_after_authorization(*args, **kwargs):
        level = authorize(*args, **kwargs)
        assert level is ExceptionApprovalLevel.DIRECTOR
        authorized.set()
        assert resume_decision.wait(5), "decision was not released"
        return level

    class ObservedLock:
        def __init__(self, handle):
            self.handle = handle

        def execute(self, statement):
            if statement == "BEGIN IMMEDIATE":
                self.handle.execute("PRAGMA busy_timeout=0")
                try:
                    return self.handle.execute(statement)
                except sqlite3.OperationalError as exc:
                    if exc.sqlite_errorcode != sqlite3.SQLITE_BUSY:
                        raise
                    observed.put("contended")
                    if not resume_peer.wait(5):
                        raise RuntimeError("decision did not release service ownership") from exc
                    self.handle.execute("PRAGMA busy_timeout=30000")
            return self.handle.execute(statement)

        def close(self):
            self.handle.close()

    def observe_connect(database, *args, **kwargs):
        handle = connect(database, *args, **kwargs)
        if threading.current_thread() is peer and str(database).endswith(".service-lock.sqlite3"):
            return ObservedLock(handle)
        return handle

    def observe_peer_load():
        observed.put("loaded")
        load_peer()

    def decide():
        try:
            decisions.append(
                first.decide_exception_request(
                    "draft",
                    exception_index=0,
                    auth_context=auth,
                    approved=approved,
                    notes="Reviewed",
                )
            )
        except Exception as exc:
            errors.append(exc)

    def peer_operation():
        try:
            if peer_action == "escalate":
                second.escalate_exception_requests("draft")
            else:
                # Both stores cached a pending request. The losing decision
                # must observe finality under the lock and preserve the winner.
                with pytest.raises(InvalidExceptionTransition, match="already"):
                    second.decide_exception_request(
                        "draft",
                        exception_index=0,
                        auth_context=auth,
                        approved=not approved,
                        notes="Competing decision",
                    )
        except Exception as exc:
            errors.append(exc)

    monkeypatch.setattr(http_service, "authorize_exception_tier", pause_after_authorization)
    monkeypatch.setattr(sqlite3, "connect", observe_connect)
    monkeypatch.setattr(second, "_load_state", observe_peer_load)
    decision, peer = threading.Thread(target=decide), threading.Thread(target=peer_operation)
    try:
        decision.start()
        assert authorized.wait(5), "decision did not authorize the live tier"
        assert save.call_count == 0, "escalation was persisted separately from the decision"
        peer.start()
        assert observed.get(timeout=5) == "contended", "peer refreshed inside the decision"
        resume_decision.set()
        decision.join(5)
        assert not decision.is_alive() and not errors
        assert save.call_count == 1
        resume_peer.set()
        peer.join(5)
        assert not peer.is_alive() and not errors
        assert observed.get(timeout=5) == "loaded"
        peer_save.assert_not_called()
        saved = second.exception_requests_by_draft_id["draft"][0]
        assert saved == decisions[0]
        assert saved.approval_level is ExceptionApprovalLevel.DIRECTOR
        assert saved.status is (ExceptionStatus.APPROVED if approved else ExceptionStatus.REJECTED)
        if approved:
            assert saved.approval.approver_id == "director"
            assert saved.approval.level is ExceptionApprovalLevel.DIRECTOR
        assert [event.outcome for event in second.security.audit_log.events] == [
            "escalated",
            "approved" if approved else "rejected",
        ]
    finally:
        resume_decision.set()
        resume_peer.set()
        for thread in (decision, peer):
            if thread.ident is not None:
                thread.join(5)
        first.close()
        second.close()


@pytest.mark.parametrize("approved", [False, True], ids=["reject", "approve"])
@pytest.mark.parametrize("mismatch", [None, "owner_mode", "owner_provider", "owner_namespace"])
def test_exception_decision_checks_live_namespace(tmp_path, monkeypatch, approved, mismatch):
    """The store enforces namespace isolation even when called without the HTTP boundary."""
    store = PlannerProposalStore(state_path=tmp_path / "decision-namespace.sqlite3")
    binding = PortalReceiptBinding(
        owner_mode=PlannerAuthMode.BOOTSTRAP_TOKEN.value,
        owner_provider="google",
        owner_namespace="google",
        owner_subject="traveler",
        handoff_id="handoff",
        snapshot_version="v1",
        snapshot_sha256="snapshot",
        prepared_at=datetime.now(UTC),
    )
    draft = store.save_portal_draft({}, receipt_binding=binding)
    # Keep this store's cached binding stale while a peer updates persisted state.
    peer = PlannerProposalStore(state_path=store.state_path)
    try:
        request = ExceptionRequest(
            type=ExceptionType.ADVANCE_BOOKING,
            justification="Documented business need requires this travel exception. " * 2,
            requestor="traveler",
            amount="250",
            requested_at=datetime.now(UTC) - timedelta(hours=49),
        )
        peer.exception_requests_by_draft_id[draft.draft_id] = [request]
        if mismatch is not None:
            foreign_values = {
                "owner_mode": PlannerAuthMode.OIDC.value,
                "owner_provider": "microsoft",
                "owner_namespace": "foreign-namespace",
            }
            live_binding = binding.model_copy(update={mismatch: foreign_values[mismatch]})
            peer.portal_drafts_by_id[draft.draft_id] = replace(draft, receipt_binding=live_binding)
        peer._persist_state()
        before = peer._serialize_state()
        persisted_before = peer.store.load_snapshot()
        save = MagicMock(wraps=store.store.save_snapshot)
        monkeypatch.setattr(store.store, "save_snapshot", save)
        monkeypatch.setenv(EXCEPTION_TIER_ENTITLEMENT_ENV_VAR, '{"director": "director"}')
        auth = PlannerAuthContext(
            subject="director",
            permissions=(Permission.APPROVE,),
            provider="google",
            expires_at=None,
            auth_mode=PlannerAuthMode.BOOTSTRAP_TOKEN,
        )
        if mismatch is not None:
            with pytest.raises(HTTPException) as caught:
                store.decide_exception_request(
                    draft.draft_id, exception_index=0, auth_context=auth, approved=approved
                )
            assert caught.value.status_code == 404
            assert caught.value.detail == "Exception request not found."
            save.assert_not_called()
            assert store._serialize_state() == before
            assert peer.store.load_snapshot() == persisted_before
        else:
            # Approvers need the namespace and tier; the traveler's subject may differ.
            result = store.decide_exception_request(
                draft.draft_id, exception_index=0, auth_context=auth, approved=approved
            )
            assert result.status is (
                ExceptionStatus.APPROVED if approved else ExceptionStatus.REJECTED
            )
            assert result.approval_level is ExceptionApprovalLevel.DIRECTOR
            assert save.call_count == 1
            assert peer.lookup_exception_request(draft.draft_id, exception_index=0) == result
    finally:
        store.close()
        peer.close()


@pytest.mark.parametrize("outcome", ["approve", "reject", "deny"])
def test_exception_decision_persistence_failure_rolls_back_draft(tmp_path, monkeypatch, outcome):
    """A failed transaction restores every escalation, decision, and audit event."""
    path = tmp_path / "exception-rollback.sqlite3"
    store = PlannerProposalStore(state_path=path)
    request = ExceptionRequest(
        type=ExceptionType.ADVANCE_BOOKING,
        justification="Documented business need requires this travel exception. " * 2,
        requestor="traveler",
        amount="250",
        requested_at=datetime.now(UTC) - timedelta(hours=49),
    )
    requests = [request, request.model_copy(deep=True)]
    store.exception_requests_by_draft_id["draft"] = requests
    store._persist_state()
    before = store._serialize_state()
    persisted_before = store.store.load_snapshot()
    monkeypatch.setenv(EXCEPTION_TIER_ENTITLEMENT_ENV_VAR, '{"director": "director"}')
    auth = PlannerAuthContext(
        subject="manager" if outcome == "deny" else "director",
        permissions=(Permission.APPROVE,),
        provider="google",
        expires_at=None,
        auth_mode=PlannerAuthMode.BOOTSTRAP_TOKEN,
    )

    def fail_audit_write(*_args, **_kwargs):
        # Fail after the request records have been written, inside the SQL transaction.
        raise OSError("audit persistence unavailable")

    try:
        with monkeypatch.context() as failure:
            failure.setattr(store.store, "_upsert_singleton", fail_audit_write)
            with pytest.raises(OSError, match="audit persistence unavailable"):
                store.decide_exception_request(
                    "draft", exception_index=0, auth_context=auth, approved=outcome != "reject"
                )
        assert store.exception_requests_by_draft_id["draft"] is requests
        assert store._serialize_state() == before
        assert store.store.load_snapshot() == persisted_before

        # A retry must acquire the released lock and commit exactly one set of
        # escalation/decision audits, including when the decision is denied.
        if outcome == "deny":
            with pytest.raises(HTTPException) as caught:
                store.decide_exception_request(
                    "draft", exception_index=0, auth_context=auth, approved=True
                )
            assert caught.value.status_code == 403
        else:
            result = store.decide_exception_request(
                "draft", exception_index=0, auth_context=auth, approved=outcome == "approve"
            )
            assert result.status is (
                ExceptionStatus.APPROVED if outcome == "approve" else ExceptionStatus.REJECTED
            )
        assert [event.outcome for event in store.security.audit_log.events] == [
            "escalated",
            "escalated",
            {"approve": "approved", "reject": "rejected", "deny": "denied"}[outcome],
        ]
        assert all(
            request.approval_level is ExceptionApprovalLevel.DIRECTOR
            for request in store.exception_requests_by_draft_id["draft"]
        )
        restored = PlannerProposalStore(state_path=path)
        try:
            assert restored._serialize_state() == store._serialize_state()
        finally:
            restored.close()
    finally:
        store.close()


@pytest.mark.parametrize("approved", [False, True], ids=["reject", "approve"])
@pytest.mark.parametrize(
    ("failure", "error"),
    [
        ("missing_request", KeyError),
        ("final_request", InvalidExceptionTransition),
        ("escalation_audit", RuntimeError),
        ("authorization", HTTPException),
        ("decision_audit", RuntimeError),
    ],
)
def test_exception_decision_error_restores_overdue_siblings(
    tmp_path, monkeypatch, approved, failure, error
):
    """Errors after in-memory escalation must leave the entire draft unchanged."""
    store = PlannerProposalStore(state_path=tmp_path / "decision-error.sqlite3")
    request = ExceptionRequest(
        type=ExceptionType.ADVANCE_BOOKING,
        justification="Documented business need requires this travel exception. " * 2,
        requestor="traveler",
        amount="250",
        requested_at=datetime.now(UTC) - timedelta(hours=49),
    )
    target = request.model_copy(deep=True)
    if failure == "final_request":
        target.reject()
    requests = [request, target]
    store.exception_requests_by_draft_id["draft"] = requests
    store.security.audit_log.record(
        event_type=http_service.AuditEventType.EXCEPTION,
        actor="traveler",
        subject="draft",
        outcome="requested",
    )
    store._persist_state()
    before = store._serialize_state()
    persisted_before = store.store.load_snapshot()
    save = MagicMock(wraps=store.store.save_snapshot)
    monkeypatch.setattr(store.store, "save_snapshot", save)
    monkeypatch.setenv(
        EXCEPTION_TIER_ENTITLEMENT_ENV_VAR,
        (
            '{"director": "invalid-tier"}'
            if failure == "authorization"
            else '{"director": "director"}'
        ),
    )
    auth = PlannerAuthContext(
        subject="director",
        permissions=(Permission.APPROVE,),
        provider="google",
        expires_at=None,
        auth_mode=PlannerAuthMode.BOOTSTRAP_TOKEN,
    )
    record = store.security.audit_log.record
    outcomes = []

    def observe_audit(**kwargs):
        outcomes.append(kwargs["outcome"])
        record(**kwargs)
        if failure == "escalation_audit" and kwargs["outcome"] == "escalated":
            raise RuntimeError("escalation audit unavailable")
        if failure == "decision_audit" and kwargs["outcome"] in {"approved", "rejected"}:
            raise RuntimeError("decision audit unavailable")

    monkeypatch.setattr(store.security.audit_log, "record", observe_audit)
    try:
        with pytest.raises(error) as caught:
            store.decide_exception_request(
                "draft",
                exception_index=2 if failure == "missing_request" else 1,
                auth_context=auth,
                approved=approved,
            )
        if failure == "authorization":
            assert caught.value.status_code == 503
        expected_escalations = 1 if failure in {"final_request", "escalation_audit"} else 2
        assert outcomes.count("escalated") == expected_escalations
        if failure == "decision_audit":
            assert outcomes[-1] == ("approved" if approved else "rejected")
        save.assert_not_called()
        assert store.exception_requests_by_draft_id["draft"] is requests
        assert store._serialize_state() == before
        assert store.store.load_snapshot() == persisted_before
    finally:
        store.close()


@pytest.mark.parametrize("outcome", ["approve", "reject", "deny"])
def test_exception_decision_keeps_committed_state_when_refresh_would_fail(
    tmp_path, monkeypatch, outcome
):
    """A read outage after commit cannot roll back a saved decision or denial audit."""
    store = PlannerProposalStore(state_path=tmp_path / "decision-post-commit.sqlite3")
    request = ExceptionRequest(
        type=ExceptionType.ADVANCE_BOOKING,
        justification="Documented business need requires this travel exception. " * 2,
        requestor="traveler",
        amount="250",
        requested_at=datetime.now(UTC) - timedelta(hours=49),
    )
    store.exception_requests_by_draft_id["draft"] = [request]
    store._persist_state()
    monkeypatch.setenv(EXCEPTION_TIER_ENTITLEMENT_ENV_VAR, '{"director": "director"}')
    auth = PlannerAuthContext(
        subject="manager" if outcome == "deny" else "director",
        permissions=(Permission.APPROVE,),
        provider="google",
        expires_at=None,
        auth_mode=PlannerAuthMode.BOOTSTRAP_TOKEN,
    )
    save = store.store.save_snapshot
    load = store.store.load_snapshot
    committed_snapshots = []

    def save_then_lose_read_access(snapshot, **kwargs):
        save(snapshot, **kwargs)
        committed_snapshots.append(snapshot)

    def fail_post_commit_load():
        if committed_snapshots:
            raise OSError("post-commit read unavailable")
        return load()

    try:
        with monkeypatch.context() as failure:
            failure.setattr(store.store, "save_snapshot", save_then_lose_read_access)
            failure.setattr(store.store, "load_snapshot", fail_post_commit_load)
            if outcome == "deny":
                with pytest.raises(HTTPException) as caught:
                    store.decide_exception_request(
                        "draft", exception_index=0, auth_context=auth, approved=True
                    )
                assert caught.value.status_code == 403
            else:
                result = store.decide_exception_request(
                    "draft", exception_index=0, auth_context=auth, approved=outcome == "approve"
                )
                assert result == store.exception_requests_by_draft_id["draft"][0]

        assert len(committed_snapshots) == 1
        assert store._serialize_state() == committed_snapshots[0]
        assert store._database_snapshot == committed_snapshots[0]
        restored = PlannerProposalStore(state_path=store.state_path)
        try:
            assert restored._serialize_state() == committed_snapshots[0]
        finally:
            restored.close()
        saved = store.exception_requests_by_draft_id["draft"][0]
        assert saved.approval_level is ExceptionApprovalLevel.DIRECTOR
        assert (
            saved.status
            is {
                "approve": ExceptionStatus.APPROVED,
                "reject": ExceptionStatus.REJECTED,
                "deny": ExceptionStatus.ESCALATED,
            }[outcome]
        )
        assert [event.outcome for event in store.security.audit_log.events] == [
            "escalated",
            {"approve": "approved", "reject": "rejected", "deny": "denied"}[outcome],
        ]
    finally:
        store.close()


def test_separate_service_processes_preserve_concurrent_drafts(tmp_path):
    import travel_plan_permission

    path = tmp_path / "process-shared.sqlite3"
    source = Path(travel_plan_permission.__file__).resolve().parent.parent
    env = dict(os.environ, PYTHONPATH=str(source))
    code = """
import json, sys
from pathlib import Path
from travel_plan_permission.http_service import PlannerProposalStore
store = PlannerProposalStore(state_path=Path(sys.argv[1]))
sys.stdin.readline()
ids = [store.save_portal_draft({"traveler_name": f"{sys.argv[2]}-{i}"}).draft_id for i in range(5)]
store.close()
print(json.dumps(ids))
"""
    children = [
        subprocess.Popen(
            [sys.executable, "-c", code, str(path), name],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        )
        for name in ("first", "second")
    ]
    ids = []
    try:
        for child in children:
            child.stdin.write("go\n")
            child.stdin.flush()
        for child in children:
            stdout, stderr = child.communicate(timeout=20)
            assert child.returncode == 0, stderr
            ids.extend(json.loads(stdout))
        reopened = PlannerProposalStore(state_path=path)
        try:
            assert len(ids) == 10 and set(reopened.portal_drafts_by_id) == set(ids)
        finally:
            reopened.close()
    finally:
        for child in children:
            if child.poll() is None:
                child.kill()
                child.wait()


@pytest.mark.parametrize("fail", [False, True])
def test_postgres_service_lock_keeps_data_commits_independent(fail):
    from travel_plan_permission.persistence.postgres_store import PostgresPortalStateStore

    store = PostgresPortalStateStore("postgresql://test/db")
    conn = MagicMock()
    store._conn = conn
    marker = RuntimeError("operation failed")
    try:
        with store.service_operation():
            assert conn.commit.call_count == 1
            assert "pg_advisory_lock" in conn.execute.call_args.args[0]
            conn.commit()  # data/outbox save may commit while the session lock stays held
            if fail:
                raise marker
    except RuntimeError as exc:
        assert exc is marker and fail
    assert "pg_advisory_unlock" in conn.execute.call_args.args[0]
    assert conn.commit.call_count == 3
    conn.rollback.assert_called_once()


def test_sqlite_initialization_waits_for_another_service_operation(tmp_path, monkeypatch):
    """Startup must share service ownership before changing WAL/schema state."""
    path = tmp_path / "startup.sqlite3"
    first, second = SQLitePortalStateStore(path), SQLitePortalStateStore(path)
    first.initialize()
    finished, resume = threading.Event(), threading.Event()
    observed = queue.Queue()
    errors = []
    connect = sqlite3.connect
    connection = second._connection

    class ObservedLock:
        def __init__(self, handle):
            self.handle = handle

        def execute(self, statement):
            if statement == "BEGIN IMMEDIATE":
                self.handle.execute("PRAGMA busy_timeout=0")
                try:
                    return self.handle.execute(statement)
                except sqlite3.OperationalError as exc:
                    if exc.sqlite_errorcode != sqlite3.SQLITE_BUSY:
                        raise
                    # Signal only after real SQLite confirms another service owns
                    # the lock. A scheduler pause before initialize cannot pass.
                    observed.put("contended")
                    if not resume.wait(5):
                        raise RuntimeError("service owner did not release startup") from exc
                    self.handle.execute("PRAGMA busy_timeout=30000")
            return self.handle.execute(statement)

        def close(self):
            self.handle.close()

    def observe_connect(database, *args, **kwargs):
        handle = connect(database, *args, **kwargs)
        if threading.current_thread() is thread and str(database).endswith(".service-lock.sqlite3"):
            return ObservedLock(handle)
        return handle

    def observe_database_entry():
        observed.put("database-entered")
        return connection()

    monkeypatch.setattr(sqlite3, "connect", observe_connect)
    monkeypatch.setattr(second, "_connection", observe_database_entry)

    def initialize_peer():
        try:
            second.initialize()
        except Exception as exc:
            errors.append(exc)
        finally:
            finished.set()

    thread = threading.Thread(target=initialize_peer)
    try:
        with first.service_operation():
            thread.start()
            assert (
                observed.get(timeout=5) == "contended"
            ), "startup entered the database before contending for service ownership"
        resume.set()
        thread.join(5)
        assert finished.is_set() and not errors
    finally:
        resume.set()
        if thread.ident is not None:
            thread.join(5)
        first.close()
        second.close()


def test_resolve_postgres_admin_url_skips_when_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    from .portal_postgres_fixtures import resolve_postgres_admin_url

    monkeypatch.delenv("TPP_TEST_POSTGRES_ADMIN_URL", raising=False)
    with pytest.raises(pytest.skip.Exception, match="TPP_TEST_POSTGRES_ADMIN_URL"):
        resolve_postgres_admin_url()


def test_resolve_postgres_admin_url_fails_sanitized_without_leaking_credentials(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import traceback
    from types import SimpleNamespace

    from .portal_postgres_fixtures import resolve_postgres_admin_url

    secret = "super-secret-pg-password"
    url = f"postgresql://portal_test:{secret}@127.0.0.1:1/postgres"
    monkeypatch.setenv("TPP_TEST_POSTGRES_ADMIN_URL", url)

    def broken_connect(*_args: object, **_kwargs: object) -> None:
        raise ConnectionError(f"failed to connect to {url}")

    monkeypatch.setitem(sys.modules, "psycopg", SimpleNamespace(connect=broken_connect))
    with pytest.raises(pytest.fail.Exception) as caught:
        resolve_postgres_admin_url()
    assert str(caught.value) == "PostgreSQL connection failed: ConnectionError"
    assert caught.value.__context__ is None
    assert caught.value.__cause__ is None
    formatted = "".join(
        traceback.format_exception(type(caught.value), caught.value, caught.value.__traceback__)
    )
    assert secret not in formatted
    assert url not in formatted
