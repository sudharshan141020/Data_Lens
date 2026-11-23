"""
Database interface for the upgraded DataLens architecture.

Provides the SQLAlchemy engine, session factory and declarative base that the
Phase 3 models and the Phase 4 job infrastructure build on.

The connection URL is ``DATALENS_DB_URL`` when set, or assembled from the
individual ``DATALENS_DB_*`` variables for local docker compose convenience.
The URL is read when the engine is first needed, not at import time, so tests
can point the engine at a throwaway SQLite file before creating any tables.
"""

from __future__ import annotations

import os
from contextlib import contextmanager

from sqlalchemy import create_engine
from sqlalchemy.engine import Engine
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker


def _default_db_url() -> str:
    """Assemble a psycopg2 URL from the individual DATALENS_DB_* variables,
    used by local docker compose. When DATALENS_DB_URL is set it wins."""
    user = os.environ.get("DATALENS_DB_USER", "datalens")
    password = os.environ.get("DATALENS_DB_PASSWORD", "datalens-local-dev")
    host = os.environ.get("DATALENS_DB_HOST", "localhost")
    port = os.environ.get("DATALENS_DB_PORT", "5432")
    name = os.environ.get("DATALENS_DB_NAME", "datalens")
    return f"postgresql+psycopg2://{user}:{password}@{host}:{port}/{name}"


def db_url() -> str:
    """The database URL to connect to, resolved from the environment."""
    return os.environ.get("DATALENS_DB_URL") or _default_db_url()


class Base(DeclarativeBase):
    """Declarative base for all DataLens models."""


# Module-level engine and session factory, created lazily so tests (and tools
# like the migration runner) can set the URL before the first connection.
_engine: Engine | None = None
_session_factory: sessionmaker[Session] | None = None


def make_engine(url: str | None = None) -> Engine:
    # psycopg2 is the sync driver used by the API for simplicity in this phase;
    # the worker can share it. An async driver (asyncpg) can be swapped in when
    # the API needs async DB access without changing the rest of the interface.
    return create_engine(url or db_url(), pool_pre_ping=True, echo=False)


def get_engine() -> Engine:
    global _engine
    if _engine is None:
        _engine = make_engine()
    return _engine


def get_session_factory() -> sessionmaker[Session]:
    global _session_factory
    if _session_factory is None:
        _session_factory = sessionmaker(bind=get_engine(), expire_on_commit=False)
    return _session_factory


def SessionLocal() -> Session:
    """A new session bound to the current engine."""
    return get_session_factory()()


@contextmanager
def session_scope():
    """A session that commits on success and rolls back on error."""
    session = SessionLocal()
    try:
        yield session
        session.commit()
    except BaseException:
        session.rollback()
        raise
    finally:
        session.close()


def get_session():
    """Dependency-style session generator for FastAPI ``Depends``."""
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()


def create_all(url: str | None = None) -> None:
    """Create every table the models define. Idempotent."""
    import app.models  # noqa: F401  — importing the models registers them on Base.metadata

    Base.metadata.create_all(bind=make_engine(url) if url else get_engine())


def reset_engine() -> None:
    """For tests: drop the cached engine and session factory so the next call
    picks up a new ``DATALENS_DB_URL``."""
    global _engine, _session_factory
    if _engine is not None:
        _engine.dispose()
    _engine = None
    _session_factory = None
