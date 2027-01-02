"""Live PostgreSQL 16 tests for job admission (F-2) and row ordering (F-4).

These tests require ``DATALENS_TEST_POSTGRES_URL`` to point at a PostgreSQL
server with a role that can create and drop databases. Missing configuration
fails the tests; it never silently skips them. Each test gets its own disposable
database named ``datalens_test_jobs_<uuid>``.
"""

from __future__ import annotations

import os
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

import pandas as pd
import psycopg2
import pytest
from psycopg2 import sql
from sqlalchemy import text
from sqlalchemy.engine import make_url

from app import client_session, database, jobs, storage
from app.database import create_all, reset_engine, session_scope
from app.models import STAGES, AnalysisJob, Dataset, JobStatus, JobType, User


def _csv_bytes(rows: int = 20) -> bytes:
    df = pd.DataFrame({
        "Order Date": pd.date_range("2024-01-01", periods=rows, freq="D").astype(str),
        "Region": ["West" if i % 2 else "East" for i in range(rows)],
        "Sales": [100 + i * 7 for i in range(rows)],
    })
    return df.to_csv(index=False).encode()


CSV = _csv_bytes()


def _connect(parsed_url):
    return psycopg2.connect(
        host=parsed_url.host or "localhost",
        port=parsed_url.port or 5432,
        user=parsed_url.username,
        password=parsed_url.password,
        dbname=parsed_url.database,
        connect_timeout=5,
    )


@pytest.fixture(scope="session")
def pg_admin_url():
    url = os.environ.get("DATALENS_TEST_POSTGRES_URL")
    if not url:
        pytest.fail(
            "DATALENS_TEST_POSTGRES_URL is required for PostgreSQL job admission "
            "tests; missing configuration must fail, not skip."
        )
    parsed = make_url(url)
    if parsed.get_backend_name() != "postgresql":
        pytest.fail(
            "DATALENS_TEST_POSTGRES_URL must use PostgreSQL, got "
            f"{parsed.get_backend_name()!r}."
        )
    try:
        connection = _connect(parsed)
    except Exception as exc:  # noqa: BLE001 - fail closed with a clear message
        pytest.fail(f"Cannot connect to PostgreSQL for job admission tests: {exc}")
    else:
        connection.close()
    return url


@pytest.fixture
def postgres_url(pg_admin_url, tmp_path, monkeypatch):
    admin_url = make_url(pg_admin_url)
    database_name = f"datalens_test_jobs_{uuid.uuid4().hex}"
    assert database_name.startswith("datalens_test_jobs_")
    assert database_name != (admin_url.database or "")
    admin_connection = _connect(admin_url)
    admin_connection.autocommit = True
    try:
        with admin_connection.cursor() as cursor:
            cursor.execute(
                sql.SQL("CREATE DATABASE {}").format(sql.Identifier(database_name))
            )
        url = admin_url.set(database=database_name).render_as_string(
            hide_password=False
        )
        monkeypatch.setenv("DATALENS_DB_URL", url)
        monkeypatch.setenv("DATALENS_DATA_DIR", str(tmp_path / "data"))
        monkeypatch.setenv("DATALENS_ANALYZE_MODE", "celery")
        reset_engine()
        create_all()
        yield url
    finally:
        reset_engine()
        try:
            with admin_connection.cursor() as cursor:
                cursor.execute(
                    sql.SQL(
                        "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                        "WHERE datname = %s AND pid <> pg_backend_pid()"
                    ),
                    (database_name,),
                )
                cursor.execute(
                    sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(
                        sql.Identifier(database_name)
                    )
                )
        finally:
            admin_connection.close()


def _data_files(tmp_path):
    return [p for p in (tmp_path / "data").rglob("*") if p.is_file()]


def _counts():
    with session_scope() as session:
        return {
            "jobs": session.query(AnalysisJob).count(),
            "datasets": session.query(Dataset).count(),
            "users": session.query(User).count(),
        }


