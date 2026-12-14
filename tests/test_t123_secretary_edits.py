# ruff: noqa: F811
"""TASK-123: the secretary edits the clinic configuration like the manager — never payments.

Owner rule (2026-12-13): the secretary sees and edits the Contexto "como o gestor, sem mexer em
acessos"; the "Pagamento do sinal" stays out for her — the payment account (reading included) and
the payment fields of the configuration remain the manager's. What is "the manager or the doctor
himself" (a professional's profile, services, hours, units, convênios, Google) accepts the
secretary for any professional of HER clinic (the tenant always comes from the claim).

Reuses the TASK-091 world (real app, real `get_current_tenant`; only brain-api's token
introspection is faked) and its lists of clinic writes and per-professional routes.
"""

import os

os.environ.setdefault("APP_ENV", "test")
os.environ.setdefault("ENCRYPTION_KEY", "gBSpATEZoI21UX0_59nHvxdUDJ4drCttg2RAEaPJc1w=")

from typing import get_args  # noqa: E402
from uuid import uuid4  # noqa: E402

import pytest  # noqa: E402
from sqlalchemy import select  # noqa: E402

from secretaria.api.hub.config import PAYMENT_CONFIG_FIELDS  # noqa: E402
from secretaria.core.hub_roles import is_clinic_config_editor  # noqa: E402
from secretaria.models import Professional, Service, Tenant  # noqa: E402
from secretaria.schemas.config import TenantConfigUpdate  # noqa: E402
from tests._reminder_fixtures import db  # noqa: E402,F401
from tests.test_t091_role_guards import (  # noqa: E402,F401
    CLINIC_WRITES,
    HEADERS,
    PROFESSIONAL_ROUTES,
    _forbidden,
    world,
)

# --- the role rule ------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("role", "is_owner", "is_manager", "expected"),
    [
        ("secretary", False, False, True),
        ("secretary", True, True, True),
        ("manager", False, False, True),
        ("doctor", True, False, True),
        ("doctor", False, True, True),
        ("doctor", False, False, False),
        ("admin", True, True, False),
        ("tenant_owner", True, True, False),
        ("Secretary", False, False, False),
        (None, False, False, False),
    ],
)
def test_config_editor_rule(role, is_owner, is_manager, expected):
    assert is_clinic_config_editor(role, is_owner, is_manager) is expected


def _is_payment_field(name: str) -> bool:
    return name.startswith(("pix_", "payment_", "deposit_")) or name == "paid_notices_auto_approved"


def test_every_payment_field_of_the_configuration_is_manager_only():
    """A payment field added later to the clinic patch must not slip past the manager-only list."""
    payment_like = {name for name in TenantConfigUpdate.model_fields if _is_payment_field(name)}
    assert payment_like == set(PAYMENT_CONFIG_FIELDS)


# --- what the secretary now edits ---------------------------------------------------------

_PAYMENT_BODIES = [
    {"pix_deposit_percent": 50},
    {"pix_deposit_enabled": False},
    {"pix_refund_window_hours": 24},
    {"payment_provider": "mercadopago"},
    {"deposit_timing": "before"},
    {"deposit_hold_ttl_minutes": 60},
]


def _carries_payment(body: dict | None) -> bool:
    if not body:
        return False
    fields = body.get("tenant", body)
    return isinstance(fields, dict) and any(_is_payment_field(k) for k in fields)


SECRETARY_CLINIC_WRITES = [w for w in CLINIC_WRITES if not _carries_payment(w[2])] + [
    ("PUT", "/tenants/me/insurance-plans/" + str(uuid4()) + "/payment-note", {"note": "reembolso"}),
    ("PUT", "/tenants/me/insurance-plans/" + str(uuid4()) + "/active", {"is_active": False}),
    ("PUT", "/tenants/me/professionals/{p}/insurance-acceptance/plan-order", {"plan_ids": []}),
    ("PATCH", "/tenants/me/professionals/{p}", {"is_active": False}),
    ("DELETE", "/tenants/me/services/{service}", None),
]


def _fill(world, path: str) -> str:
    return path.format(service=world["consulta"].id, unit=world["centro"].id, p=world["b"].id)


@pytest.mark.parametrize(("method", "path", "body"), SECRETARY_CLINIC_WRITES)
async def test_secretary_gets_past_the_role_gate_on_clinic_writes(world, method, path, body):
    world["as_role"]("secretary")
    path = _fill(world, path)
    response = await world["client"].request(method, path, headers=HEADERS, json=body)
    assert response.status_code != 403, (method, path, response.status_code, response.text)


@pytest.mark.parametrize(("method", "path", "body"), PROFESSIONAL_ROUTES)
async def test_secretary_works_on_any_professional_of_her_clinic(world, method, path, body):
    world["as_role"]("secretary")
    path = path.format(p=world["b"].id)
    response = await world["client"].request(method, path, headers=HEADERS, json=body)
    assert response.status_code != 403, (method, path, response.status_code, response.text)


async def test_secretary_saves_clinic_and_professional_through_configuration(world):
    world["as_role"]("secretary")
    response = await world["client"].put(
        "/tenants/me/configuration",
        headers=HEADERS,
        json={
            "tenant": {"clinic_description": "pela recepção"},
            "professional_id": str(world["b"].id),
            "professional": {"specialty": "Glaucoma"},
        },
    )
    assert response.status_code == 200, response.text
    async with world["db"]() as session:
        assert (await session.get(Tenant, world["tenant"].id)).clinic_description == "pela recepção"
        assert (await session.get(Professional, world["b"].id)).specialty == "Glaucoma"


