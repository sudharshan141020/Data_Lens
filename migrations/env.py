"""Alembic environment for DataLens.

The database URL comes from ``app.database.db_url()``, so credentials stay in
the environment and never in ``alembic.ini``. Only the redacted URL is ever
logged. ``target_metadata`` is the existing SQLAlchemy ``Base.metadata`` with
all five models imported.
"""

from __future__ import annotations

from logging.config import fileConfig

from alembic import context
from sqlalchemy import event

import app.models  # noqa: F401 - register the tables on Base.metadata
from app import storage
from app.database import Base, db_url, make_engine

# Validate process configuration consistently with the API and worker before
# opening a migration connection (database settings are also checked by
# make_engine).
storage.validate_configuration()

config = context.config

if config.config_file_name is not None:
    # Do not disable loggers that the API, worker or test runner already set up.
    fileConfig(config.config_file_name, disable_existing_loggers=False)

target_metadata = Base.metadata


def _enable_sqlite_foreign_keys(engine) -> None:
    """SQLite ignores foreign keys unless the connection enables them."""

    @event.listens_for(engine, "connect")
    def _set_sqlite_pragma(dbapi_connection, _connection_record):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()


def run_migrations_offline() -> None:
    """Emit SQL to stdout instead of connecting (``alembic upgrade --sql``)."""
    context.configure(
        url=db_url(),
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        compare_type=True,
        compare_server_default=True,
        render_as_batch=True,
    )

    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    """Connect through the app's engine factory and apply migrations."""
    url = db_url()
    engine = make_engine(url)
    try:
        if url.startswith("sqlite"):
            _enable_sqlite_foreign_keys(engine)
        with engine.connect() as connection:
            context.configure(
                connection=connection,
                target_metadata=target_metadata,
                compare_type=True,
                compare_server_default=True,
                render_as_batch=True,
            )
            with context.begin_transaction():
                context.run_migrations()
    finally:
        engine.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