def _new_owner() -> str:
    return client_session.owner_id_for_token(client_session.new_token())


def _failed_job(owner_id: str) -> str:
    client_session.ensure_owner(owner_id)
    job_id = str(uuid.uuid4())
    dataset_id = str(uuid.uuid4())
    uri = storage.storage_uri_for_upload("failed.csv", owner_id, job_id)
    storage.write_dataset_file(uri, CSV, len(CSV))
    with session_scope() as session:
        session.add(Dataset(
            id=dataset_id,
            owner_id=owner_id,
            name="failed.csv",
            original_filename="failed.csv",
            file_format="csv",
            storage_uri=uri,
            size_bytes=len(CSV),
        ))
        session.add(AnalysisJob(
            id=job_id,
            owner_id=owner_id,
            dataset_id=dataset_id,
            job_type=JobType.ANALYZE,
            status=JobStatus.FAILED,
            progress=0,
            current_stage=STAGES[JobStatus.FAILED],
            config={"filename": "failed.csv", "upload_uri": uri},
            error_info={"message": "The analysis failed.", "status_code": 500},
        ))
    return job_id


# ---------------------------------------------------------------------------
# race-safe global and per-owner admission
# ---------------------------------------------------------------------------
def test_postgresql_global_admission_cap_is_race_safe(postgres_url, tmp_path, monkeypatch):
    monkeypatch.setenv(jobs.MAX_OUTSTANDING_GLOBAL_ENV, "3")
    monkeypatch.setenv(jobs.MAX_OUTSTANDING_PER_OWNER_ENV, "100")
    monkeypatch.setattr(jobs, "_enqueue", lambda job_id, job_type: None)
    owners = [_new_owner() for _ in range(8)]
    barrier = threading.Barrier(8)

    def attempt(index):
        barrier.wait()
        try:
            jobs.enqueue_analysis(CSV, f"d{index}.csv", None, owners[index])
            return "accepted"
        except jobs.JobLimitExceeded:
            return "refused"

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(attempt, range(8)))

    assert results.count("accepted") == 3
    assert results.count("refused") == 5
    assert _counts() == {"jobs": 3, "datasets": 3, "users": 3}
    assert len(_data_files(tmp_path)) == 3
    accepted_owners = {owner for owner, result in zip(owners, results) if result == "accepted"}
    with session_scope() as session:
        stored_owners = {str(row.id) for row in session.query(User).all()}
        assert stored_owners == accepted_owners
        assert session.query(AnalysisJob).filter(
            AnalysisJob.status.in_(jobs.OUTSTANDING_STATUSES)
        ).count() == 3


def test_postgresql_per_owner_admission_cap_is_race_safe(postgres_url, tmp_path, monkeypatch):
    monkeypatch.setenv(jobs.MAX_OUTSTANDING_GLOBAL_ENV, "100")
    monkeypatch.setenv(jobs.MAX_OUTSTANDING_PER_OWNER_ENV, "2")
    monkeypatch.setattr(jobs, "_enqueue", lambda job_id, job_type: None)
    owner = _new_owner()
    barrier = threading.Barrier(8)

    def attempt(index):
        barrier.wait()
        try:
            jobs.enqueue_analysis(CSV, f"d{index}.csv", None, owner)
            return "accepted"
        except jobs.JobLimitExceeded:
            return "refused"

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(attempt, range(8)))

    assert results.count("accepted") == 2
    assert results.count("refused") == 6
    assert _counts() == {"jobs": 2, "datasets": 2, "users": 1}
    assert len(_data_files(tmp_path)) == 2


