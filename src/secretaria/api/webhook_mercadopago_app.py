"""Application-level Mercado Pago webhook: POST /webhooks/mercadopago-app.

Used when Mercado Pago sends every notification to the ONE webhook of the platform's
application (the default `app` mode: the Orders API has no documented per-order
`notification_url`, proof G2). The clinic is NOT in the URL, so:

1. authenticity is checked FIRST, before any SQL (`x-signature` with the application's secret;
   an empty secret fails closed; in `hint_only` mode the signature is not required and step 2
   is the guard);
2. the clinic is found by the CHARGE id (`pix_deposits`, UNIQUE(provider, provider_charge_id);
   else a difference charge in `deposit_adjustments`, through its Mercado Pago deposit),
   never by anything the payer typed. An id we never created is answered 200 `ignored`: a 4xx
   would only make the provider retry, and would tell a prober which ids exist;
3. the event must come from the environment of that clinic's account (ruling R1): body
   `live_mode` True <=> `oauth_environment == "prod"`, False <=> `"test"`. An account with no
   recorded environment, or an event without a boolean `live_mode`, never matches (strict);
4. with `MERCADOPAGO_USER_ID_CHECK`, the body `user_id` must be the seller stored at connection;
5. the event is made durable (`payment_webhook_events`, per-clinic idempotency key) BEFORE the
   200 and only its row id goes to arq: the same persist-first exception as
   `api/webhook_payments.py`, for the same reasons (money must not depend on an in-memory
   queue). `api/webhook.py` (Meta) is unchanged.

A valid signature does not prove a payment: `get_charge` with the clinic's own token is the
authority in the event processor, so a leaked secret alone moves no money. Nothing of the
payload is echoed in a response or a log line.
"""

import json
from uuid import UUID

from fastapi import APIRouter, Depends, Request, Response
from fastapi.responses import JSONResponse
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from secretaria.config import get_settings
from secretaria.core.database import get_session
from secretaria.core.logging import get_logger
from secretaria.models import ClinicPaymentAccount, DepositAdjustment, PixDeposit
from secretaria.models.payment_webhook_event import EVENT_RECEIVED, PaymentWebhookEvent
from secretaria.services.payments import accounts, registry
from secretaria.services.payments.db_utils import insert_ignore
from secretaria.services.payments.provider import PaymentAccount
from secretaria.services.payments.webhook_payload import event_to_dict, minimize_payload

logger = get_logger(__name__)
router = APIRouter()

MAX_BODY_BYTES = 64 * 1024
PROVIDER = "mercadopago"

# `verify_webhook` takes an account; at application level the only secret is the platform's
# (`Settings.MERCADOPAGO_WEBHOOK_SECRET`), so the account carries none.
_PLATFORM_ACCOUNT = PaymentAccount(tenant_id=UUID(int=0), provider=PROVIDER)


def _ignored() -> JSONResponse:
    return JSONResponse({"status": "ignored"}, status_code=200)


def _environment_matches(row: ClinicPaymentAccount | None, body: dict) -> bool:
    """R1: the event's `live_mode` against the account's recorded environment. Strict: a
    missing/non-boolean `live_mode` or an account with no environment never matches."""
    live_mode = body.get("live_mode")
    environment = row.oauth_environment if row is not None else None
    if isinstance(live_mode, bool) and environment in ("test", "prod"):
        if live_mode is (environment == "prod"):
            return True
    logger.warning(
        "mp_app_webhook_environment_mismatch",
        live_mode_present=isinstance(live_mode, bool),
        live_mode=live_mode is True,
        account_environment_set=environment in ("test", "prod"),
        account_is_prod=environment == "prod",
    )
    return False


