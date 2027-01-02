"""F-4 write ordering and F-2 job admission cap (SQLite tests).

Rows commit first, then each object is written, then the task is published.
A refused upload or retry (admission cap, storage failure, broker failure)
leaves no job row, dataset row, object, cookie or newly created owner row.
"""
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor

import pandas as pd
import pytest
from fastapi.testclient import TestClient

from app import client_session, jobs, storage
from app.database import create_all, reset_engine, session_scope
from app.main import app
from app.models import STAGES, AnalysisJob, Dataset, JobStatus, JobType, User


def _csv_bytes(rows: int = 20) -> bytes:
    df = pd.DataFrame({
        "Order Date": pd.date_range("2024-01-01", periods=rows, freq="D").astype(str),
        "Region": ["West" if i % 2 else "East" for i in range(rows)],
        "Sales": [100 + i * 7 for i in range(rows)],
    })
    return df.to_csv(index=False).encode()


CSV = _csv_bytes()


@pytest.fixture
def queued(tmp_path, monkeypatch):
    monkeypatch.setenv("DATALENS_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("DATALENS_DB_URL", f"sqlite:///{tmp_path / 'admission.db'}")
    monkeypatch.setenv(jobs.MODE_ENV, jobs.CELERY)
    reset_engine()
    create_all()
    yield tmp_path
    reset_engine()


def _post(client, name="d.csv", data=None):
    return client.post(
        "/api/analyze",
        files={"file": (name, data if data is not None else CSV, "text/csv")},
    )


def _data_files(tmp_path):
    return [p for p in (tmp_path / "data").rglob("*") if p.is_file()]


def _counts():
    with session_scope() as session:
        return {
            "jobs": session.query(AnalysisJob).count(),
            "datasets": session.query(Dataset).count(),
            "users": session.query(User).count(),
        }


def _session_client():
    token = client_session.new_token()
    owner_id = client_session.owner_id_for_token(token)
    client_session.ensure_owner(owner_id)
    client = TestClient(app)
    client.cookies.set(client_session.COOKIE_NAME, token)
    return client, owner_id


def _failed_job(owner_id):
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
    return job_id, uri, dataset_id


# ---------------------------------------------------------------------------
# F-4: rows -> object -> publish
# ---------------------------------------------------------------------------
def test_rows_commit_before_the_object_and_publish_comes_last(queued, monkeypatch):
    from app.worker import app as celery_app

    celery_app.conf.task_always_eager = True
    celery_app.conf.task_eager_propagates = False
    original_write = storage.write_dataset_file
    original_enqueue = jobs._enqueue
    seen = {}

    def spy_write(uri, source, size):
        with session_scope() as session:
            seen["rows_during_write"] = (
                session.query(AnalysisJob).count(),
                session.query(Dataset).count(),
            )
            seen["status_during_write"] = session.query(AnalysisJob).one().status
        seen["object_before_write"] = storage.object_exists(uri)
        return original_write(uri, source, size)

    def spy_enqueue(job_id, job_type):
        with session_scope() as session:
            job = session.get(AnalysisJob, job_id)
            seen["status_at_publish"] = job.status
            seen["uri_at_publish"] = job.config["upload_uri"]
        seen["object_at_publish"] = storage.object_exists(seen["uri_at_publish"])
        return original_enqueue(job_id, job_type)

    monkeypatch.setattr(storage, "write_dataset_file", spy_write)
    monkeypatch.setattr(jobs, "_enqueue", spy_enqueue)

    resp = _post(TestClient(app))
    celery_app.conf.task_always_eager = False

    assert resp.status_code == 202
    assert seen["rows_during_write"] == (1, 1)
    assert seen["status_during_write"] == JobStatus.QUEUED
    assert seen["object_before_write"] is False
    assert seen["status_at_publish"] == JobStatus.QUEUED
    assert seen["object_at_publish"] is True


def test_all_job_types_use_the_same_order(queued, monkeypatch):
    monkeypatch.setattr(jobs, "_enqueue", lambda job_id, job_type: None)
    order = []
    original_write = storage.write_dataset_file
    original_write_object = storage.write_object

    def spy_write(uri, source, size):
        # The job row is already committed when the first object write starts.
        with session_scope() as session:
            assert session.query(AnalysisJob).count() >= 1
        order.append("object")
        return original_write(uri, source, size)

    def spy_write_object(uri, data, content_type="application/octet-stream"):
        with session_scope() as session:
            assert session.query(AnalysisJob).count() >= 1
        order.append("object")
        return original_write_object(uri, data, content_type)

    monkeypatch.setattr(storage, "write_dataset_file", spy_write)
    monkeypatch.setattr(storage, "write_object", spy_write_object)
    monkeypatch.setattr(jobs, "_publish", lambda *args, **kwargs: (order.append("publish") or args[0]))

    client = TestClient(app)
    assert _post(client).status_code == 202
    assert client.post("/api/export/html", json={"file_name": "d.csv", "v2": {"a": 1}}).status_code == 202
    assert order == ["object", "publish", "object", "publish"]


# ---------------------------------------------------------------------------
# F-2: admission caps
# ---------------------------------------------------------------------------
def test_per_owner_cap_counts_queued_jobs(queued, monkeypatch):
    monkeypatch.setenv(jobs.MAX_OUTSTANDING_PER_OWNER_ENV, "1")
    monkeypatch.setenv(jobs.MAX_OUTSTANDING_GLOBAL_ENV, "100")
    monkeypatch.setattr(jobs, "_enqueue", lambda job_id, job_type: None)

    first = TestClient(app)
    second = TestClient(app)
    assert _post(first).status_code == 202
    refused = _post(first)
    assert refused.status_code == 429
    assert int(refused.headers["retry-after"]) >= 1
    assert "Too many jobs" in refused.json()["detail"]
    assert _post(second).status_code == 202        # another owner has its own budget
    assert _counts() == {"jobs": 2, "datasets": 2, "users": 2}
    assert len(_data_files(queued)) == 2


def test_global_cap_refuses_without_leaving_any_row_object_cookie_or_owner(queued, monkeypatch):
    monkeypatch.setenv(jobs.MAX_OUTSTANDING_PER_OWNER_ENV, "5")
    monkeypatch.setenv(jobs.MAX_OUTSTANDING_GLOBAL_ENV, "2")
    monkeypatch.setattr(jobs, "_enqueue", lambda job_id, job_type: None)

    accepted = [TestClient(app), TestClient(app)]
    for client in accepted:
        assert _post(client).status_code == 202

    refused_client = TestClient(app)
    refused = _post(refused_client)
    assert refused.status_code == 429
    assert int(refused.headers["retry-after"]) >= 1
    assert "set-cookie" not in refused.headers
    assert client_session.COOKIE_NAME not in refused_client.cookies

    assert _counts() == {"jobs": 2, "datasets": 2, "users": 2}
    accepted_owners = {
        client_session.owner_id_for_token(client.cookies.get(client_session.COOKIE_NAME))
        for client in accepted
    }
    with session_scope() as session:
        assert {str(row.id) for row in session.query(User).all()} == accepted_owners
    assert len(_data_files(queued)) == 2


def test_processing_jobs_count_but_finished_jobs_do_not(queued, monkeypatch):
    monkeypatch.setenv(jobs.MAX_OUTSTANDING_PER_OWNER_ENV, "2")
    monkeypatch.setenv(jobs.MAX_OUTSTANDING_GLOBAL_ENV, "100")
    monkeypatch.setattr(jobs, "_enqueue", lambda job_id, job_type: None)
    client = TestClient(app)
    first_id = _post(client).json()["job_id"]
    second_id = _post(client).json()["job_id"]

    with session_scope() as session:
        session.get(AnalysisJob, first_id).status = JobStatus.PROCESSING
        session.get(AnalysisJob, second_id).status = JobStatus.COMPLETED

    # One processing job is outstanding, one completed job is not: still under 2.
    assert _post(client).status_code == 202


def test_retry_takes_an_outstanding_slot_and_a_refusal_changes_nothing(queued, monkeypatch):
    monkeypatch.setenv(jobs.MAX_OUTSTANDING_PER_OWNER_ENV, "1")
    monkeypatch.setenv(jobs.MAX_OUTSTANDING_GLOBAL_ENV, "100")
    monkeypatch.setattr(jobs, "_enqueue", lambda job_id, job_type: None)
    client, owner_id = _session_client()
    assert _post(client).status_code == 202             # spends the one slot
    failed_id, uri, _dataset_id = _failed_job(owner_id)
    before = _counts()

    refused = client.post(f"/api/jobs/{failed_id}/retry")

    assert refused.status_code == 429
    assert int(refused.headers["retry-after"]) >= 1
    with session_scope() as session:
        row = session.get(AnalysisJob, failed_id)
        assert row.status == JobStatus.FAILED
        assert row.retry_count == 0
    assert _counts() == before
    assert storage.object_exists(uri)


def test_retry_is_admitted_once_a_slot_is_free(queued, monkeypatch):
    monkeypatch.setenv(jobs.MAX_OUTSTANDING_PER_OWNER_ENV, "1")
    monkeypatch.setenv(jobs.MAX_OUTSTANDING_GLOBAL_ENV, "100")
    monkeypatch.setattr(jobs, "_enqueue", lambda job_id, job_type: None)
    client, owner_id = _session_client()
    queued_id = _post(client).json()["job_id"]
    failed_id, _uri, _dataset_id = _failed_job(owner_id)

    assert client.post(f"/api/jobs/{failed_id}/retry").status_code == 429
    assert client.post(f"/api/jobs/{queued_id}/cancel").status_code == 200
    accepted = client.post(f"/api/jobs/{failed_id}/retry")
    assert accepted.status_code == 202
    assert accepted.json()["status"] == JobStatus.QUEUED
    with session_scope() as session:
        assert session.get(AnalysisJob, failed_id).retry_count == 1


# ---------------------------------------------------------------------------
# failures leave nothing behind
# ---------------------------------------------------------------------------
def test_a_publish_failure_removes_the_new_owner_row_too(queued, monkeypatch):
    def broker_down(job_id, job_type):
        raise RuntimeError("broker is down")

    monkeypatch.setattr(jobs, "_enqueue", broker_down)
    client = TestClient(app)
    resp = _post(client)

    assert resp.status_code == 503
    assert "set-cookie" not in resp.headers
    assert _counts() == {"jobs": 0, "datasets": 0, "users": 0}
    assert _data_files(queued) == []


def test_an_object_write_failure_removes_rows_objects_and_new_owner(queued, monkeypatch):
    def disk_full(uri, source, size):
        raise OSError("disk full")

    monkeypatch.setattr(storage, "write_dataset_file", disk_full)
    client = TestClient(app, raise_server_exceptions=False)
    resp = _post(client)

    assert resp.status_code == 500
    assert "set-cookie" not in resp.headers
    assert _counts() == {"jobs": 0, "datasets": 0, "users": 0}
    assert _data_files(queued) == []


def test_a_multi_file_write_failure_removes_every_partial_object(queued, monkeypatch):
    monkeypatch.setattr(jobs, "_enqueue", lambda job_id, job_type: None)
    original_write = storage.write_dataset_file
    calls = []

    def fail_second(uri, source, size):
        calls.append(uri)
        if len(calls) == 2:
            raise OSError("disk full on the second file")
        return original_write(uri, source, size)

    monkeypatch.setattr(storage, "write_dataset_file", fail_second)
    client = TestClient(app, raise_server_exceptions=False)
    resp = client.post("/api/analyze-combined", files=[
        ("files", ("a.csv", CSV, "text/csv")),
        ("files", ("b.csv", CSV, "text/csv")),
    ])

    assert resp.status_code == 500
    assert _counts() == {"jobs": 0, "datasets": 0, "users": 0}
    assert _data_files(queued) == []


def test_an_existing_owner_is_not_deleted_by_a_refused_publish(queued, monkeypatch):
    client, owner_id = _session_client()

    def broker_down(job_id, job_type):
        raise RuntimeError("broker is down")

    monkeypatch.setattr(jobs, "_enqueue", broker_down)
    assert _post(client).status_code == 503
    with session_scope() as session:
        assert session.get(User, owner_id) is not None
        assert session.query(AnalysisJob).count() == 0


# ---------------------------------------------------------------------------
# concurrency on SQLite (same-process lock)
# ---------------------------------------------------------------------------
def test_concurrent_admissions_on_sqlite_stop_at_the_global_cap(queued, monkeypatch):
    monkeypatch.setenv(jobs.MAX_OUTSTANDING_GLOBAL_ENV, "3")
    monkeypatch.setenv(jobs.MAX_OUTSTANDING_PER_OWNER_ENV, "100")
    monkeypatch.setattr(jobs, "_enqueue", lambda job_id, job_type: None)
    barrier = threading.Barrier(8)

    def attempt(index):
        owner = client_session.owner_id_for_token(client_session.new_token())
        barrier.wait()
        try:
            jobs.enqueue_analysis(CSV, f"d{index}.csv", None, owner)
            return "accepted"
        except jobs.JobLimitExceeded:
            return "refused"

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(attempt, range(8)))

    assert results.count("accepted") == 3
    assert results.count("refused") == 5
    assert _counts() == {"jobs": 3, "datasets": 3, "users": 3}
    assert len(_data_files(queued)) == 3