def test_postgresql_fresh_admissions_and_retries_share_one_cap(
    postgres_url, tmp_path, monkeypatch
):
    """A retry and a fresh upload racing for the last slot must not both win."""
    monkeypatch.setenv(jobs.MAX_OUTSTANDING_GLOBAL_ENV, "3")
    monkeypatch.setenv(jobs.MAX_OUTSTANDING_PER_OWNER_ENV, "100")
    monkeypatch.setattr(jobs, "_enqueue", lambda job_id, job_type: None)
    failed_jobs = [_failed_job(_new_owner()) for _ in range(4)]
    fresh_owners = [_new_owner() for _ in range(4)]
    barrier = threading.Barrier(8)

    def retry(job_id):
        barrier.wait()
        try:
            jobs.retry_job(job_id, jobs._get_job(job_id).owner_id)
            return ("retry", "accepted")
        except jobs.JobLimitExceeded:
            return ("retry", "refused")

    def enqueue(index):
        barrier.wait()
        try:
            jobs.enqueue_analysis(CSV, f"d{index}.csv", None, fresh_owners[index])
            return ("enqueue", "accepted")
        except jobs.JobLimitExceeded:
            return ("enqueue", "refused")

    with ThreadPoolExecutor(max_workers=8) as pool:
        futures = [pool.submit(retry, job_id) for job_id in failed_jobs]
        futures += [pool.submit(enqueue, index) for index in range(4)]
        results = [future.result() for future in futures]

    accepted = [kind for kind, outcome in results if outcome == "accepted"]
    refused = [kind for kind, outcome in results if outcome == "refused"]
    assert len(accepted) == 3
    assert len(refused) == 5
    with session_scope() as session:
        assert session.query(AnalysisJob).filter(
            AnalysisJob.status.in_(jobs.OUTSTANDING_STATUSES)
        ).count() == 3
        queued_failed = session.query(AnalysisJob).filter(
            AnalysisJob.id.in_(failed_jobs),
            AnalysisJob.status == JobStatus.QUEUED,
        ).count()
        assert queued_failed == accepted.count("retry")
        assert all(
            session.get(AnalysisJob, job_id).status == JobStatus.FAILED
            for job_id in failed_jobs
            if job_id not in {
                job.id
                for job in session.query(AnalysisJob).filter(
                    AnalysisJob.id.in_(failed_jobs),
                    AnalysisJob.status == JobStatus.QUEUED,
                ).all()
            }
        )
        # A refused fresh upload leaves no owner row.
        for owner, (kind, outcome) in zip(
            fresh_owners, [result for result in results if result[0] == "enqueue"]
        ):
            if kind == "enqueue" and outcome == "refused":
                assert session.get(User, owner) is None


def test_postgresql_retry_over_the_cap_keeps_the_job_failed(postgres_url, monkeypatch):
    monkeypatch.setenv(jobs.MAX_OUTSTANDING_GLOBAL_ENV, "1")
    monkeypatch.setenv(jobs.MAX_OUTSTANDING_PER_OWNER_ENV, "100")
    monkeypatch.setattr(jobs, "_enqueue", lambda job_id, job_type: None)
    owner = _new_owner()
    failed_id = _failed_job(owner)
    jobs.enqueue_analysis(CSV, "queued.csv", None, owner)

    with pytest.raises(jobs.JobLimitExceeded):
        jobs.retry_job(failed_id, owner)

    with session_scope() as session:
        row = session.get(AnalysisJob, failed_id)
        assert row.status == JobStatus.FAILED
        assert row.retry_count == 0
        assert session.query(AnalysisJob).filter(
            AnalysisJob.status.in_(jobs.OUTSTANDING_STATUSES)
        ).count() == 1


