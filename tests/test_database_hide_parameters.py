"""TASK-105: a failed INSERT/UPDATE must not carry its bound values into the error text.

A SQLAlchemy error raised while executing a statement renders "[parameters: (...)]" -
attendee names, e-mails, phones - unless the engine is built with
`hide_parameters=True`. The arq worker logs a failed job with its traceback
(`exc_info`, plain text: structlog `format_exc_info` / stdlib `formatException`), and
`core/logging.py` redacts the message, never the exception text. So the engine option is
the only thing standing between a constraint violation and personal data in the log.

The test loads the real `secretaria/core/database.py` against an in-memory SQLite URL, so
it exercises the exact engine options production builds.
"""

import importlib.util
import traceback
from types import ModuleType

import pytest
import sqlalchemy as sa
from sqlalchemy.exc import IntegrityError

import secretaria.config as config_module
import secretaria.core.database as production_database

ATTENDEE_NAME = "Paciente Marcador TASK-105"


def _database_module_on_sqlite(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    """Execute `core/database.py` again, unchanged, with DATABASE_URL pointed at SQLite."""
    settings = config_module.get_settings().model_copy(
        update={"DATABASE_URL": "sqlite+aiosqlite://"}
    )
    monkeypatch.setattr(config_module, "get_settings", lambda: settings)
    spec = importlib.util.spec_from_file_location(
        "_task105_database_probe", production_database.__file__
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


async def test_failed_insert_error_does_not_carry_bound_values(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    probe = _database_module_on_sqlite(monkeypatch)
    insert = sa.text("INSERT INTO attendees (id, attendee_name) VALUES (1, :attendee_name)")
    try:
        async with probe.engine.connect() as conn:
            await conn.execute(
                sa.text("CREATE TABLE attendees (id INTEGER PRIMARY KEY, attendee_name TEXT)")
            )
            await conn.execute(insert, {"attendee_name": ATTENDEE_NAME})
            with pytest.raises(IntegrityError) as caught:
                await conn.execute(insert, {"attendee_name": ATTENDEE_NAME})
    finally:
        await probe.engine.dispose()

    logged = "".join(traceback.format_exception(caught.value))
    # The statement itself stays in the error, so the failure is still diagnosable...
    assert "INSERT INTO attendees" in logged
    # ...but the values bound to it never reach the text a log line would carry.
    assert ATTENDEE_NAME not in logged
