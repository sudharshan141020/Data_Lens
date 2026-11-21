"""
Database interface for the upgraded DataLens architecture.

Provides the SQLAlchemy engine, async session factory and declarative base that
the Phase 3 models and Phase 4 job infrastructure build on. Right now this is the
smallest possible real interface to PostgreSQL — the models themselves are added
with the migrations in Phase 3.

The connection URL is read from DATALENS_DB_URL, or assembled from the
individual DATALENS_DB_* variables for local docker compose convenience.
"""

from __future__ import annotations

import os

from sqlalchemy import create_engine
from sqlalchemy.orm import DeclarativeBase, sessionmaker

def _default_db_url() -> str:
    """Assemble a psycopg2 URL from the individual DATALENS_DB_* variables,
    used by local docker compose. When DATALENS_DB_URL is set it wins."""
    user = os.environ.get("DATALENS_DB_USER", "datalens")
    password = os.environ.get("DATALENS_DB_PASSWORD", "datalens-local-dev")
    host = os.environ.get("DATALENS_DB_HOST", "localhost")
    port = os.environ.get("DATALENS_DB_PORT", "5432")
    name = os.environ.get("DATALENS_DB_NAME", "datalens")
    return f"postgresql+psycopg2://{user}:{password}@{host}:{port}/{name}"


DATALENS_DB_URL = os.environ.get("DATALENS_DB_URL") or _default_db_url()



def make_engine(url: str | None = None):
    # psycopg2 is the sync driver used by the API for simplicity in this phase;
    # the worker can share it. An async driver (asyncpg) can be swapped in when
    # the API needs async DB access without changing the rest of the interface.
    return create_engine(url or DATALENS_DB_URL, pool_pre_ping=True, echo=False)


engine = make_engine()
# Lazy session factory so the URL can be reconfigured by tests before first use.
_session_factory: sessionmaker | None = None


def SessionLocal() -> sessionmaker:
    global _session_factory
    if _session_factory is None:
        _session_factory = sessionmaker(bind=engine)
    return _session_factory()


Base: DeclarativeBase = DeclarativeBase()


def get_session():
    """Dependency-style session generator for the API (used by FastAPI
    ``Depends`` once the models exist)."""
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()