# ---------------------------------------------------------------------------
# H-5 and M-1 on real PostgreSQL 16
# ---------------------------------------------------------------------------
def test_postgresql_engine_applies_configured_timeouts_and_pool(postgres_url, monkeypatch):
    monkeypatch.setenv("DATALENS_DB_CONNECT_TIMEOUT_SECONDS", "4")
    monkeypatch.setenv("DATALENS_DB_POOL_SIZE", "2")
    monkeypatch.setenv("DATALENS_DB_MAX_OVERFLOW", "1")
    monkeypatch.setenv("DATALENS_DB_POOL_TIMEOUT_SECONDS", "3.5")
    monkeypatch.setenv("DATALENS_DB_POOL_RECYCLE_SECONDS", "600")
    monkeypatch.setenv("DATALENS_DB_STATEMENT_TIMEOUT_MS", "1234")
    monkeypatch.setenv("DATALENS_DB_LOCK_TIMEOUT_MS", "567")
    monkeypatch.setenv("DATALENS_DB_IDLE_IN_TRANSACTION_TIMEOUT_MS", "890")
    engine = database.make_engine(postgres_url)
    try:
        assert engine.pool.size() == 2
        assert engine.pool._max_overflow == 1
        assert engine.pool._timeout == 3.5
        assert engine.pool._recycle == 600
        with engine.connect() as connection:
            rows = dict(
                connection.execute(
                    text(
                        "SELECT name, setting FROM pg_settings WHERE name IN "
                        "('statement_timeout', "
                        "'lock_timeout', "
                        "'idle_in_transaction_session_timeout')"
                    )
                ).all()
            )
        assert rows == {
            "statement_timeout": "1234",
            "lock_timeout": "567",
            "idle_in_transaction_session_timeout": "890",
        }
    finally:
        engine.dispose()


def test_postgresql_readiness_probe_is_healthy_then_reports_outage(postgres_url, monkeypatch):
    ok, category = database.check_database_ready(timeout_seconds=2.0)
    assert (ok, category) == (True, "ok")

    monkeypatch.setenv(
        "DATALENS_DB_URL",
        "postgresql+psycopg2://datalens_ci:datalens_ci_pw@127.0.0.1:1/datalens_ci_admin",
    )
    monkeypatch.setenv("DATALENS_DB_CONNECT_TIMEOUT_SECONDS", "1")
    monkeypatch.setenv("DATALENS_DB_READY_TIMEOUT_SECONDS", "2")
    reset_engine()
    try:
        ok, category = database.check_database_ready()
        assert ok is False
        assert category in {"unavailable", "timeout", "pool_exhausted"}
    finally:
        reset_engine()


def test_postgresql_retry_resets_attempt_timestamp_for_stale_sweep(
    postgres_url, tmp_path, monkeypatch
):
    owner = _new_owner()
    job_id = _failed_job(owner)
    old = jobs._now() - timedelta(hours=3)
    with session_scope() as session:
        job = session.get(AnalysisJob, job_id)
        job.created_at = old
        job.updated_at = old
        config = dict(job.config or {})
        config[jobs.ATTEMPT_QUEUED_CONFIG_KEY] = old.isoformat()
        job.config = config
        upload_uri = config["upload_uri"]

    monkeypatch.setattr(jobs, "_enqueue", lambda job_id, job_type: None)
    monkeypatch.setattr(jobs, "_mark_published", lambda job_id: None)
    jobs.retry_job(job_id, owner)

    # The old creation and old attempt are stale, but the retry attempt is fresh.
    assert jobs.sweep_stale_jobs() == {"failed": [], "uploads_removed": 0}
    with session_scope() as session:
        job = session.get(AnalysisJob, job_id)
        assert job.status == JobStatus.QUEUED
        assert jobs._as_utc(job.created_at) == old
        assert jobs._attempt_queued_at(job) > jobs._now() - timedelta(minutes=1)
        dataset_id = job.dataset_id
    assert storage.object_exists(upload_uri)

    # Age the current attempt past the queued cutoff: now it must be swept.
    with session_scope() as session:
        job = session.get(AnalysisJob, job_id)
        config = dict(job.config or {})
        config[jobs.ATTEMPT_QUEUED_CONFIG_KEY] = (
            jobs._now() - timedelta(hours=2)
        ).isoformat()
        job.config = config
    report = jobs.sweep_stale_jobs()
    assert report["failed"] == [job_id]
    assert report["uploads_removed"] == 1
    with session_scope() as session:
        assert session.get(AnalysisJob, job_id).status == JobStatus.FAILED
        assert session.get(Dataset, dataset_id).deleted_at is not None
    assert not storage.object_exists(upload_uri)
