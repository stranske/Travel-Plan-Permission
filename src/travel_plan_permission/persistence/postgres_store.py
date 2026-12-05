"""Postgres-backed portal state store, gated on TPP_PORTAL_DATABASE_URL.

The driver (``psycopg``) is loaded lazily so the import cost only applies
when a Postgres URL is configured. The schema and per-namespace reconcile
semantics mirror :class:`SQLitePortalStateStore`; the SQL strings differ only
where Postgres syntax requires (e.g. ``ON CONFLICT`` parameter ordering).
"""

from __future__ import annotations

import json
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from .sql_store import SqlSnapshotStore

if TYPE_CHECKING:  # pragma: no cover — typing-only import
    from psycopg import Connection, Cursor

SCHEMA_VERSION = 1

_SCHEMA_STATEMENTS: tuple[str, ...] = (
    """
    CREATE SCHEMA IF NOT EXISTS tpp
    """,
    """
    CREATE TABLE IF NOT EXISTS tpp.schema_version (
        version INTEGER PRIMARY KEY,
        applied_at TIMESTAMPTZ NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS tpp.portal_records (
        namespace TEXT NOT NULL,
        record_key TEXT NOT NULL,
        payload_json JSONB NOT NULL,
        updated_at TIMESTAMPTZ NOT NULL,
        PRIMARY KEY (namespace, record_key)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS tpp.portal_singletons (
        namespace TEXT PRIMARY KEY,
        payload_json JSONB NOT NULL,
        updated_at TIMESTAMPTZ NOT NULL
    )
    """,
)


class PostgresPortalStateStore(SqlSnapshotStore):
    """Postgres-backed portal state store using one locked shared connection."""

    def __init__(self, database_url: str) -> None:
        self._database_url = database_url
        self._conn: Connection | None = None
        self._write_lock = threading.RLock()

    @contextmanager
    def service_operation(self) -> Iterator[None]:
        """Use a database-wide session lock across independently committed saves."""
        with self._write_lock:
            conn = self._connection()
            key = 0x54505053544F5245  # TPPSTORE: scoped to this PostgreSQL database.
            try:
                conn.execute("SELECT pg_advisory_lock(%s)", (key,))
                conn.commit()
                yield
            finally:
                conn.rollback()
                conn.execute("SELECT pg_advisory_unlock(%s)", (key,))
                conn.commit()

    @property
    def database_url(self) -> str:
        return self._database_url

    def _connection(self) -> Connection:
        with self._write_lock:
            if self._conn is None:
                try:
                    import psycopg
                except ImportError as exc:
                    raise RuntimeError(
                        "TPP_PORTAL_DATABASE_URL is set but the 'psycopg' driver is "
                        "not installed. Install the optional 'postgres' extra: "
                        "pip install travel-plan-permission[postgres]"
                    ) from exc
                self._conn = psycopg.connect(self._database_url, autocommit=False)
            return self._conn

    def initialize(self) -> None:
        with self._write_lock:
            conn = self._connection()
            with conn.transaction(), conn.cursor() as cur:
                for stmt in _SCHEMA_STATEMENTS:
                    cur.execute(stmt)
                cur.execute(
                    "INSERT INTO tpp.schema_version (version, applied_at) "
                    "VALUES (%s, %s) ON CONFLICT (version) DO NOTHING",
                    (SCHEMA_VERSION, _now()),
                )
                cur.execute(
                    "SELECT payload_json FROM tpp.portal_singletons WHERE namespace = %s",
                    ("review_ids_by_draft_id",),
                )
                legacy = cur.fetchone()
                if legacy is not None:
                    index = _coerce_jsonb(legacy[0])
                    if not isinstance(index, dict):
                        raise ValueError("legacy review index is not a mapping")
                    for key, value in index.items():
                        cur.execute(
                            "INSERT INTO tpp.portal_records VALUES (%s, %s, %s::jsonb, %s) "
                            "ON CONFLICT (namespace, record_key) DO NOTHING",
                            ("review_ids_by_draft_id", str(key), json.dumps(value), _now()),
                        )
                    cur.execute(
                        "DELETE FROM tpp.portal_singletons WHERE namespace = %s",
                        ("review_ids_by_draft_id",),
                    )

    def _select_all(self) -> tuple[list[tuple[str, str, object]], list[tuple[str, object]]]:
        with self._write_lock:
            conn = self._connection()
            with conn.cursor() as cur:
                cur.execute("SELECT namespace, record_key, payload_json FROM tpp.portal_records")
                records = cur.fetchall()
                cur.execute("SELECT namespace, payload_json FROM tpp.portal_singletons")
                singletons = cur.fetchall()
            conn.commit()
            return records, singletons

    @contextmanager
    def _transaction(self) -> Iterator[Cursor[object]]:
        with self._write_lock:
            conn = self._connection()
            with conn.transaction(), conn.cursor() as cur:
                yield cur

    def _delete_absent_records(
        self, handle: Cursor[object], namespace: str, record_keys: list[str]
    ) -> None:
        if record_keys:
            handle.execute(
                "DELETE FROM tpp.portal_records "
                "WHERE namespace = %s "
                "AND NOT (record_key = ANY(%s))",
                (namespace, record_keys),
            )
        else:
            handle.execute(
                "DELETE FROM tpp.portal_records WHERE namespace = %s",
                (namespace,),
            )

    def _upsert_record(
        self,
        handle: Cursor[object],
        namespace: str,
        record_key: str,
        payload: object,
        updated_at: object,
    ) -> None:
        handle.execute(
            "INSERT INTO tpp.portal_records "
            "(namespace, record_key, payload_json, updated_at) "
            "VALUES (%s, %s, %s::jsonb, %s) "
            "ON CONFLICT (namespace, record_key) DO UPDATE SET "
            "payload_json = EXCLUDED.payload_json, "
            "updated_at = EXCLUDED.updated_at",
            (
                namespace,
                record_key,
                json.dumps(payload, sort_keys=True),
                updated_at,
            ),
        )

    def _upsert_singleton(
        self,
        handle: Cursor[object],
        namespace: str,
        payload: object,
        updated_at: object,
    ) -> None:
        handle.execute(
            "INSERT INTO tpp.portal_singletons "
            "(namespace, payload_json, updated_at) "
            "VALUES (%s, %s::jsonb, %s) "
            "ON CONFLICT (namespace) DO UPDATE SET "
            "payload_json = EXCLUDED.payload_json, "
            "updated_at = EXCLUDED.updated_at",
            (namespace, json.dumps(payload, sort_keys=True), updated_at),
        )

    def _now(self) -> datetime:
        return _now()

    def _coerce_payload(self, value: object) -> object:
        return _coerce_jsonb(value)

    def close(self) -> None:
        with self._write_lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None


def _now() -> datetime:
    return datetime.now(UTC)


def _coerce_jsonb(value: object) -> object:
    """Return ``value`` as a Python object regardless of psycopg's JSONB shape."""

    if isinstance(value, (dict, list, int, float, bool)) or value is None:
        return value
    if isinstance(value, (str, bytes, bytearray)):
        text = value.decode() if isinstance(value, (bytes, bytearray)) else value
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            # JSONB string scalars (e.g. review IDs) are returned bare by psycopg.
            return text
    return value
