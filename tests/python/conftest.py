"""Test configuration for adding src to the import path."""

from __future__ import annotations

import sys
from pathlib import Path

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


@pytest.fixture(params=["sqlite", "postgres"])
def service_factory(request, tmp_path, monkeypatch):
    """Never touch an existing database: the real-server arm creates its own."""
    from uuid import uuid4

    from travel_plan_permission.http_service import PlannerProposalStore
    from travel_plan_permission.persistence import SQLitePortalStateStore
    from travel_plan_permission.persistence.postgres_store import PostgresPortalStateStore

    stores = []
    admin = None
    name = None
    database_url = None
    if request.param == "postgres":
        import os

        admin_url = os.getenv("TPP_TEST_POSTGRES_ADMIN_URL")
        if not admin_url:
            pytest.skip("Set TPP_TEST_POSTGRES_ADMIN_URL for the real-server arm")
        # A requested real-server run must fail if the driver/server is unavailable.
        import psycopg
        from psycopg import sql
        from psycopg.conninfo import make_conninfo

        admin = psycopg.connect(admin_url, autocommit=True, connect_timeout=5)
        name = "tpp_test_" + uuid4().hex
        try:
            admin.execute(sql.SQL("CREATE DATABASE {} ").format(sql.Identifier(name)))
        except BaseException:
            admin.close()
            raise
        database_url = make_conninfo(admin_url, dbname=name, connect_timeout=5)
        monkeypatch.setenv("TPP_PORTAL_DATABASE_URL", database_url)
    else:
        monkeypatch.delenv("TPP_PORTAL_DATABASE_URL", raising=False)
    monkeypatch.delenv("TPP_PORTAL_BACKEND", raising=False)

    def create():
        # Exercise the production environment resolver, not a directly injected mock.
        service = PlannerProposalStore(state_path=tmp_path / "portal.sqlite3")
        assert isinstance(
            service.store,
            PostgresPortalStateStore if database_url else SQLitePortalStateStore,
        )
        stores.append(service)
        return service

    try:
        yield create
    finally:
        for service in stores:
            service.close()
        if admin is not None:
            try:
                admin.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(name)))
            finally:
                admin.close()