async def _tenant_of_charge(session: AsyncSession, provider_charge_id: str) -> UUID | None:
    """The clinic that owns this charge id: a deposit, else a difference (adjustment) charge
    of a Mercado Pago deposit of the SAME clinic."""
    tenant_id = await session.scalar(
        select(PixDeposit.tenant_id).where(
            PixDeposit.provider == PROVIDER,
            PixDeposit.provider_charge_id == provider_charge_id,
        )
    )
    if tenant_id is not None:
        return tenant_id
    return await session.scalar(
        select(DepositAdjustment.tenant_id)
        .join(PixDeposit, PixDeposit.id == DepositAdjustment.deposit_id)
        .where(
            DepositAdjustment.provider_charge_id == provider_charge_id,
            PixDeposit.tenant_id == DepositAdjustment.tenant_id,
            PixDeposit.provider == PROVIDER,
        )
    )


def _seller_matches(row: ClinicPaymentAccount | None, body: dict) -> bool:
    """`user_id` of the notification vs the seller id stored at connection (proof G4). With
    nothing stored there is nothing to compare, so it does not block."""
    expected = row.external_account_id if row is not None else None
    return not expected or str(body.get("user_id")) == str(expected)


@router.post("/webhooks/mercadopago-app")
async def receive_mercadopago_app_webhook(
    request: Request, session: AsyncSession = Depends(get_session)
) -> Response:
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > MAX_BODY_BYTES:
        return Response(status_code=413)
    if "json" not in (request.headers.get("content-type") or "").lower():
        return Response(status_code=415)
    raw_body = await request.body()
    if len(raw_body) > MAX_BODY_BYTES:
        return Response(status_code=413)

    impl = registry.find_provider(PROVIDER)
    if impl is None:
        return Response(status_code=404)
    headers, query = dict(request.headers), dict(request.query_params)
    if not impl.verify_webhook(_PLATFORM_ACCOUNT, headers, raw_body, query):
        logger.warning("mp_app_webhook_auth_failed")
        return Response(status_code=401)

    try:
        events = impl.parse_webhook(raw_body, headers)
        body = json.loads(raw_body)
    except ValueError:
        logger.warning("mp_app_webhook_unparseable")
        return _ignored()
    if not events or not isinstance(body, dict):
        return _ignored()

    settings = get_settings()
    raw = minimize_payload(body)
    matched = 0
    new_ids = []
    try:
        for event in events:
            tenant_id = await _tenant_of_charge(session, event.provider_charge_id)
            if tenant_id is None:
                continue
            row = await accounts.get_account_row(session, tenant_id=tenant_id, provider=PROVIDER)
            if not _environment_matches(row, body):
                continue
            if settings.MERCADOPAGO_USER_ID_CHECK and not _seller_matches(row, body):
                logger.warning("mp_app_webhook_seller_mismatch", tenant_id=str(tenant_id))
                continue
            matched += 1
            row_id = await insert_ignore(
                session,
                PaymentWebhookEvent,
                {
                    "tenant_id": tenant_id,
                    "provider": PROVIDER,
                    "event_id": event.event_id,
                    "provider_charge_id": event.provider_charge_id,
                    "event_type": event.event_type[:64],
                    "status": EVENT_RECEIVED,
                    "attempts": 0,
                    "payload": {"normalized": event_to_dict(event), "raw": raw},
                },
                index_elements=["tenant_id", "provider", "event_id"],
            )
            if row_id is not None:
                new_ids.append(row_id)
        await session.commit()
    except SQLAlchemyError as exc:
        await session.rollback()
        logger.error("mp_app_webhook_persist_failed", error_type=type(exc).__name__)
        return JSONResponse({"status": "unavailable"}, status_code=503)

    pool = getattr(request.app.state, "arq_pool", None)
    for row_id in new_ids:
        try:
            if pool is None:
                raise RuntimeError("arq pool unavailable")
            await pool.enqueue_job("process_payment_event", str(row_id))
        except Exception as exc:  # noqa: BLE001 - durable already; the F1 sweep re-enqueues
            logger.warning("mp_app_webhook_enqueue_failed", error_type=type(exc).__name__)

    if not matched:
        return _ignored()
    logger.info("mp_app_webhook_received", new=len(new_ids))
    return JSONResponse({"status": "ok" if new_ids else "duplicate"}, status_code=200)
