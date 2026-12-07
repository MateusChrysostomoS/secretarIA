"""TASK-115 Plano 3: `appointment_charges` ledger + `appointment_billing_state` (e5c1a9d7b3f8).

Runs the revision file itself on a fresh SQLite database (with the two tables it references
created by hand), so the DDL the deploy runs is what is tested - not only the ORM metadata.
"""

import importlib.util
from pathlib import Path
from uuid import uuid4

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy.exc import IntegrityError

from secretaria.core.database import Base
from secretaria.models import AppointmentBillingState, AppointmentCharge

ROOT = Path(__file__).resolve().parents[1]
REVISION = "e5c1a9d7b3f8"
DOWN_REVISION = "d3a7e1c5b9f2"


def _migration():
    path = ROOT / "migrations" / "versions" / f"{REVISION}_appointment_charges.py"
    spec = importlib.util.spec_from_file_location("appointment_charges_migration", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def conn(tmp_path):
    engine = sa.create_engine(f"sqlite:///{tmp_path / 'charges.db'}")
    with engine.connect() as connection:
        connection.execute(sa.text("PRAGMA foreign_keys=ON"))
        connection.execute(sa.text("CREATE TABLE tenants (id CHAR(32) PRIMARY KEY)"))
        connection.execute(sa.text("CREATE TABLE appointments (id CHAR(32) PRIMARY KEY)"))
        with Operations.context(MigrationContext.configure(connection)):
            _migration().upgrade()
            yield connection
    engine.dispose()


def _insert_charge(conn, tenant_id, appointment_id, **overrides):
    values = {
        "id": uuid4().hex,
        "tenant_id": tenant_id,
        "appointment_id": appointment_id,
        "source": "agent",
    }
    values.update(overrides)
    columns = ", ".join(values)
    params = ", ".join(f":{k}" for k in values)
    conn.execute(sa.text(f"INSERT INTO appointment_charges ({columns}) VALUES ({params})"), values)


def _tenant_and_appointment(conn):
    tenant_id, appointment_id = uuid4().hex, uuid4().hex
    conn.execute(sa.text("INSERT INTO tenants (id) VALUES (:i)"), {"i": tenant_id})
    conn.execute(sa.text("INSERT INTO appointments (id) VALUES (:i)"), {"i": appointment_id})
    return tenant_id, appointment_id


def test_revision_chains_onto_the_previous_head():
    assert _migration().down_revision == DOWN_REVISION


def test_upgrade_creates_ledger_and_seeds_the_billing_state_row(conn):
    inspector = sa.inspect(conn)
    assert {"appointment_charges", "appointment_billing_state"} <= set(inspector.get_table_names())
    row = conn.execute(
        sa.text("SELECT enabled_since FROM appointment_billing_state WHERE id = 1")
    ).one()
    assert tuple(row) == (None,)
    count = conn.execute(sa.text("SELECT count(*) FROM appointment_billing_state")).scalar()
    assert count == 1
    index_names = {i["name"] for i in inspector.get_indexes("appointment_charges")}
    assert "ix_appointment_charges_pending" in index_names


def test_new_rows_default_to_pending_with_zero_attempts(conn):
    tenant_id, appointment_id = _tenant_and_appointment(conn)
    _insert_charge(conn, tenant_id, appointment_id)
    row = conn.execute(
        sa.text("SELECT status, attempts, created_at FROM appointment_charges")
    ).one()
    assert row.status == "pending"
    assert row.attempts == 0
    assert row.created_at is not None


def test_status_and_source_are_closed_sets(conn):
    tenant_id, appointment_id = _tenant_and_appointment(conn)
    with pytest.raises(IntegrityError):
        _insert_charge(conn, tenant_id, appointment_id, status="paid")
    with pytest.raises(IntegrityError):
        _insert_charge(conn, tenant_id, appointment_id, source="hub")
    for status in ("pending", "sent", "void"):
        _tenant, appt = _tenant_and_appointment(conn)
        _insert_charge(conn, tenant_id, appt, status=status)
    for source in ("agent", "flow", "code_gate", "pix_before"):
        _tenant, appt = _tenant_and_appointment(conn)
        _insert_charge(conn, tenant_id, appt, source=source)


def test_one_charge_per_appointment(conn):
    tenant_id, appointment_id = _tenant_and_appointment(conn)
    _insert_charge(conn, tenant_id, appointment_id)
    with pytest.raises(IntegrityError):
        _insert_charge(conn, tenant_id, appointment_id, source="flow")


def test_deleting_the_appointment_keeps_the_row_with_null_appointment(conn):
    tenant_id, appointment_id = _tenant_and_appointment(conn)
    _insert_charge(conn, tenant_id, appointment_id)
    conn.execute(sa.text("DELETE FROM appointments WHERE id = :i"), {"i": appointment_id})
    rows = conn.execute(sa.text("SELECT appointment_id FROM appointment_charges")).all()
    assert [tuple(r) for r in rows] == [(None,)]
    # Several orphaned rows may coexist: UNIQUE does not collide on NULL.
    _t, other = _tenant_and_appointment(conn)
    _insert_charge(conn, tenant_id, other)
    conn.execute(sa.text("DELETE FROM appointments WHERE id = :i"), {"i": other})
    assert conn.execute(sa.text("SELECT count(*) FROM appointment_charges")).scalar() == 2


def test_downgrade_drops_both_tables(conn):
    _migration().downgrade()
    assert not {"appointment_charges", "appointment_billing_state"} & set(
        sa.inspect(conn).get_table_names()
    )


def test_model_metadata_matches_the_migration_vocabulary():
    table = AppointmentCharge.__table__
    assert table.name == "appointment_charges"
    assert table.c.appointment_id.unique is True
    assert table.c.appointment_id.nullable is True
    assert table.c.status.nullable is False
    assert table.c.source.nullable is False
    assert "ix_appointment_charges_pending" in {i.name for i in table.indexes}
    assert AppointmentBillingState.__table__.name == "appointment_billing_state"
    assert "appointment_charges" in Base.metadata.tables
