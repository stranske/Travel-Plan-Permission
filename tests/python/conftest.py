"""Test configuration for adding src to the import path."""

from __future__ import annotations

import os
import sys
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

import pytest

ROOT = Path(__file__).resolve().parents[2]
SRC_PATH = ROOT / "src"
if str(SRC_PATH) not in sys.path:
    sys.path.insert(0, str(SRC_PATH))


@pytest.fixture(autouse=True)
def isolated_portal_state(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Keep default HTTP service state isolated across parallel test workers."""

    monkeypatch.setenv("TPP_PORTAL_STATE_PATH", str(tmp_path / "portal-runtime-state.sqlite3"))


@pytest.fixture
def receipt_hosted_delivery():
    """Offline hosted-adapter contract: bind receipt, exact expiry, and signature."""
    import hashlib
    import hmac
    from urllib.parse import parse_qs, urlencode, urlsplit

    from travel_plan_permission.receipt_delivery import ReceiptDelivery

    key = b"deterministic-receipt-test-key"
    origin = "https://receipts.finance.internal"

    def signature(reference, expires):
        return hmac.new(key, f"{reference}\n{expires}".encode(), hashlib.sha256).hexdigest()

    def signer(reference, expiry):
        expires = str(int(expiry.timestamp()))
        return (
            origin
            + "/receipt?"
            + urlencode(
                {
                    "receipt": reference,
                    "expires": expires,
                    "signature": signature(reference, expires),
                }
            )
        )

    def verifier(url, reference, expiry, now):
        try:
            params = parse_qs(urlsplit(url).query, keep_blank_values=True, strict_parsing=True)
            if set(params) != {"receipt", "expires", "signature"} or any(
                len(values) != 1 or not values[0] for values in params.values()
            ):
                return False
            expires = params["expires"][0]
            return (
                params["receipt"] == [reference]
                and int(expires) == int(expiry.timestamp())
                and now.timestamp() < int(expires)
                and hmac.compare_digest(params["signature"][0], signature(reference, expires))
            )
        except (ValueError, KeyError):
            return False

    return ReceiptDelivery("hosted-signed", origin=origin, signer=signer, verifier=verifier)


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


def _portal_service_factory_impl(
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
        admin_url = os.getenv("TPP_TEST_POSTGRES_ADMIN_URL")
        if not admin_url:
            pytest.skip("Set TPP_TEST_POSTGRES_ADMIN_URL for the real-server arm")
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


@pytest.fixture(params=["sqlite", "postgres"])
def portal_service_factory(request, tmp_path, monkeypatch):
    """Never touch an existing database: each arm creates its own backend."""
    yield from _portal_service_factory_impl(request, tmp_path, monkeypatch)
