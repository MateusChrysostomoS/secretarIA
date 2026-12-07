"""TASK-115 Plano 3: the billing flag and the QA-clinic exclusion list (config.py)."""

import json
from uuid import uuid4

from secretaria.config import Settings


def test_billing_is_off_by_default():
    assert Settings().APPOINTMENT_BILLING_ENABLED is False


def test_excluded_tenants_accept_comma_and_json():
    a, b = uuid4(), uuid4()
    comma = Settings(APPOINTMENT_BILLING_EXCLUDED_TENANT_IDS=f"{a}, {b}")
    as_json = Settings(APPOINTMENT_BILLING_EXCLUDED_TENANT_IDS=json.dumps([str(a), str(b)]))
    assert comma.appointment_billing_excluded_tenants == frozenset({a, b})
    assert as_json.appointment_billing_excluded_tenants == frozenset({a, b})
    empty = Settings(APPOINTMENT_BILLING_EXCLUDED_TENANT_IDS="")
    assert empty.appointment_billing_excluded_tenants == frozenset()


def test_a_bad_excluded_entry_disables_instead_of_crashing():
    bad = Settings(APPOINTMENT_BILLING_EXCLUDED_TENANT_IDS="nope")
    assert bad.appointment_billing_excluded_tenants is None
    mixed = Settings(APPOINTMENT_BILLING_EXCLUDED_TENANT_IDS=f"{uuid4()},nope")
    assert mixed.appointment_billing_excluded_tenants is None
    broken_json = Settings(APPOINTMENT_BILLING_EXCLUDED_TENANT_IDS='["' + str(uuid4()))
    assert broken_json.appointment_billing_excluded_tenants is None
