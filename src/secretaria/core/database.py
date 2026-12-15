"""Async SQLAlchemy 2.0 engine, session factory and declarative Base."""

from collections.abc import AsyncGenerator

from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import DeclarativeBase

from secretaria.config import get_settings


class Base(DeclarativeBase):
    """Declarative base shared by every ORM model."""


_settings = get_settings()

# Creating the engine does NOT open a connection - it is lazy/pooled.
engine = create_async_engine(
    _settings.DATABASE_URL,
    echo=False,
    pool_pre_ping=True,
    # LGPD: a failed statement's error text would otherwise carry its bound values
    # (names, e-mails, phones) into worker tracebacks and logs (TASK-105).
    hide_parameters=True,
)

async_session_factory = async_sessionmaker(
    engine,
    class_=AsyncSession,
    expire_on_commit=False,
)


async def get_session() -> AsyncGenerator[AsyncSession, None]:
    """FastAPI dependency that yields a database session."""
    async with async_session_factory() as session:
        yield session


def session_factory_of(session: AsyncSession) -> async_sessionmaker[AsyncSession]:
    """Sessions on the SAME database as `session`, for work that outlives its request (TASK-125).

    A request's own session is closed only after its answer AND its background tasks are done, and
    committing or reading through it is not the job's to do, so a job that runs after the answer
    (`BackgroundTasks`) opens sessions of its own. Deriving them from the request's session keeps
    that job on whatever database the request used."""
    if session.bind is None:
        return async_session_factory
    return async_sessionmaker(session.bind, class_=AsyncSession, expire_on_commit=False)
