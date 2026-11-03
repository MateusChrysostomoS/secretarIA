"""Real-Postgres proof of the token renewal lock (opt-in: PAYMENTS_TEST_PG_URL).

SQLite ignores `FOR UPDATE`, so only a real Postgres can show that two renewals racing for the
same clinic do NOT both call Mercado Pago (which would rotate the refresh token twice and strand
one of the two writers with a dead token).
"""

import asyncio
import os
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from secretaria.core.crypto import decrypt
from secretaria.core.database import Base
from secretaria.models import Tenant
from secretaria.services import tenant_config as cfg
from secretaria.services.payments import accounts, mp_tokens
from tests.mp_support import ACCESS, REFRESH, FakeMercadoPagoOAuth

PG_URL = os.environ.get("PAYMENTS_TEST_PG_URL")
pytestmark = pytest.mark.skipif(not PG_URL, reason="set PAYMENTS_TEST_PG_URL to a throwaway server")


@pytest_asyncio.fixture
async def maker():
    """A database of its own per test (created, used, dropped); never an existing one."""
    name = f"mp_tokens_{uuid4().hex[:10]}"
    admin = create_async_engine(PG_URL, isolation_level="AUTOCOMMIT")
    async with admin.connect() as conn:
        await conn.exec_driver_sql(f'CREATE DATABASE "{name}"')
    engine = create_async_engine(PG_URL.rpartition("/")[0] + f"/{name}", pool_size=6)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    await engine.dispose()
    async with admin.connect() as conn:
        await conn.exec_driver_sql(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
    await admin.dispose()


async def _seed(maker, now):
    async with maker() as session:
        tenant = Tenant(id=uuid4(), clinic_name="Clinic", phone_number_id="pn-pg")
        session.add(tenant)
        await session.flush()
        row = await accounts.get_or_create_account_row(
            session, tenant_id=tenant.id, provider="mercadopago"
        )
        cfg.set_payment_account_secrets(row, access_token=ACCESS, refresh_token=REFRESH)
        row.status = "connected"
        row.oauth_access_expires_at = now + timedelta(days=10)
        await session.commit()
        return tenant.id


async def _renew(maker, tenant_id, oauth, now, stale):
    async with maker() as session:
        return await mp_tokens.refresh_account(
            session, tenant_id=tenant_id, now=now, oauth=oauth, stale_access_token=stale
        )


@pytest.mark.parametrize("stale", [None, ACCESS], ids=["daily-step", "401-retry"])
async def test_two_simultaneous_renewals_call_mercado_pago_once_and_keep_the_new_pair(maker, stale):
    now = datetime.now(UTC)
    tenant_id = await _seed(maker, now)
    oauth = FakeMercadoPagoOAuth(delay=0.4)  # wide enough that both are in flight together

    first, second = await asyncio.gather(
        _renew(maker, tenant_id, oauth, now, stale), _renew(maker, tenant_id, oauth, now, stale)
    )

    assert sorted([first[0], second[0]]) == ["fresh_already", "refreshed"]
    assert oauth.refreshes == 1  # the provider rotated the refresh token exactly once
    assert first[1] == second[1] == f"{ACCESS}-n1"  # both callers hold the SAME, current token
    async with maker() as session:
        row = await accounts.get_account_row(session, tenant_id=tenant_id, provider="mercadopago")
        assert decrypt(row.access_token_encrypted) == f"{ACCESS}-n1"
        assert decrypt(row.refresh_token_encrypted) == f"{REFRESH}-n1"
