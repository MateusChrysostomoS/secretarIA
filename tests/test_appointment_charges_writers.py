"""TASK-115 Plano 3: structural guard - only the four secretary paths write a charge (D4).

Staff-created appointments and blocks never get a ledger row. Same spirit as
tests/test_workers_layering.py: a source scan that fails the day a fifth writer appears.
"""

from __future__ import annotations

import ast
from pathlib import Path

import secretaria

SRC = Path(secretaria.__file__).parent

# The only modules allowed to CALL record_pending_charge (paths relative to src/secretaria).
BOT_PATHS = {
    "ai/tools.py",
    "workers/shared/flow_runner.py",
    "workers/shared/booking_hold.py",
    "services/booking_promotion.py",
}
STAFF_WRITERS = (
    "api/hub/calendar.py",
    "services/staff_consultation.py",
    "services/clinic_blocks.py",
)


def _calls_record_pending_charge(path: Path) -> bool:
    """True when the file CALLS `record_pending_charge(...)` (the definition does not count)."""
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Call):
            func = node.func
            name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", None)
            if name == "record_pending_charge":
                return True
    return False


def test_only_the_four_bot_paths_record_charges() -> None:
    callers = {
        path.relative_to(SRC).as_posix()
        for path in SRC.rglob("*.py")
        if _calls_record_pending_charge(path)
    }
    assert callers == BOT_PATHS


def test_the_scan_sees_a_fifth_caller(tmp_path: Path) -> None:
    """Not tautological: the detector flags a call and ignores the definition."""
    caller = tmp_path / "rogue.py"
    caller.write_text(
        "from secretaria.services import appointment_charges\n"
        "async def f(s, a):\n"
        "    await appointment_charges.record_pending_charge(s, a, source='flow')\n",
        encoding="utf-8",
    )
    definition = tmp_path / "defn.py"
    definition.write_text(
        "async def record_pending_charge(session, appointment, *, source):\n    return None\n",
        encoding="utf-8",
    )
    assert _calls_record_pending_charge(caller)
    assert not _calls_record_pending_charge(definition)


def test_staff_writers_never_touch_the_ledger() -> None:
    for relative in STAFF_WRITERS:
        path = SRC / relative
        assert path.is_file(), f"{relative} moved - update the guard"
        assert "appointment_charges" not in path.read_text(encoding="utf-8"), relative


# The only modules allowed to REFERENCE the ledger model (paths relative to src/secretaria).
LEDGER_MODEL_MODULES = {
    "models/appointment_charge.py",
    "models/__init__.py",
    "services/appointment_charges.py",
}


def _references_appointment_charge(path: Path) -> bool:
    """True when the file defines or mentions the `AppointmentCharge` model (name, attr, import)."""
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.ClassDef) and node.name == "AppointmentCharge":
            return True
        if isinstance(node, ast.Name) and node.id == "AppointmentCharge":
            return True
        if isinstance(node, ast.Attribute) and node.attr == "AppointmentCharge":
            return True
        if isinstance(node, ast.ImportFrom) and any(
            alias.name == "AppointmentCharge" for alias in node.names
        ):
            return True
    return False


def test_only_the_ledger_service_references_the_model() -> None:
    """Nobody builds or queries a charge row except the ledger service (and the model files)."""
    referrers = {
        path.relative_to(SRC).as_posix()
        for path in SRC.rglob("*.py")
        if _references_appointment_charge(path)
    }
    assert referrers == LEDGER_MODEL_MODULES


def test_the_model_scan_sees_a_rogue_constructor_and_an_aliased_import(tmp_path: Path) -> None:
    """Not tautological: a direct constructor call and an aliased import are both flagged."""
    direct = tmp_path / "rogue_direct.py"
    direct.write_text(
        "from secretaria.models import AppointmentCharge\n"
        "def f(a):\n"
        "    return AppointmentCharge(appointment_id=a)\n",
        encoding="utf-8",
    )
    aliased = tmp_path / "rogue_alias.py"
    aliased.write_text(
        "from secretaria.models.appointment_charge import AppointmentCharge as Charge\n",
        encoding="utf-8",
    )
    attribute = tmp_path / "rogue_attr.py"
    attribute.write_text(
        "from secretaria import models\n"
        "def f(a):\n"
        "    return models.AppointmentCharge(appointment_id=a)\n",
        encoding="utf-8",
    )
    clean = tmp_path / "clean.py"
    clean.write_text("def f():\n    return 1\n", encoding="utf-8")
    assert _references_appointment_charge(direct)
    assert _references_appointment_charge(aliased)
    assert _references_appointment_charge(attribute)
    assert not _references_appointment_charge(clean)
