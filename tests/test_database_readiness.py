"""H-5: database connection controls and dependency-aware readiness.

Covers configuration validation, dialect-specific engine options, bounded
readiness checks and mode-aware `/api/health/ready` behavior. The real
PostgreSQL checks live in tests/test_jobs_postgres.py (run in CI with a live
PostgreSQL 16 service).
"""

from __future__ import annotations

import logging
import time

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.exc import OperationalError, TimeoutError as SATimeoutError

from app import database, jobs, main as main_module, share_store, storage
from app.database import DatabaseConfigurationError, create_all, reset_engine
from app.main import app


@pytest.fixture(autouse=True)
def clean_database_env(monkeypatch, tmp_path):
    monkeypatch.setenv("DATALENS_DB_URL", f"sqlite:///{tmp_path / 'db.sqlite'}")
    for name in (
        "DATALENS_DB_CONNECT_TIMEOUT_SECONDS",
        "DATALENS_DB_POOL_SIZE",
        "DATALENS_DB_MAX_OVERFLOW",
        "DATALENS_DB_POOL_TIMEOUT_SECONDS",
        "DATALENS_DB_POOL_RECYCLE_SECONDS",
        "DATALENS_DB_STATEMENT_TIMEOUT_MS",
        "DATALENS_DB_LOCK_TIMEOUT_MS",
        "DATALENS_DB_IDLE_IN_TRANSACTION_TIMEOUT_MS",
        "DATALENS_DB_READY_TIMEOUT_SECONDS",
        jobs.MODE_ENV,
        share_store.STORE_ENV,
        storage.BUCKET_ENV,
        storage.ENDPOINT_ENV,
        "DATALENS_REDIS_URL",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("DATALENS_DATA_DIR", str(tmp_path / "data"))
    reset_engine()
    yield tmp_path
    reset_engine()


def _make_ready(tmp_path, *, mkdir_storage: bool = True):
    if mkdir_storage:
        data_dir = tmp_path / "data"
        data_dir.mkdir(exist_ok=True)


def _capture_engine_kwargs(monkeypatch):
    captured: dict = {}

    def fake_create_engine(url, **kwargs):
        captured["url"] = url
        captured["kwargs"] = kwargs
        return object()

    monkeypatch.setattr(database, "create_engine", fake_create_engine)
    return captured


def test_default_configuration_is_conservative():
    config = database.load_config()
    assert config.connect_timeout_seconds == 5
    assert config.pool_size == 5
    assert config.max_overflow == 10
    assert config.pool_timeout_seconds == 30.0
    assert config.pool_recycle_seconds == 1800
    assert config.statement_timeout_ms == 30000
    assert config.lock_timeout_ms == 10000
    assert config.idle_in_transaction_timeout_ms == 60000
    assert config.ready_timeout_seconds == 2.0


@pytest.mark.parametrize(
    "name,value",
    [
        ("DATALENS_DB_CONNECT_TIMEOUT_SECONDS", "0"),
        ("DATALENS_DB_CONNECT_TIMEOUT_SECONDS", "abc"),
        ("DATALENS_DB_POOL_SIZE", "0"),
        ("DATALENS_DB_MAX_OVERFLOW", "-1"),
        ("DATALENS_DB_POOL_TIMEOUT_SECONDS", "0"),
        ("DATALENS_DB_POOL_TIMEOUT_SECONDS", "nan"),
        ("DATALENS_DB_POOL_RECYCLE_SECONDS", "0"),
        ("DATALENS_DB_STATEMENT_TIMEOUT_MS", "-5"),
        ("DATALENS_DB_LOCK_TIMEOUT_MS", "nope"),
        ("DATALENS_DB_IDLE_IN_TRANSACTION_TIMEOUT_MS", "0"),
        ("DATALENS_DB_READY_TIMEOUT_SECONDS", "inf"),
    ],
)
def test_invalid_database_settings_fail_validation(monkeypatch, name, value):
    monkeypatch.setenv(name, value)
    with pytest.raises(DatabaseConfigurationError) as excinfo:
        database.validate_configuration()
    assert name in str(excinfo.value)
    assert value not in str(excinfo.value) or value == "nan"


def test_postgresql_engine_receives_timeouts_pool_and_connect_options(monkeypatch):
    captured = _capture_engine_kwargs(monkeypatch)
    monkeypatch.setenv("DATALENS_DB_CONNECT_TIMEOUT_SECONDS", "7")
    monkeypatch.setenv("DATALENS_DB_POOL_SIZE", "3")
    monkeypatch.setenv("DATALENS_DB_MAX_OVERFLOW", "2")
    monkeypatch.setenv("DATALENS_DB_POOL_TIMEOUT_SECONDS", "4.5")
    monkeypatch.setenv("DATALENS_DB_POOL_RECYCLE_SECONDS", "900")
    monkeypatch.setenv("DATALENS_DB_STATEMENT_TIMEOUT_MS", "1234")
    monkeypatch.setenv("DATALENS_DB_LOCK_TIMEOUT_MS", "567")
    monkeypatch.setenv("DATALENS_DB_IDLE_IN_TRANSACTION_TIMEOUT_MS", "890")

    database.make_engine("postgresql+psycopg2://user:pw@db.example:5432/datalens")

    kwargs = captured["kwargs"]
    assert kwargs["pool_size"] == 3
    assert kwargs["max_overflow"] == 2
    assert kwargs["pool_timeout"] == 4.5
    assert kwargs["pool_recycle"] == 900
    assert kwargs["connect_args"]["connect_timeout"] == 7
    options = kwargs["connect_args"]["options"]
    assert "statement_timeout=1234" in options
    assert "lock_timeout=567" in options
    assert "idle_in_transaction_session_timeout=890" in options


def test_sqlite_engine_keeps_sqlite_options_and_gets_no_postgres_only_options(monkeypatch):
    captured = _capture_engine_kwargs(monkeypatch)
    monkeypatch.setenv("DATALENS_DB_CONNECT_TIMEOUT_SECONDS", "4")

    database.make_engine("sqlite:///tmp/example.db")

    kwargs = captured["kwargs"]
    assert kwargs["connect_args"] == {"check_same_thread": False, "timeout": 4}
    for key in ("pool_size", "max_overflow", "pool_timeout", "pool_recycle"):
        assert key not in kwargs
    assert "options" not in kwargs["connect_args"]


def test_sqlite_compatibility_is_preserved(tmp_path, clean_database_env):
    create_all()
    ok, category = database.check_database_ready()
    assert (ok, category) == (True, "ok")


def test_database_ready_timeout_is_bounded(monkeypatch):
    class SlowEngine:
        def connect(self):
            time.sleep(0.3)
            raise AssertionError("must not be reached before the timeout")

    monkeypatch.setattr(database, "get_engine", lambda: SlowEngine())
    started = time.monotonic()
    ok, category = database.check_database_ready(timeout_seconds=0.05)
    elapsed = time.monotonic() - started
    assert (ok, category) == (False, "timeout")
    assert elapsed < 0.25


def test_pool_exhaustion_is_reported_as_a_safe_category(monkeypatch):
    class ExhaustedEngine:
        def connect(self):
            raise SATimeoutError("QueuePool limit reached for postgresql://secret@db")

    monkeypatch.setattr(database, "get_engine", lambda: ExhaustedEngine())
    ok, category = database.check_database_ready(timeout_seconds=0.5)
    assert (ok, category) == (False, "pool_exhausted")


def test_unavailable_database_is_reported_without_leaking_details(monkeypatch, caplog):
    monkeypatch.setenv(
        "DATALENS_DB_URL",
        "postgresql+psycopg2://user:topsecret@127.0.0.1:1/datalens",
    )
    monkeypatch.setenv("DATALENS_DB_CONNECT_TIMEOUT_SECONDS", "1")
    monkeypatch.setenv("DATALENS_DB_READY_TIMEOUT_SECONDS", "0.5")
    reset_engine()

    with caplog.at_level(logging.DEBUG):
        ok, category = database.check_database_ready()
    assert ok is False
    assert category in {"unavailable", "timeout", "pool_exhausted"}
    text = caplog.text
    assert "topsecret" not in text
    assert "127.0.0.1" not in text


def test_inline_memory_readiness_does_not_require_optional_dependencies(monkeypatch):
    monkeypatch.setenv("DATALENS_DB_URL", "postgresql+psycopg2://bad:secret@127.0.0.1:1/none")
    monkeypatch.setenv("DATALENS_REDIS_URL", "redis://127.0.0.1:1/0")
    client = TestClient(app)

    ready = client.get("/api/health/ready")
    assert ready.status_code == 200
    body = ready.json()
    assert body["status"] == "ready"
    assert body["database"] == {
        "required": False,
        "status": "not_required",
        "error_category": None,
    }
    assert body["storage"] == {
        "required": False,
        "status": "not_required",
        "error_category": None,
    }
    assert body["broker"] == {
        "required": False,
        "status": "not_required",
        "error_category": None,
    }
    assert body["limiter"]["backend"] == "memory"
    assert "secret" not in ready.text
    assert "127.0.0.1" not in ready.text


def test_database_backed_readiness_is_healthy_then_recovers_after_outage(clean_database_env, monkeypatch):
    tmp_path = clean_database_env
    _make_ready(tmp_path)
    create_all()
    monkeypatch.setenv(share_store.STORE_ENV, share_store.DATABASE)
    client = TestClient(app)

    healthy = client.get("/api/health/ready")
    assert healthy.status_code == 200, healthy.text
    body = healthy.json()
    assert body["status"] == "ready"
    assert body["database"] == {
        "required": True,
        "status": "ok",
        "error_category": None,
    }
    assert body["storage"]["status"] == "ok"
    assert body["broker"]["status"] == "not_required"

    good_url = f"sqlite:///{tmp_path / 'db.sqlite'}"
    monkeypatch.setenv("DATALENS_DB_URL", f"sqlite:///{tmp_path / 'missing' / 'db.sqlite'}")
    reset_engine()

    outage = client.get("/api/health/ready")
    assert outage.status_code == 503
    outage_body = outage.json()
    assert outage_body["status"] == "not_ready"
    assert outage_body["database"]["required"] is True
    assert outage_body["database"]["status"] == "unavailable"
    assert outage_body["database"]["error_category"] in {"unavailable", "timeout"}
    assert client.get("/api/health").status_code == 200
    assert str(tmp_path) not in outage.text
    assert "sqlite" not in outage.text.lower()

    monkeypatch.setenv("DATALENS_DB_URL", good_url)
    reset_engine()
    recovered = client.get("/api/health/ready")
    assert recovered.status_code == 200
    assert recovered.json()["database"]["status"] == "ok"


def test_required_storage_unavailable_returns_503_and_liveness_stays_healthy(clean_database_env, monkeypatch):
    tmp_path = clean_database_env
    create_all()
    monkeypatch.setenv(share_store.STORE_ENV, share_store.DATABASE)
    # The local data directory does not exist, so required storage is down.
    client = TestClient(app)

    ready = client.get("/api/health/ready")
    assert ready.status_code == 503
    body = ready.json()
    assert body["status"] == "not_ready"
    assert body["database"]["status"] == "ok"
    assert body["storage"] == {
        "required": True,
        "status": "unavailable",
        "error_category": "unavailable",
    }
    assert client.get("/api/health").status_code == 200


def test_configured_s3_storage_is_required_even_in_inline_mode(clean_database_env, monkeypatch):
    monkeypatch.setenv(storage.BUCKET_ENV, "s3://user:storage-secret@datalens-bucket")
    client = TestClient(app)
    ready = client.get("/api/health/ready")
    assert ready.status_code == 503
    body = ready.json()
    assert body["storage"]["required"] is True
    assert body["storage"]["error_category"] == "configuration"
    assert "storage-secret" not in ready.text
    assert "datalens-bucket" not in ready.text
    assert "s3://" not in ready.text
    assert client.get("/api/health").status_code == 200


def test_broker_is_required_only_in_celery_mode_and_outage_is_safe(clean_database_env, monkeypatch):
    tmp_path = clean_database_env
    _make_ready(tmp_path)
    create_all()
    monkeypatch.setenv(jobs.MODE_ENV, jobs.CELERY)
    monkeypatch.setenv("DATALENS_REDIS_URL", "redis://:broker-secret@127.0.0.1:1/0")
    client = TestClient(app)

    ready = client.get("/api/health/ready")
    assert ready.status_code == 503
    body = ready.json()
    assert body["status"] == "not_ready"
    assert body["database"]["status"] == "ok"
    assert body["storage"]["status"] == "ok"
    assert body["broker"]["required"] is True
    assert body["broker"]["status"] == "unavailable"
    assert body["broker"]["error_category"] in {"unavailable", "timeout"}
    assert "broker-secret" not in ready.text
    assert "127.0.0.1" not in ready.text
    assert client.get("/api/health").status_code == 200

    # With a healthy broker probe, the same mode becomes ready.
    monkeypatch.setattr(main_module, "_check_broker_ready", lambda: (True, "ok"))
    recovered = client.get("/api/health/ready")
    assert recovered.status_code == 200
    assert recovered.json()["broker"]["status"] == "ok"
