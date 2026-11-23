"""Phase 4: /api/analyze as an AnalysisJob with a job id and polling.

The queue is exercised with Celery's eager mode, so the task runs inline in this
process: no broker, no worker container, and the same code path a real worker
takes (claim the row, read the stored upload, run the analysis, write the
result). What these tests protect is the contract the frontend depends on -- a
202 with a job id, a row that moves queued -> processing -> completed, and a
poll that returns the same analysis the inline path returns.
"""
import json

import pandas as pd
import pytest
from fastapi.testclient import TestClient

from app import jobs, storage
from app.database import create_all, reset_engine, session_scope
from app.main import app
from app.models import AnalysisJob, JobStatus, User


def _csv_bytes(rows: int = 40) -> bytes:
    df = pd.DataFrame({
        "Order Date": pd.date_range("2024-01-01", periods=rows, freq="D").astype(str),
        "Region": ["West" if i % 2 else "East" for i in range(rows)],
        "Category": ["Tech" if i % 3 else "Office" for i in range(rows)],
        "Sales": [100 + i * 7 for i in range(rows)],
        "Profit": [10 + i for i in range(rows)],
    })
    return df.to_csv(index=False).encode()


CSV = _csv_bytes()


@pytest.fixture
def queued(tmp_path, monkeypatch):
    """A throwaway database + data dir, with the worker running eagerly."""
    monkeypatch.setenv("DATALENS_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("DATALENS_DB_URL", f"sqlite:///{tmp_path / 'jobs.db'}")
    monkeypatch.setenv(jobs.MODE_ENV, jobs.CELERY)
    reset_engine()
    create_all()

    from app.worker import app as celery_app

    celery_app.conf.task_always_eager = True
    celery_app.conf.task_eager_propagates = False
    yield tmp_path
    celery_app.conf.task_always_eager = False
    reset_engine()


def _post(client, name="d.csv", data=None):
    return client.post("/api/analyze", files={"file": (name, data if data is not None else CSV, "text/csv")})


# ---------------------------------------------------------------------------
# the queued contract
# ---------------------------------------------------------------------------
def test_analyze_queues_a_job_and_polling_returns_the_analysis(queued):
    client = TestClient(app)
    resp = _post(client)

    assert resp.status_code == 202
    body = resp.json()
    assert body["status"] == JobStatus.QUEUED
    job_id = body["job_id"]
    # The client is told exactly where to watch, without building the URL itself.
    assert resp.headers["location"] == f"/api/jobs/{job_id}"

    polled = client.get(f"/api/jobs/{job_id}")
    assert polled.status_code == 200
    state = polled.json()
    assert state["status"] == JobStatus.COMPLETED
    assert state["progress"] == 100
    assert state["error"] is None
    assert isinstance(state["result"]["kpis"], dict)
    assert state["result"]["domain"]
    # Same payload the inline path returns: the worker reuses those functions.
    assert "v2" in state["result"] and "analyses" in state["result"]


def test_the_job_row_holds_a_reference_not_the_payload(queued):
    client = TestClient(app)
    job_id = _post(client).json()["job_id"]

    with session_scope() as session:
        job = session.get(AnalysisJob, job_id)
        assert job.status == JobStatus.COMPLETED
        assert job.job_type == "analyze"
        assert job.started_at is not None and job.completed_at is not None
        reference = job.result_reference
        assert reference["uri"].startswith("datalens://results/")
        assert reference["size"] > 0
        assert len(reference["sha256"]) == 64
        # The row references the result; it does not contain it.
        assert "kpis" not in json.dumps(reference)
        assert "kpis" not in json.dumps(job.config)

    stored = json.loads(storage.read_object(reference["uri"], reference["sha256"]))
    assert isinstance(stored["kpis"], dict)


def test_the_upload_is_stored_where_the_worker_can_read_it(queued):
    client = TestClient(app)
    job_id = _post(client).json()["job_id"]

    with session_scope() as session:
        config = dict(session.get(AnalysisJob, job_id).config)

    assert config["filename"] == "d.csv"
    # Namespaced by owner and job (storage_uri_for_upload), so one upload cannot
    # collide with another's path or escape the data directory.
    assert config["upload_uri"].startswith("datalens://")
    assert job_id in config["upload_uri"]
    # The bytes the worker loads are exactly the ones the API received.
    assert storage.read_dataset_file(config["upload_uri"]) == CSV


def test_a_file_the_inline_path_would_reject_fails_the_job_with_that_message(queued):
    client = TestClient(app)
    resp = _post(client, name="notes.txt", data=b"just some text")
    assert resp.status_code == 202

    state = client.get(f"/api/jobs/{resp.json()['job_id']}").json()
    assert state["status"] == JobStatus.FAILED
    assert state["result"] is None
    # The same 400 message the inline endpoint returns, not a Celery traceback.
    assert "Unsupported file type" in state["error"]["message"]
    assert state["error"]["status_code"] == 400


def test_an_unknown_job_id_is_a_404(queued):
    resp = TestClient(app).get("/api/jobs/does-not-exist")
    assert resp.status_code == 404
    assert "No such analysis job" in resp.json()["detail"]


def test_every_queued_job_shares_the_one_anonymous_owner(queued):
    client = TestClient(app)
    first, second = _post(client).json()["job_id"], _post(client).json()["job_id"]

    with session_scope() as session:
        owners = {session.get(AnalysisJob, j).owner_id for j in (first, second)}
        assert len(owners) == 1
        anonymous = session.query(User).filter(User.email == jobs.ANONYMOUS_EMAIL).all()
        assert len(anonymous) == 1
        # Nothing can authenticate as the anonymous bucket.
        assert anonymous[0].password_hash == jobs._ANONYMOUS_PASSWORD_HASH


# ---------------------------------------------------------------------------
# a publish failure does not leave a job queued forever
# ---------------------------------------------------------------------------
def test_a_failed_publish_discards_the_row_and_the_upload(queued, monkeypatch):
    def broker_down(job_id):
        raise RuntimeError("redis://broker is refusing connections")

    monkeypatch.setattr(jobs, "_enqueue", broker_down)
    resp = _post(TestClient(app))

    # 503, not 500: the queue is the problem, and the same upload can be retried.
    assert resp.status_code == 503
    assert resp.headers.get("retry-after") == "5"
    detail = resp.json()["detail"]
    assert "not accepted" in detail
    # The infrastructure detail stays in the log, not in a response.
    assert "redis://" not in detail

    # Nothing is left queued for a worker that will never receive it, and the
    # bytes the request stored are gone too.
    with session_scope() as session:
        assert session.query(AnalysisJob).count() == 0
    assert [p for p in (queued / "data").rglob("*") if p.is_file()] == []


def test_a_publish_error_after_a_worker_claimed_the_job_still_answers_202(queued, monkeypatch):
    """A dropped connection can report failure after the message was delivered.

    The row is then `processing`, so it must be kept: deleting it would throw
    away the analysis a worker is already running.
    """
    def delivered_but_errored(job_id):
        jobs.claim(job_id)
        raise RuntimeError("connection reset after the message was stored")

    monkeypatch.setattr(jobs, "_enqueue", delivered_but_errored)
    resp = _post(TestClient(app))

    assert resp.status_code == 202
    body = resp.json()
    assert body["status"] == JobStatus.PROCESSING
    with session_scope() as session:
        assert session.get(AnalysisJob, body["job_id"]) is not None


# ---------------------------------------------------------------------------
# the default path is unchanged
# ---------------------------------------------------------------------------
def test_inline_is_the_default_so_nothing_changes_without_opting_in(client, monkeypatch):
    monkeypatch.delenv(jobs.MODE_ENV, raising=False)
    assert jobs.analyze_mode() == jobs.INLINE

    resp = client.post("/api/analyze", files={"file": ("d.csv", CSV, "text/csv")})
    assert resp.status_code == 200
    assert "v2" in resp.json()


def test_an_unrecognised_mode_falls_back_to_inline(monkeypatch):
    monkeypatch.setenv(jobs.MODE_ENV, "something-else")
    # A typo must not silently start requiring a broker that may not be running.
    assert jobs.analyze_mode() == jobs.INLINE
