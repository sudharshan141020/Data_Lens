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
import threading
from contextlib import contextmanager
from dataclasses import dataclass

from sqlalchemy import create_engine, text
from sqlalchemy.engine import URL, Engine, make_url
from sqlalchemy.exc import OperationalError, TimeoutError as SATimeoutError
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker


class DatabaseConfigurationError(ValueError):
    """Database timeout or pool configuration is unusable. Safe to log."""


@dataclass(frozen=True)
class DatabaseConfig:
    connect_timeout_seconds: int = 5
    pool_size: int = 5
    max_overflow: int = 10
    pool_timeout_seconds: float = 30.0
    pool_recycle_seconds: int = 1800
    statement_timeout_ms: int = 30000
    lock_timeout_ms: int = 10000
    idle_in_transaction_timeout_ms: int = 60000
    ready_timeout_seconds: float = 2.0


_INT_SETTINGS = (
    ("DATALENS_DB_CONNECT_TIMEOUT_SECONDS", "connect_timeout_seconds", 1),
    ("DATALENS_DB_POOL_SIZE", "pool_size", 1),
    ("DATALENS_DB_MAX_OVERFLOW", "max_overflow", 0),
    ("DATALENS_DB_POOL_RECYCLE_SECONDS", "pool_recycle_seconds", 1),
    ("DATALENS_DB_STATEMENT_TIMEOUT_MS", "statement_timeout_ms", 1),
    ("DATALENS_DB_LOCK_TIMEOUT_MS", "lock_timeout_ms", 1),
    ("DATALENS_DB_IDLE_IN_TRANSACTION_TIMEOUT_MS", "idle_in_transaction_timeout_ms", 1),
)
_FLOAT_SETTINGS = (
    ("DATALENS_DB_POOL_TIMEOUT_SECONDS", "pool_timeout_seconds"),
    ("DATALENS_DB_READY_TIMEOUT_SECONDS", "ready_timeout_seconds"),
)


def _read_int(name: str, default: int, minimum: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        raise DatabaseConfigurationError(f"{name} must be an integer.") from None
    if value < minimum:
        raise DatabaseConfigurationError(
            f"{name} must be at least {minimum}."
        )
    return value


def _read_positive_float(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        raise DatabaseConfigurationError(f"{name} must be a number.") from None
    if not (value > 0 and value < float("inf")):
        raise DatabaseConfigurationError(f"{name} must be a positive number.")
    return value


def load_config() -> DatabaseConfig:
    """Read and validate every database timeout and pool setting."""
    values = {}
    for env_name, field, minimum in _INT_SETTINGS:
        default = DatabaseConfig.__dataclass_fields__[field].default
        values[field] = _read_int(env_name, default, minimum)
    for env_name, field in _FLOAT_SETTINGS:
        default = DatabaseConfig.__dataclass_fields__[field].default
        values[field] = _read_positive_float(env_name, default)
    return DatabaseConfig(**values)


def validate_configuration() -> None:
    """Fail startup on an unusable timeout or pool setting."""
    load_config()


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
    config = load_config()
    dialect = make_url(engine_url).get_backend_name()
    kwargs = {}
    if dialect == "sqlite":
        # The API runs job DB work in the threadpool (and TestClient runs sync
        # handlers in one too), so a pooled SQLite connection can be handed to a
        # different thread than the one that opened it. pysqlite forbids that by
        # default; the pool already serialises use of a single connection.
        # PostgreSQL-only pool and server timeout options are not applied here.
        kwargs["connect_args"] = {
            "check_same_thread": False,
            "timeout": config.connect_timeout_seconds,
        }
        return create_engine(engine_url, pool_pre_ping=True, echo=False, **kwargs)
    kwargs.update(
        pool_size=config.pool_size,
        max_overflow=config.max_overflow,
        pool_timeout=config.pool_timeout_seconds,
        pool_recycle=config.pool_recycle_seconds,
    )
    if dialect == "postgresql":
        # psycopg2 accepts connect_timeout in whole seconds and server-side
        # timeouts through its startup options. These bound connection waits,
        # runaway statements, lock waits and abandoned open transactions.
        kwargs["connect_args"] = {
            "connect_timeout": config.connect_timeout_seconds,
            "options": (
                f"-c statement_timeout={config.statement_timeout_ms} "
                f"-c lock_timeout={config.lock_timeout_ms} "
                f"-c idle_in_transaction_session_timeout="
                f"{config.idle_in_transaction_timeout_ms}"
            ),
        }
    return create_engine(engine_url, pool_pre_ping=True, echo=False, **kwargs)


def _is_timeout_error(exc: BaseException) -> bool:
    text_value = str(getattr(exc, "orig", exc)).lower()
    return "timeout" in text_value or "timed out" in text_value


def check_database_ready(timeout_seconds: float | None = None) -> tuple[bool, str]:
    """Bounded read-only readiness probe using ``SELECT 1``.

    Returns ``(ready, category)`` with a fixed safe category. The probe runs
    in a daemon thread so an exhausted pool, a slow connection or a stalled
    server cannot block the readiness request past the configured timeout.
    Exception text, connection strings and credentials are never returned or
    logged. No transaction is modified and no automatic retry is performed.
    """
    try:
        config = load_config()
    except DatabaseConfigurationError:
        return False, "configuration"
    timeout = config.ready_timeout_seconds if timeout_seconds is None else timeout_seconds
    outcome: dict[str, str] = {}
    done = threading.Event()

    def probe() -> None:
        try:
            with get_engine().connect() as connection:
                connection.execute(text("SELECT 1")).scalar_one()
            outcome["category"] = "ok"
        except SATimeoutError:
            outcome["category"] = "pool_exhausted"
        except OperationalError as exc:
            outcome["category"] = "timeout" if _is_timeout_error(exc) else "unavailable"
        except DatabaseConfigurationError:
            outcome["category"] = "configuration"
        except Exception:  # noqa: BLE001 - translated to a fixed category
            outcome["category"] = "unavailable"
        finally:
            done.set()

    thread = threading.Thread(target=probe, name="datalens-db-readiness", daemon=True)
    thread.start()
    if not done.wait(timeout):
        return False, "timeout"
    category = outcome.get("category", "unavailable")
    return category == "ok", category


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
