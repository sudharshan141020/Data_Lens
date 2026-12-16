"""
Database interface for the upgraded DataLens architecture.

Provides the SQLAlchemy engine, session factory and declarative base that the
Phase 3 models and the Phase 4 job infrastructure build on.

The connection URL is ``DATALENS_DB_URL`` when set, or assembled from the
individual ``DATALENS_DB_*`` variables for local docker compose convenience.
The URL is read when the engine is first needed, not at import time, so tests
can point the engine at a throwaway SQLite file before creating any tables.

The assembled URL goes through SQLAlchemy's ``URL`` object rather than string
formatting: a password containing ``@``, ``:`` or ``/`` is URL-quoted, so it
still parses instead of silently becoming a different host/port.
"""

from __future__ import annotations

import os
from contextlib import contextmanager

from sqlalchemy import create_engine
from sqlalchemy.engine import URL, Engine, make_url
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker


def _default_db_url() -> str:
    """Assemble a psycopg2 URL from the individual DATALENS_DB_* variables,
    used by local docker compose. When DATALENS_DB_URL is set it wins."""
    user = os.environ.get("DATALENS_DB_USER", "datalens")
    password = os.environ.get("DATALENS_DB_PASSWORD", "datalens-local-dev")
    host = os.environ.get("DATALENS_DB_HOST", "localhost")
    port = os.environ.get("DATALENS_DB_PORT", "5432")
    name = os.environ.get("DATALENS_DB_NAME", "datalens")
    try:
        port_number = int(port)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"DATALENS_DB_PORT must be a number, got {port!r}") from exc
    return URL.create(
        "postgresql+psycopg2",
        username=user,
        password=password,
        host=host,
        port=port_number,
        database=name,
    ).render_as_string(hide_password=False)


def db_url() -> str:
    """The database URL to connect to, resolved from the environment."""
    return os.environ.get("DATALENS_DB_URL") or _default_db_url()


def redacted_db_url() -> str:
    """The database URL with its password replaced, for logs and CLI output."""
    try:
        return make_url(db_url()).render_as_string(hide_password=True)
    except Exception:  # noqa: BLE001 - logging must not fail on a bad URL
        return "<unparseable database URL>"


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
    engine_url = url or db_url()
    kwargs = {}
    if str(engine_url).startswith("sqlite"):
        # The API runs job DB work in the threadpool (and TestClient runs sync
        # handlers in one too), so a pooled SQLite connection can be handed to a
        # different thread than the one that opened it. pysqlite forbids that by
        # default; the pool already serialises use of a single connection.
        kwargs["connect_args"] = {"check_same_thread": False}
    return create_engine(engine_url, pool_pre_ping=True, echo=False, **kwargs)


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

    if url:
        # A one-off engine (migration CLI, test setup) is disposed so its
        # connection pool does not outlive the call.
        engine = make_engine(url)
        try:
            Base.metadata.create_all(bind=engine)
        finally:
            engine.dispose()
        return
    Base.metadata.create_all(bind=get_engine())


def reset_engine() -> None:
    """For tests: drop the cached engine and session factory so the next call
    picks up a new ``DATALENS_DB_URL``."""
    global _engine, _session_factory
    if _engine is not None:
        _engine.dispose()
    _engine = None
    _session_factory = None