async def test_secretary_renames_a_service(world):
    world["as_role"]("secretary")
    response = await world["client"].patch(
        f"/tenants/me/services/{world['consulta'].id}", headers=HEADERS, json={"name": "Retorno"}
    )
    assert response.status_code == 200, response.text
    async with world["db"]() as session:
        assert (await session.get(Service, world["consulta"].id)).name == "Retorno"


async def test_secretary_cannot_reach_a_professional_of_another_clinic(world):
    world["as_role"]("secretary")
    response = await world["client"].put(
        f"/tenants/me/professionals/{world['foreign'].id}/config",
        headers=HEADERS,
        json={"specialty": "Retina"},
    )
    assert response.status_code == 404, response.text


# --- what stays the manager's ------------------------------------------------------------

PAYMENT_ROUTES: list[tuple[str, str, dict | None]] = [
    ("GET", "/tenants/me/payment-accounts", None),
    ("GET", "/tenants/me/payment-accounts/asaas/checklist", None),
    ("PUT", "/tenants/me/payment-accounts/asaas/checklist", {}),
    ("POST", "/tenants/me/payment-accounts/asaas/test-charge", {}),
    ("PUT", "/tenants/me/payment-accounts/asaas/connection", {}),
    ("POST", "/tenants/me/payment-accounts/asaas/retry-webhook", {}),
    ("DELETE", "/tenants/me/payment-accounts/asaas", None),
    ("POST", "/tenants/me/payment-attention-items/" + str(uuid4()) + "/resolve", {}),
    ("PATCH", "/tenants/me/professionals/{p}", {"google_calendar_id": "outro@group.calendar"}),
]


@pytest.mark.parametrize(("method", "path", "body"), PAYMENT_ROUTES)
async def test_secretary_stays_out_of_payments(world, method, path, body):
    world["as_role"]("secretary")
    path = _fill(world, path)
    response = await world["client"].request(method, path, headers=HEADERS, json=body)
    assert _forbidden(response), (method, path, response.status_code, response.text)


@pytest.mark.parametrize("fields", _PAYMENT_BODIES)
@pytest.mark.parametrize("route", ["/tenants/me/configuration", "/tenants/me/config"])
async def test_secretary_cannot_save_a_payment_field(world, route, fields):
    world["as_role"]("secretary")
    body = {"tenant": fields} if route.endswith("configuration") else fields
    response = await world["client"].put(route, headers=HEADERS, json=body)
    assert _forbidden(response), (route, fields, response.status_code, response.text)


async def test_a_save_mixing_clinic_data_and_payment_is_refused_whole(world):
    world["as_role"]("secretary")
    response = await world["client"].put(
        "/tenants/me/configuration",
        headers=HEADERS,
        json={"tenant": {"clinic_description": "misturado", "pix_deposit_percent": 40}},
    )
    assert _forbidden(response), response.text
    async with world["db"]() as session:
        assert (await session.get(Tenant, world["tenant"].id)).clinic_description != "misturado"


async def test_manager_still_saves_payment_fields(world):
    world["as_manager"]()
    response = await world["client"].put(
        "/tenants/me/configuration",
        headers=HEADERS,
        json={"tenant": {"pix_refund_window_hours": 12}},
    )
    assert response.status_code == 200, response.text


def test_payment_provider_values_are_known():
    """The bodies above send real values; a renamed provider would turn the 403 checks into 422s."""
    annotation = TenantConfigUpdate.model_fields["payment_provider"].annotation
    assert "mercadopago" in get_args(get_args(annotation)[0])


# --- review C2: creating a professional never binds a calendar behind the manager's back -------

_CREATE = "/tenants/me/professionals"


async def _professional_names(world) -> set[str]:
    async with world["db"]() as session:
        rows = await session.scalars(
            select(Professional.name).where(Professional.tenant_id == world["tenant"].id)
        )
        return set(rows)


@pytest.mark.parametrize(
    "body",
    [
        {"name": "Dra. Nova", "is_active": False},
        {"name": "Dra. Nova", "is_active": False, "google_calendar_id": None},
        {"name": "Dra. Nova", "is_active": False, "google_calendar_id": "  "},
    ],
)
async def test_secretary_creates_a_professional_without_a_calendar(world, body):
    world["as_role"]("secretary")
    response = await world["client"].post(_CREATE, headers=HEADERS, json=body)
    assert response.status_code == 201, response.text
    assert "Dra. Nova" in await _professional_names(world)


async def test_secretary_cannot_create_a_professional_bound_to_a_calendar(world):
    world["as_role"]("secretary")
    response = await world["client"].post(
        _CREATE,
        headers=HEADERS,
        json={"name": "Dra. Agenda", "is_active": False, "google_calendar_id": "x@group.calendar"},
    )
    assert _forbidden(response), response.text
    assert "Dra. Agenda" not in await _professional_names(world)


async def test_a_new_professional_never_takes_a_calendar_already_in_use(world):
    async with world["db"]() as session:
        (await session.get(Professional, world["b"].id)).google_calendar_id = "agenda-b@group.cal"
        await session.commit()
    world["as_manager"]()
    taken = await world["client"].post(
        _CREATE,
        headers=HEADERS,
        json={
            "name": "Dra. Copia",
            "is_active": False,
            "google_calendar_id": " Agenda-B@group.cal ",
        },
    )
    assert taken.status_code == 409, taken.text
    assert taken.json()["detail"]["code"] == "calendar_in_use"
    assert "Dra. Copia" not in await _professional_names(world)
    own = await world["client"].post(
        _CREATE,
        headers=HEADERS,
        json={
            "name": "Dra. Propria",
            "is_active": False,
            "google_calendar_id": "propria@group.cal",
        },
    )
    assert own.status_code == 201, own.text
