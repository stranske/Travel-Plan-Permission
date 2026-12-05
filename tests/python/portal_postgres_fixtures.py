"""Shared PostgreSQL portal test helpers (importable from tests and conftest)."""

from __future__ import annotations

import os
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

import pytest


def resolve_postgres_admin_url() -> str:
    """Return the disposable-database admin URL, skip if unset, or fail if unreachable.

    The full Python CI matrix does not start PostgreSQL, so leaving
    ``TPP_TEST_POSTGRES_ADMIN_URL`` unset skips the postgres param arms. When the
    variable is configured (for example in the PostgreSQL acceptance workflow),
    connection failures must fail fixture setup with a sanitized diagnostic rather
    than silently skipping or leaking credentials.
    """

    admin_url = os.getenv("TPP_TEST_POSTGRES_ADMIN_URL")
    if not admin_url:
        pytest.skip("Set TPP_TEST_POSTGRES_ADMIN_URL for the real-server arm")
    failure_type: str | None = None
    try:
        import psycopg

        with psycopg.connect(admin_url, autocommit=True, connect_timeout=3) as conn:
            conn.execute("SELECT 1")
    except Exception as exc:
        failure_type = type(exc).__name__
    if failure_type is not None:
        pytest.fail(f"PostgreSQL connection failed: {failure_type}", pytrace=False)
    return admin_url


@contextmanager
def isolated_postgres_database(admin_url: str) -> Iterator[str]:
    """Mint a disposable database and drop it after the test arm completes."""

    import psycopg
    from psycopg import sql
    from psycopg.conninfo import make_conninfo

    admin = psycopg.connect(admin_url, autocommit=True, connect_timeout=5)
    name = "tpp_test_" + uuid4().hex
    try:
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    except BaseException:
        admin.close()
        raise
    database_url = make_conninfo(admin_url, dbname=name, connect_timeout=5)
    try:
        yield database_url
    finally:
        try:
            admin.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(name)))
        finally:
            admin.close()


def configure_resolved_portal_backend(
    monkeypatch: pytest.MonkeyPatch, database_url: str | None
) -> None:
    if database_url:
        monkeypatch.setenv("TPP_PORTAL_DATABASE_URL", database_url)
    else:
        monkeypatch.delenv("TPP_PORTAL_DATABASE_URL", raising=False)
    monkeypatch.delenv("TPP_PORTAL_BACKEND", raising=False)


def portal_service_factory_impl(
    request,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[Callable[[], object]]:
    from travel_plan_permission.http_service import PlannerProposalStore
    from travel_plan_permission.persistence import SQLitePortalStateStore
    from travel_plan_permission.persistence.postgres_store import PostgresPortalStateStore

    stores: list[PlannerProposalStore] = []
    database_url: str | None = None

    def create() -> PlannerProposalStore:
        service = PlannerProposalStore(state_path=tmp_path / "portal.sqlite3")
        assert isinstance(
            service.store,
            PostgresPortalStateStore if database_url else SQLitePortalStateStore,
        )
        stores.append(service)
        return service

    if request.param == "postgres":
        admin_url = resolve_postgres_admin_url()
        with isolated_postgres_database(admin_url) as url:
            database_url = url
            configure_resolved_portal_backend(monkeypatch, database_url)
            try:
                yield create
            finally:
                for service in stores:
                    service.close()
    else:
        configure_resolved_portal_backend(monkeypatch, None)
        try:
            yield create
        finally:
            for service in stores:
                service.close()
