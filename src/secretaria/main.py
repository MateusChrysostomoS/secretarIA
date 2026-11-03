"""FastAPI application entrypoint.

Run with:
    uvicorn secretaria.main:app --host 0.0.0.0 --port 8000
"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from arq import create_pool
from arq.connections import RedisSettings
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from secretaria.api import (
    health,
    internal,
    internal_patient_cleanup,
    internal_privacy,
    internal_provisioning,
    webhook,
    webhook_asaas,
    webhook_mercadopago_app,
    webhook_payments,
)
from secretaria.api.admin import insurance as admin_insurance, panel, tenants
from secretaria.api.hub import (
    analytics,
    calendar,
    config,
    context_completeness,
    context_sources,
    conversations,
    insurance,
    mp_connect,
    oauth,
    payment_accounts,
    payment_attention,
    payment_settings,
    professionals,
    release_offers,
    services,
    simulation,
    units,
)
from secretaria.config import get_settings
from secretaria.core.build_info import (
    build_identity,
    check_deploy_parity,
    publish_build_identity,
)
from secretaria.core.logging import get_logger, setup_logging

setup_logging()
logger = get_logger(__name__)


def warn_on_risky_payment_settings(settings) -> None:
    """Startup warnings for payment settings that are valid but almost surely a mistake."""
    from secretaria.services.payments import mp_gate

    if mp_gate.test_environment_in_production(settings):
        logger.critical("mercadopago_test_environment_in_production")


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Create the arq Redis pool on startup, close it on shutdown.

    The pool is stored on `app.state.arq_pool` so the webhook handler can
    enqueue jobs. If Redis is unreachable the API still starts (so /health
    works); POST /webhook then returns 503 until the queue is back.

    Startup also announces this process's build identity and compares it with
    the worker's (FIX_01 §5.1/§5.2): the API and the worker are deployed
    manually and separately, so "deployed one, forgot the other" must be
    visible here instead of surfacing days later as broken personalisation.
    Both calls are fail-open — with no pool they are silent no-ops.
    """
    settings = get_settings()
    identity = build_identity("api")
    logger.info("api_starting", env=settings.APP_ENV, **identity.as_dict())
    warn_on_risky_payment_settings(settings)
    try:
        app.state.arq_pool = await create_pool(RedisSettings.from_dsn(settings.REDIS_URL))
        logger.info("api_arq_pool_connected")
    except Exception as exc:
        app.state.arq_pool = None
        logger.error("api_arq_pool_connect_failed", error=str(exc))

    await publish_build_identity(app.state.arq_pool, identity)
    await check_deploy_parity(app.state.arq_pool, identity)

    try:
        yield
    finally:
        pool = getattr(app.state, "arq_pool", None)
        if pool is not None:
            # redis>=5 renamed close() -> aclose(); support both.
            closer = getattr(pool, "aclose", None) or pool.close
            await closer()
        logger.info("api_stopped")


def create_app() -> FastAPI:
    """Build and configure the FastAPI application."""
    app = FastAPI(
        title="SecretarIA WhatsApp Service",
        version="0.1.0",
        lifespan=lifespan,
    )
    # CORS for the Next.js doctor portal (origins are configurable per env).
    app.add_middleware(
        CORSMiddleware,
        allow_origins=get_settings().cors_origins,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    app.include_router(health.router, tags=["health"])
    app.include_router(webhook.router, tags=["webhook"])
    # Asaas Pix-deposit payment webhook (fast-ACK; auth+processing happen in
    # the arq worker — see api/webhook_asaas.py's module docstring).
    app.include_router(webhook_asaas.router, tags=["webhook"])
    # Per-clinic payment webhook (any provider): authenticated and PERSISTED before the 200,
    # a deliberate payments-only exception to the fast-ACK rule - see api/webhook_payments.py.
    app.include_router(webhook_payments.router, tags=["webhook"])
    # Application-level Mercado Pago webhook (`app` notification mode): signature verified before
    # any SQL, the clinic found by the charge id, the event persisted before the 200.
    app.include_router(webhook_mercadopago_app.router, tags=["webhook"])
    # Internal-only service-to-service surface (brain-api -> appointments/patients),
    # guarded by X-Internal-Api-Key at the router level (self-tags "internal").
    app.include_router(internal.router)
    # LGPD privacy endpoints (export/erase), same X-Internal-Api-Key gate.
    app.include_router(internal_privacy.router)
    app.include_router(internal_patient_cleanup.router)
    # Onboarding/provisioning endpoints (contract v1 §4), same X-Internal-Api-Key gate.
    app.include_router(internal_provisioning.router)
    app.include_router(panel.router, tags=["admin"])
    # Admin fleet view: list tenants + per-tenant Google Calendar health (router self-tags).
    app.include_router(tenants.router)
    # Admin: extend the global convênio catalog without a code migration.
    app.include_router(admin_insurance.router, tags=["admin"])
    # Doctor hub: tenant config + Google Calendar OAuth onboarding + calendar actions.
    app.include_router(config.router)
    app.include_router(simulation.router)
    app.include_router(context_completeness.router)
    app.include_router(context_sources.router)
    app.include_router(oauth.router)
    # Mercado Pago connection (OAuth start / public callback / complete / disconnect).
    app.include_router(mp_connect.router)
    app.include_router(calendar.router)
    # The clinic's canonical service catalog — the ONE place a service's name
    # and copy are edited; professionals reference its ids. Core wiring, never
    # entitlement-gated (see api/hub/services.py).
    app.include_router(services.router)
    # The convênio catalog (global) + the clinic's plans + each doctor's plans;
    # same core-wiring rule as the service catalog (see api/hub/insurance.py).
    app.include_router(insurance.router)
    # Payment provider connection (the clinic pastes its Asaas key ONCE; write-only, rate
    # limited, never echoed - see api/hub/payment_accounts.py). Core wiring, not add-on gated:
    # cancelling the Pix add-on must never lock a clinic out of disconnecting its key.
    app.include_router(payment_accounts.router)
    app.include_router(payment_attention.router)
    app.include_router(release_offers.router)
    app.include_router(payment_settings.router)
    # Addon CRUD: multi_professional / multi_unit (entitlement + limit gated
    # in the routers themselves; see api/hub/professionals.py, api/hub/units.py).
    app.include_router(professionals.router)
    app.include_router(units.router)
    # Per-conversation manual handover control for the dashboard (list +
    # BOT_ACTIVE/HUMAN_ACTIVE toggle); see api/hub/conversations.py.
    app.include_router(conversations.router)
    # analytics_bi addon: booking-count summary (entitlement gated in the router).
    app.include_router(analytics.router)
    return app


app = create_app()
