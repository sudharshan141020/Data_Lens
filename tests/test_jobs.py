"""Phase 4: /api/analyze as an AnalysisJob with a job id and polling.

The queue is exercised with Celery's eager mode, so the task runs inline in this
process: no broker, no worker container, and the same code path a real worker
takes (claim the row, read the stored upload, run the analysis, write the
result). What these tests protect is the contract the frontend depends on -- a
202 with a job id, a row that moves queued -> processing -> completed, and a
poll that returns the same analysis the inline path returns.
"""
import json
import uuid
from datetime import datetime, timedelta

import pandas as pd
import pytest
from fastapi.testclient import TestClient

from app import client_session, jobs, storage
from app.database import create_all, reset_engine, session_scope
from app.main import app
from app.models import STAGES, AnalysisJob, Dataset, JobStatus, JobType, User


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


def _session_client() -> tuple[TestClient, str]:
    """A client with a known session, for fixtures created outside a request."""
    token = client_session.new_token()
    owner_id = client_session.owner_id_for_token(token)
    client_session.ensure_owner(owner_id)
    client = TestClient(app)
    client.cookies.set(client_session.COOKIE_NAME, token)
    return client, owner_id


def _owner_of(client: TestClient) -> str:
    """The owner a client has after it queued something."""
    token = client.cookies.get(client_session.COOKIE_NAME)
    assert token
    return client_session.owner_id_for_token(token)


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


def test_each_session_owns_the_jobs_it_queues(queued):
    """One browser session shares one owner; another session gets its own."""
    alice = TestClient(app)
    first, second = _post(alice).json()["job_id"], _post(alice).json()["job_id"]
    bob = TestClient(app)
    other = _post(bob).json()["job_id"]

    with session_scope() as session:
        owners = {session.get(AnalysisJob, j).owner_id for j in (first, second)}
        assert len(owners) == 1
        assert session.get(AnalysisJob, other).owner_id not in owners
        # The legacy shared owner is never used by a request path any more.
        assert session.query(User).filter(User.email == jobs.ANONYMOUS_EMAIL).count() == 0
        # One owner row per session, not one per job.
        assert session.query(User).filter(User.email.like("anon-%@anonymous.invalid")).count() == 2


# ---------------------------------------------------------------------------
# a publish failure does not leave a job queued forever
# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------
# the dataset row behind an upload
# ---------------------------------------------------------------------------
def test_an_accepted_upload_records_the_dataset_it_queued(queued):
    job_id = _post(TestClient(app)).json()["job_id"]

    with session_scope() as session:
        job = session.get(AnalysisJob, job_id)
        dataset_id = job.dataset_id
        dataset = session.get(Dataset, dataset_id)
        assert dataset is not None
        assert dataset.owner_id == job.owner_id
        assert dataset.name == "d.csv"
        assert dataset.original_filename == "d.csv"
        assert dataset.file_format == "csv"
        assert dataset.size_bytes == len(CSV)
        # The row records the file the worker actually read, not a second copy.
        assert dataset.storage_uri == job.config["upload_uri"]
        assert dataset.deleted_at is None

    assert storage.read_dataset_file(dataset.storage_uri) == CSV


def test_the_dataset_row_records_the_format_without_deciding_it(queued):
    """The worker rejects an unsupported file, not the queue.

    Such an upload still became a dataset row — it was stored and accepted —
    and it is retention that removes it, long after the job failed.
    """
    body = b"just some text"
    job_id = _post(TestClient(app), name="notes.txt", data=body).json()["job_id"]

    with session_scope() as session:
        job = session.get(AnalysisJob, job_id)
        assert job.status == JobStatus.FAILED
        dataset = session.get(Dataset, job.dataset_id)
        assert dataset.file_format == "txt"
        assert dataset.size_bytes == len(body)


def test_the_datasets_endpoint_lists_uploads_newest_first(queued):
    client = TestClient(app)
    _post(client)
    job_id = _post(client, name="second.csv").json()["job_id"]
    with session_scope() as session:
        expected = session.get(AnalysisJob, job_id).dataset_id

    listed = client.get("/api/datasets").json()["datasets"]

    assert [d["name"] for d in listed] == ["second.csv", "d.csv"]
    assert listed[0]["dataset_id"] == expected
    assert listed[0]["original_filename"] == "second.csv"
    assert listed[0]["file_format"] == "csv"
    assert listed[0]["size_bytes"] == len(CSV)
    assert listed[0]["deleted_at"] is None
    # The stored URI names a path in the data directory; it stays internal.
    assert "storage_uri" not in listed[0]


def test_the_dataset_list_takes_a_bounded_limit(queued):
    client = TestClient(app)
    for name in ("a.csv", "b.csv", "c.csv"):
        _post(client, name=name)

    assert len(client.get("/api/datasets", params={"limit": 2}).json()["datasets"]) == 2
    # Out-of-range values are refused rather than silently clamped.
    assert client.get("/api/datasets", params={"limit": 0}).status_code == 422
    assert client.get("/api/datasets", params={"limit": 10_000}).status_code == 422


def test_an_uploaded_dataset_can_be_fetched_by_id(queued):
    client = TestClient(app)
    job_id = _post(client).json()["job_id"]
    with session_scope() as session:
        dataset_id = session.get(AnalysisJob, job_id).dataset_id

    body = client.get(f"/api/datasets/{dataset_id}").json()

    assert body["dataset_id"] == dataset_id
    assert body["name"] == "d.csv"
    assert body["row_count"] == 0 and body["column_count"] == 0
    assert body["created_at"] and body["deleted_at"] is None

    missing = client.get(f"/api/datasets/{uuid.uuid4()}")
    assert missing.status_code == 404
    assert "No such dataset" in missing.json()["detail"]


def test_a_pruned_upload_is_hidden_from_the_list_but_still_fetchable(queued):
    client = TestClient(app)
    job_id = _post(client).json()["job_id"]
    with session_scope() as session:
        dataset_id = session.get(AnalysisJob, job_id).dataset_id

    _backdate(job_id)
    assert jobs.prune_finished_jobs()["pruned"] == [job_id]

    # Its file is gone, so it is not offered as a usable upload...
    assert client.get("/api/datasets").json()["datasets"] == []
    # ...but an id the client already knows says the upload expired, rather than
    # answering 404 as if it had never existed.
    expired = client.get(f"/api/datasets/{dataset_id}").json()
    assert expired["dataset_id"] == dataset_id
    assert expired["deleted_at"] is not None


def test_a_failed_publish_takes_its_dataset_row_with_it(queued, monkeypatch):
    def broker_down(job_id):
        raise RuntimeError("redis://broker is refusing connections")

    monkeypatch.setattr(jobs, "_enqueue", broker_down)
    assert _post(TestClient(app)).status_code == 503

    # Nothing was accepted, so neither row may survive: a dataset with no job
    # would be an orphan only retention could ever find.
    with session_scope() as session:
        assert session.query(AnalysisJob).count() == 0
        assert session.query(Dataset).count() == 0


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
    def delivered_but_errored(job_id, job_type):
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


# ---------------------------------------------------------------------------
# the stale-job sweep
# ---------------------------------------------------------------------------
def _stranded_job(
    age_minutes: float = 120,
    status: str = JobStatus.QUEUED,
    filename: str = "stranded.csv",
    published: bool = False,
    with_dataset: bool = False,
    owner_id: str | None = None,
) -> tuple[str, str]:
    """A row and upload left as a crash leaves them: nothing will ever claim the
    row or read the file again. ``published`` marks a row whose task did reach
    the broker and is only waiting."""
    owner_id = owner_id or jobs._anonymous_owner_id()
    job_id = str(uuid.uuid4())
    uri = storage.storage_uri_for_upload(filename, owner_id, job_id)
    storage.write_dataset_file(uri, CSV, len(CSV))
    stamp = jobs._now() - timedelta(minutes=age_minutes)
    config = {"filename": filename, "column_overrides": None, "upload_uri": uri}
    if published:
        config["published"] = True
    dataset_id = str(uuid.uuid4()) if with_dataset else None
    with session_scope() as session:
        if dataset_id:
            session.add(Dataset(
                id=dataset_id,
                owner_id=owner_id,
                name=filename,
                original_filename=filename,
                file_format="csv",
                storage_uri=uri,
                size_bytes=len(CSV),
            ))
        session.add(AnalysisJob(
            id=job_id,
            owner_id=owner_id,
            dataset_id=dataset_id,
            job_type=JobType.ANALYZE,
            status=status,
            progress=10 if status == JobStatus.PROCESSING else 0,
            current_stage=STAGES[status],
            config=config,
            created_at=stamp,
            started_at=stamp if status == JobStatus.PROCESSING else None,
        ))
    return job_id, uri


def test_a_queued_job_the_api_never_published_is_failed_and_its_upload_removed(queued):
    """The crash window: the row was committed, the process died, no task exists."""
    client, owner_id = _session_client()
    job_id, uri = _stranded_job(age_minutes=120, owner_id=owner_id)

    report = jobs.sweep_stale_jobs()

    assert report["failed"] == [job_id]
    assert report["uploads_removed"] == 1
    with session_scope() as session:
        job = session.get(AnalysisJob, job_id)
        assert job.status == JobStatus.FAILED
        assert job.completed_at is not None
        assert job.error_info["status_code"] == 504
    # The file the stranded job was holding is gone with it.
    assert not storage.object_exists(uri)
    # The client polling that id now gets a terminal state, not "queued" forever.
    state = client.get(f"/api/jobs/{job_id}").json()
    assert state["status"] == JobStatus.FAILED
    assert state["result"] is None
    assert "never reached a worker" in state["error"]["message"]


def test_the_sweep_marks_the_dataset_of_a_stranded_upload_deleted(queued):
    job_id, uri = _stranded_job(age_minutes=120, with_dataset=True)
    with session_scope() as session:
        dataset_id = session.get(AnalysisJob, job_id).dataset_id

    assert jobs.sweep_stale_jobs()["failed"] == [job_id]

    with session_scope() as session:
        dataset = session.get(Dataset, dataset_id)
        # The file is gone with the job, so the row says so instead of promising
        # an upload that no longer exists.
        assert dataset.deleted_at is not None
        assert dataset.storage_uri == uri
    assert not storage.object_exists(uri)


def test_a_processing_job_whose_worker_died_is_failed(queued):
    job_id, uri = _stranded_job(age_minutes=180, status=JobStatus.PROCESSING)

    report = jobs.sweep_stale_jobs()

    assert report["failed"] == [job_id]
    assert report["uploads_removed"] == 1
    with session_scope() as session:
        job = session.get(AnalysisJob, job_id)
        assert job.status == JobStatus.FAILED
        assert "stopped responding" in job.error_info["message"]
    assert not storage.object_exists(uri)


def test_fresh_and_finished_jobs_are_left_alone(queued):
    client = TestClient(app)
    completed_id = _post(client).json()["job_id"]
    fresh_queued, queued_uri = _stranded_job(age_minutes=5)
    fresh_processing, processing_uri = _stranded_job(age_minutes=5, status=JobStatus.PROCESSING)

    report = jobs.sweep_stale_jobs()

    assert report == {"failed": [], "uploads_removed": 0}
    with session_scope() as session:
        assert session.get(AnalysisJob, completed_id).status == JobStatus.COMPLETED
        assert session.get(AnalysisJob, fresh_queued).status == JobStatus.QUEUED
        assert session.get(AnalysisJob, fresh_processing).status == JobStatus.PROCESSING
    # A job that is still pending, or already finished, keeps its upload.
    assert storage.object_exists(queued_uri) and storage.object_exists(processing_uri)


def test_a_job_running_past_the_old_client_poll_window_is_still_running(queued):
    """The API client used to give up after 15 minutes and report a failure. A job
    running longer than that, but still inside the worker's one-hour limit, must
    stay ``processing``: the row -- not the browser -- decides whether an
    analysis failed."""
    job_id, uri = _stranded_job(age_minutes=16, status=JobStatus.PROCESSING)

    assert jobs.sweep_stale_jobs() == {"failed": [], "uploads_removed": 0}

    with session_scope() as session:
        job = session.get(AnalysisJob, job_id)
        assert job.status == JobStatus.PROCESSING
        state = jobs.job_state(job)
    assert state["status"] == JobStatus.PROCESSING
    assert state["error"] is None
    assert storage.object_exists(uri)


def test_the_cutoffs_are_configurable_and_ignore_unusable_values(queued, monkeypatch):
    monkeypatch.setenv(jobs.STALE_QUEUED_ENV, "5")
    job_id, _uri = _stranded_job(age_minutes=6)
    assert jobs.sweep_stale_jobs()["failed"] == [job_id]

    monkeypatch.setenv(jobs.STALE_QUEUED_ENV, "not-a-number")
    assert jobs.stale_after(JobStatus.QUEUED) == timedelta(minutes=60)
    # Zero (or negative) would fail every job the instant it is queued, so it is
    # treated as "unset" rather than obeyed.
    monkeypatch.setenv(jobs.STALE_QUEUED_ENV, "0")
    assert jobs.stale_after(JobStatus.QUEUED) == timedelta(minutes=60)
    # The processing window is a separate, longer cutoff.
    assert jobs.stale_after(JobStatus.PROCESSING) == timedelta(minutes=90)
    # A published job waiting in a busy queue gets a window measured in days:
    # at two workers and one-hour tasks, 100 accepted jobs is ~50 hours of wait.
    assert jobs.stale_after(JobStatus.QUEUED, published=True) == timedelta(hours=72)
    monkeypatch.setenv(jobs.STALE_PUBLISHED_QUEUED_ENV, "0")
    assert jobs.stale_after(JobStatus.QUEUED, published=True) == timedelta(hours=72)


def test_a_message_delivered_after_the_sweep_cannot_resurrect_the_job(queued):
    """The sweep fails the row and deletes the upload; a late task message for it
    must be dropped, not run against a file that no longer exists."""
    from app.tasks import run_analysis

    job_id, uri = _stranded_job(age_minutes=120)
    assert jobs.sweep_stale_jobs()["failed"] == [job_id]
    assert not storage.object_exists(uri)

    # Only a queued row can be claimed, so the message is refused...
    with pytest.raises(LookupError):
        jobs.claim(job_id)

    # ...and the task that carries it (a stale publish or a broker redelivery)
    # drops the work instead of failing on the deleted upload and overwriting
    # the terminal state.
    assert run_analysis.delay(job_id).get()["status"] == "missing"
    with session_scope() as session:
        job = session.get(AnalysisJob, job_id)
        assert job.status == JobStatus.FAILED
        assert job.result_reference is None
        assert "never reached a worker" in job.error_info["message"]


def test_claim_refuses_a_job_that_is_no_longer_queued(queued):
    job_id = _post(TestClient(app)).json()["job_id"]
    with session_scope() as session:
        assert session.get(AnalysisJob, job_id).status == JobStatus.COMPLETED

    # A duplicate delivery for a finished analysis must not re-run it.
    with pytest.raises(LookupError):
        jobs.claim(job_id)
    with session_scope() as session:
        assert session.get(AnalysisJob, job_id).status == JobStatus.COMPLETED


def test_a_published_job_waiting_behind_a_busy_queue_is_not_swept(queued, monkeypatch):
    """A job behind 50 hours of backlog is not stranded, however old it looks."""
    monkeypatch.setenv(jobs.STALE_QUEUED_ENV, "1")
    job_id, uri = _stranded_job(age_minutes=120, published=True)

    assert jobs.sweep_stale_jobs() == {"failed": [], "uploads_removed": 0}
    with session_scope() as session:
        assert session.get(AnalysisJob, job_id).status == JobStatus.QUEUED
    assert storage.object_exists(uri)

    # Past the published window it is failed as a queue that stopped consuming.
    # (A six-hour window, so the two-hour-old job above is still inside it.)
    monkeypatch.setenv(jobs.STALE_PUBLISHED_QUEUED_ENV, "6")
    old_id, _old_uri = _stranded_job(age_minutes=420, published=True)
    assert jobs.sweep_stale_jobs()["failed"] == [old_id]
    with session_scope() as session:
        assert session.get(AnalysisJob, job_id).status == JobStatus.QUEUED


def test_a_published_job_is_marked_as_published(queued):
    job_id = _post(TestClient(app)).json()["job_id"]
    with session_scope() as session:
        assert session.get(AnalysisJob, job_id).config["published"] is True


def test_the_scheduled_task_runs_the_sweep(queued):
    from app.tasks import sweep_stale_jobs as sweep_task
    from app.worker import app as celery_app

    # Beat is what makes the sweep happen without a request; a typo in the task
    # name would leave stranded rows forever with every test still green.
    assert celery_app.conf.beat_schedule["sweep-stale-jobs"]["task"] == "app.tasks.sweep_stale_jobs"

    job_id, _uri = _stranded_job()
    result = sweep_task.delay().get()
    assert result["failed"] == [job_id]


# ---------------------------------------------------------------------------
# retention for finished jobs
# ---------------------------------------------------------------------------
def _backdate(job_id: str, hours: float = 48) -> None:
    """Move a finished job's completion past the retention window."""
    with session_scope() as session:
        job = session.get(AnalysisJob, job_id)
        job.completed_at = jobs._now() - timedelta(hours=hours)


def test_retention_removes_the_upload_and_result_of_a_finished_job(queued):
    client = TestClient(app)
    job_id = _post(client).json()["job_id"]
    with session_scope() as session:
        job = session.get(AnalysisJob, job_id)
        upload_uri = job.config["upload_uri"]
        result_uri = job.result_reference["uri"]
    assert storage.object_exists(upload_uri) and storage.object_exists(result_uri)

    _backdate(job_id)

    report = jobs.prune_finished_jobs()

    assert report["pruned"] == [job_id]
    assert report["objects_removed"] == 2
    assert not storage.object_exists(upload_uri)
    assert not storage.object_exists(result_uri)
    with session_scope() as session:
        job = session.get(AnalysisJob, job_id)
        # The record stays; only the objects and their references go.
        assert job.status == JobStatus.COMPLETED
        assert job.result_reference is None
        assert "upload_uri" not in job.config
    # The poll is terminal with no payload, which the API client reports as
    # "finished, but its result is no longer available".
    state = client.get(f"/api/jobs/{job_id}").json()
    assert state["status"] == JobStatus.COMPLETED
    assert state["result"] is None


def test_retention_removes_a_failed_jobs_upload_and_keeps_its_error(queued):
    client = TestClient(app)
    job_id = _post(client, name="notes.txt", data=b"just some text").json()["job_id"]
    with session_scope() as session:
        upload_uri = session.get(AnalysisJob, job_id).config["upload_uri"]

    _backdate(job_id)
    report = jobs.prune_finished_jobs()

    assert report == {"pruned": [job_id], "objects_removed": 1}
    assert not storage.object_exists(upload_uri)
    with session_scope() as session:
        job = session.get(AnalysisJob, job_id)
        assert job.status == JobStatus.FAILED
        # The reason the client was given survives the object cleanup.
        assert "Unsupported file type" in job.error_info["message"]


def test_retention_marks_the_dataset_deleted_with_its_upload(queued):
    job_id = _post(TestClient(app)).json()["job_id"]
    with session_scope() as session:
        dataset_id = session.get(AnalysisJob, job_id).dataset_id

    _backdate(job_id)
    assert jobs.prune_finished_jobs()["pruned"] == [job_id]

    with session_scope() as session:
        dataset = session.get(Dataset, dataset_id)
        assert dataset.deleted_at is not None
        assert not storage.object_exists(dataset.storage_uri)


def test_a_freshly_finished_job_keeps_its_upload_and_result(queued):
    job_id = _post(TestClient(app)).json()["job_id"]

    assert jobs.prune_finished_jobs() == {"pruned": [], "objects_removed": 0}

    with session_scope() as session:
        job = session.get(AnalysisJob, job_id)
        assert job.result_reference is not None
        assert storage.object_exists(job.result_reference["uri"])
        assert storage.object_exists(job.config["upload_uri"])


def test_retention_leaves_unfinished_jobs_to_the_sweep(queued):
    queued_id, queued_uri = _stranded_job(age_minutes=3 * 24 * 60)
    processing_id, processing_uri = _stranded_job(
        age_minutes=3 * 24 * 60, status=JobStatus.PROCESSING
    )

    assert jobs.prune_finished_jobs() == {"pruned": [], "objects_removed": 0}

    # A job that has not finished still needs its upload; the stale sweep owns it.
    assert storage.object_exists(queued_uri) and storage.object_exists(processing_uri)
    with session_scope() as session:
        assert session.get(AnalysisJob, queued_id).status == JobStatus.QUEUED
        assert session.get(AnalysisJob, processing_id).status == JobStatus.PROCESSING


def test_the_retention_window_is_configurable(queued, monkeypatch):
    job_id = _post(TestClient(app)).json()["job_id"]
    _backdate(job_id, hours=2)

    # Default is 24 hours, so a two-hour-old result is still served.
    assert jobs.prune_finished_jobs()["pruned"] == []

    monkeypatch.setenv(jobs.RETENTION_ENV, "1")
    assert jobs.prune_finished_jobs()["pruned"] == [job_id]


def test_the_scheduled_task_prunes_finished_jobs(queued):
    from app.tasks import prune_finished_jobs as prune_task
    from app.worker import app as celery_app

    assert (
        celery_app.conf.beat_schedule["prune-finished-jobs"]["task"]
        == "app.tasks.prune_finished_jobs"
    )

    job_id = _post(TestClient(app)).json()["job_id"]
    _backdate(job_id)
    assert prune_task.delay().get()["pruned"] == [job_id]


# ---------------------------------------------------------------------------
# cancelling a job
# ---------------------------------------------------------------------------
def _failed_job(**kwargs) -> tuple[str, str]:
    """A job the worker already failed, still holding its upload."""
    job_id, uri = _stranded_job(status=JobStatus.FAILED, age_minutes=5, **kwargs)
    with session_scope() as session:
        job = session.get(AnalysisJob, job_id)
        job.error_info = {"message": "The analysis failed unexpectedly.", "status_code": 500}
        job.completed_at = jobs._now()
    return job_id, uri


def _queued_multi_input(
    job_type: str = JobType.COMPARE,
    owner_id: str | None = None,
) -> tuple[str, list[dict]]:
    """A queued multi-input job holding two stored inputs."""
    owner_id = owner_id or jobs._anonymous_owner_id()
    job_id = str(uuid.uuid4())
    uploads, datasets = [], []
    for index, name in enumerate(("a.csv", "b.csv")):
        uri = storage.storage_uri_for_upload(name, owner_id, f"{job_id}-{index}")
        storage.write_dataset_file(uri, CSV, len(CSV))
        dataset_id = str(uuid.uuid4())
        datasets.append(Dataset(
            id=dataset_id,
            owner_id=owner_id,
            name=name,
            original_filename=name,
            file_format="csv",
            storage_uri=uri,
            size_bytes=len(CSV),
        ))
        uploads.append({"uri": uri, "dataset_id": dataset_id, "filename": name})
    with session_scope() as session:
        session.add_all(datasets)
        session.add(AnalysisJob(
            id=job_id,
            owner_id=owner_id,
            dataset_id=uploads[0]["dataset_id"],
            job_type=job_type,
            status=JobStatus.QUEUED,
            progress=0,
            current_stage=STAGES[JobStatus.QUEUED],
            config={"uploads": uploads, "filenames": ["a.csv", "b.csv"]},
        ))
    return job_id, uploads


def test_cancelling_a_queued_job_deletes_its_upload_and_marks_the_dataset(queued):
    client, owner_id = _session_client()
    job_id, uri = _stranded_job(age_minutes=5, with_dataset=True, owner_id=owner_id)
    with session_scope() as session:
        dataset_id = session.get(AnalysisJob, job_id).dataset_id

    resp = client.post(f"/api/jobs/{job_id}/cancel")

    assert resp.status_code == 200
    assert resp.json()["status"] == JobStatus.CANCELLED
    # The file the queued job was holding is gone, and its dataset says so.
    assert not storage.object_exists(uri)
    with session_scope() as session:
        job = session.get(AnalysisJob, job_id)
        assert job.status == JobStatus.CANCELLED
        assert job.completed_at is not None
        assert session.get(Dataset, dataset_id).deleted_at is not None

    # The poll the client is already running reaches a terminal answer.
    state = client.get(f"/api/jobs/{job_id}").json()
    assert state["status"] == JobStatus.CANCELLED
    assert state["result"] is None
    assert "cancelled" in state["error"]["message"]


def test_cancelling_a_comparison_removes_both_inputs(queued):
    client, owner_id = _session_client()
    job_id, uploads = _queued_multi_input(owner_id=owner_id)

    resp = client.post(f"/api/jobs/{job_id}/cancel")

    assert resp.json()["status"] == JobStatus.CANCELLED
    with session_scope() as session:
        for upload in uploads:
            assert not storage.object_exists(upload["uri"])
            assert session.get(Dataset, upload["dataset_id"]).deleted_at is not None


def test_a_message_for_a_cancelled_job_is_dropped(queued):
    from app.tasks import run_analysis

    client, owner_id = _session_client()
    job_id, _uri = _stranded_job(age_minutes=5, owner_id=owner_id)
    assert client.post(f"/api/jobs/{job_id}/cancel").status_code == 200

    # The message may still be in the broker; it must not run the job again.
    with pytest.raises(LookupError):
        jobs.claim(job_id)
    assert run_analysis.delay(job_id).get()["status"] == "missing"
    with session_scope() as session:
        assert session.get(AnalysisJob, job_id).status == JobStatus.CANCELLED


def test_cancelling_a_processing_job_discards_what_its_worker_produces(queued):
    client, owner_id = _session_client()
    job_id, _uri = _stranded_job(
        age_minutes=5, status=JobStatus.PROCESSING, with_dataset=True, owner_id=owner_id
    )

    assert client.post(f"/api/jobs/{job_id}/cancel").status_code == 200

    # The worker that was already running finishes and tries to report: the row
    # is cancelled, so neither a result nor a failure may overwrite that.
    jobs.complete(job_id, {"kpis": {}})
    jobs.fail(job_id, "The analysis failed unexpectedly.")
    with session_scope() as session:
        job = session.get(AnalysisJob, job_id)
        assert job.status == JobStatus.CANCELLED
        assert job.result_reference is None
        assert job.error_info["message"] == jobs.CANCEL_MESSAGE
    # Not even the result object is left behind.
    assert [p for p in (queued / "data").rglob("*") if p.is_file()] == []


def test_a_finished_job_cannot_be_cancelled(queued):
    client = TestClient(app)
    job_id = _post(client).json()["job_id"]
    with session_scope() as session:
        result_uri = session.get(AnalysisJob, job_id).result_reference["uri"]

    resp = client.post(f"/api/jobs/{job_id}/cancel")

    assert resp.status_code == 409
    assert "completed" in resp.json()["detail"]
    with session_scope() as session:
        assert session.get(AnalysisJob, job_id).status == JobStatus.COMPLETED
    # Cancelling a finished job may not delete what the client came for.
    assert storage.object_exists(result_uri)


def test_cancelling_an_unknown_job_is_a_404(queued):
    assert TestClient(app).post(f"/api/jobs/{uuid.uuid4()}/cancel").status_code == 404


# ---------------------------------------------------------------------------
# retrying a failed job
# ---------------------------------------------------------------------------
def test_retrying_a_failed_job_runs_it_again(queued):
    client, owner_id = _session_client()
    job_id, uri = _failed_job(with_dataset=True, owner_id=owner_id)
    with session_scope() as session:
        dataset_id = session.get(AnalysisJob, job_id).dataset_id

    resp = client.post(f"/api/jobs/{job_id}/retry")

    # 202 + Location, exactly like a fresh upload: the client polls the same id.
    assert resp.status_code == 202
    assert resp.headers["location"] == f"/api/jobs/{job_id}"
    state = client.get(f"/api/jobs/{job_id}").json()
    assert state["status"] == JobStatus.COMPLETED
    assert state["error"] is None
    assert isinstance(state["result"]["kpis"], dict)

    with session_scope() as session:
        job = session.get(AnalysisJob, job_id)
        assert job.retry_count == 1
        assert job.result_reference is not None
        # The retry reused the upload it already held rather than storing a copy.
        assert job.config["upload_uri"] == uri
        assert session.get(Dataset, dataset_id).deleted_at is None
    assert storage.object_exists(uri)


def test_a_retry_the_broker_refuses_is_restored_to_failed(queued, monkeypatch):
    client, owner_id = _session_client()
    job_id, uri = _failed_job(with_dataset=True, owner_id=owner_id)
    with session_scope() as session:
        before = dict(session.get(AnalysisJob, job_id).error_info)

    def broker_down(job_id, job_type):
        raise RuntimeError("redis://broker is refusing connections")

    monkeypatch.setattr(jobs, "_enqueue", broker_down)
    resp = client.post(f"/api/jobs/{job_id}/retry")

    assert resp.status_code == 503
    assert resp.headers.get("retry-after") == "5"
    with session_scope() as session:
        job = session.get(AnalysisJob, job_id)
        # Not left queued for a worker that will never receive it...
        assert job.status == JobStatus.FAILED
        assert job.error_info == before
        # ...and the refused attempt does not count as a retry.
        assert job.retry_count == 0
    assert storage.object_exists(uri)


def test_retrying_a_job_whose_upload_expired_is_a_conflict(queued):
    client, owner_id = _session_client()
    job_id, uri = _failed_job(owner_id=owner_id)
    assert storage.delete_object(uri)

    resp = client.post(f"/api/jobs/{job_id}/retry")

    assert resp.status_code == 409
    assert "no longer available" in resp.json()["detail"]
    with session_scope() as session:
        assert session.get(AnalysisJob, job_id).status == JobStatus.FAILED


# ---------------------------------------------------------------------------
# M-1: retry attempt timestamp vs stale sweep
# ---------------------------------------------------------------------------
def _old_failed_job(owner_id: str, age_hours: float = 5) -> tuple[str, str, object]:
    """A failed job whose original created_at and old attempt are stale."""
    job_id, uri = _failed_job(with_dataset=True, owner_id=owner_id)
    old = jobs._now() - timedelta(hours=age_hours)
    with session_scope() as session:
        job = session.get(AnalysisJob, job_id)
        job.created_at = old
        job.updated_at = old
        config = dict(job.config or {})
        config[jobs.ATTEMPT_QUEUED_CONFIG_KEY] = old.isoformat()
        job.config = config
    return job_id, uri, old


def _retry_without_eager(client, job_id: str, monkeypatch, *, published: bool = True):
    """Retry through the real endpoint but leave the row queued for inspection."""
    monkeypatch.setattr(jobs, "_enqueue", lambda job_id, job_type: None)
    if not published:
        monkeypatch.setattr(jobs, "_mark_published", lambda job_id: None)
    resp = client.post(f"/api/jobs/{job_id}/retry")
    assert resp.status_code == 202
    return resp


def _attempt_stamp(job: AnalysisJob):
    return datetime.fromisoformat(job.config[jobs.ATTEMPT_QUEUED_CONFIG_KEY])


def test_retried_unpublished_job_is_not_swept_using_original_creation_age(queued, monkeypatch):
    client, owner_id = _session_client()
    job_id, uri, old_created_at = _old_failed_job(owner_id, age_hours=5)

    _retry_without_eager(client, job_id, monkeypatch, published=False)

    # The original creation time is older than the 60-minute queued cutoff,
    # but the new attempt is fresh, so the sweep must leave it queued.
    assert jobs.sweep_stale_jobs() == {"failed": [], "uploads_removed": 0}
    with session_scope() as session:
        job = session.get(AnalysisJob, job_id)
        assert job.status == JobStatus.QUEUED
        assert jobs._as_utc(job.created_at) == old_created_at
        assert jobs.ATTEMPT_QUEUED_CONFIG_KEY in job.config
        assert jobs.PUBLISHED_CONFIG_KEY not in job.config
        assert jobs._attempt_queued_at(job) > jobs._now() - timedelta(minutes=1)
        assert job.dataset_id is not None
        assert session.get(Dataset, job.dataset_id).deleted_at is None
    assert storage.object_exists(uri)


def test_retried_published_job_is_not_swept_using_original_creation_age(queued, monkeypatch):
    client, owner_id = _session_client()
    job_id, uri, old_created_at = _old_failed_job(owner_id, age_hours=100)

    _retry_without_eager(client, job_id, monkeypatch, published=True)

    # Three-day published backlog window: a 100-hour created_at would have been
    # swept before the retry timestamp fix.
    assert jobs.sweep_stale_jobs() == {"failed": [], "uploads_removed": 0}
    with session_scope() as session:
        job = session.get(AnalysisJob, job_id)
        assert job.status == JobStatus.QUEUED
        assert jobs._as_utc(job.created_at) == old_created_at
        assert job.config[jobs.PUBLISHED_CONFIG_KEY] is True
        assert jobs._attempt_queued_at(job) > jobs._now() - timedelta(minutes=1)
    assert storage.object_exists(uri)


def test_a_genuinely_stale_retried_job_is_swept_by_new_attempt_timestamp(queued, monkeypatch):
    client, owner_id = _session_client()
    job_id, uri, _old_created_at = _old_failed_job(owner_id, age_hours=5)
    _retry_without_eager(client, job_id, monkeypatch, published=False)

    # Age only the current attempt past the queued cutoff; created_at stays old.
    with session_scope() as session:
        job = session.get(AnalysisJob, job_id)
        config = dict(job.config or {})
        config[jobs.ATTEMPT_QUEUED_CONFIG_KEY] = (
            jobs._now() - timedelta(hours=2)
        ).isoformat()
        job.config = config
        dataset_id = job.dataset_id

    report = jobs.sweep_stale_jobs()

    assert report["failed"] == [job_id]
    assert report["uploads_removed"] == 1
    with session_scope() as session:
        job = session.get(AnalysisJob, job_id)
        assert job.status == JobStatus.FAILED
        assert "never reached a worker" in job.error_info["message"]
        assert job.retry_count == 1
        assert session.get(Dataset, dataset_id).deleted_at is not None
    assert not storage.object_exists(uri)


def test_repeated_retries_reset_the_attempt_timestamp_each_time(queued, monkeypatch):
    client, owner_id = _session_client()
    job_id, uri, _old_created_at = _old_failed_job(owner_id, age_hours=5)
    _retry_without_eager(client, job_id, monkeypatch, published=False)
    with session_scope() as session:
        first_stamp = _attempt_stamp(session.get(AnalysisJob, job_id))

    # Simulate the first retry failing after a long attempt, then retry again.
    old_attempt = jobs._now() - timedelta(hours=3)
    with session_scope() as session:
        job = session.get(AnalysisJob, job_id)
        job.status = JobStatus.FAILED
        job.error_info = {"message": "failed again", "status_code": 500}
        job.completed_at = jobs._now()
        config = dict(job.config or {})
        config[jobs.ATTEMPT_QUEUED_CONFIG_KEY] = old_attempt.isoformat()
        job.config = config

    _retry_without_eager(client, job_id, monkeypatch, published=False)

    with session_scope() as session:
        job = session.get(AnalysisJob, job_id)
        second_stamp = _attempt_stamp(job)
        assert job.status == JobStatus.QUEUED
        assert job.retry_count == 2
        assert second_stamp > first_stamp
        assert second_stamp > old_attempt + timedelta(hours=2)
        assert jobs.ATTEMPT_QUEUED_CONFIG_KEY in job.config
        assert jobs.PUBLISHED_CONFIG_KEY not in job.config

    assert jobs.sweep_stale_jobs() == {"failed": [], "uploads_removed": 0}
    assert storage.object_exists(uri)


def test_legacy_queued_row_without_attempt_timestamp_still_uses_created_at(queued):
    """Existing rows written before the attempt timestamp keep their old rules."""
    job_id, uri = _stranded_job(age_minutes=120, with_dataset=True)
    with session_scope() as session:
        job = session.get(AnalysisJob, job_id)
        assert jobs.ATTEMPT_QUEUED_CONFIG_KEY not in job.config

    assert jobs.sweep_stale_jobs()["failed"] == [job_id]
    assert not storage.object_exists(uri)


def test_only_a_failed_job_can_be_retried(queued):
    client = TestClient(app)
    completed_id = _post(client).json()["job_id"]

    resp = client.post(f"/api/jobs/{completed_id}/retry")
    assert resp.status_code == 409
    assert "Only a failed job" in resp.json()["detail"]

    cancelled_id, _uri = _stranded_job(age_minutes=5, owner_id=_owner_of(client))
    assert client.post(f"/api/jobs/{cancelled_id}/cancel").status_code == 200
    # A cancelled job lost its upload with it, so it cannot be retried either.
    assert client.post(f"/api/jobs/{cancelled_id}/retry").status_code == 409

    assert client.post(f"/api/jobs/{uuid.uuid4()}/retry").status_code == 404


# ---------------------------------------------------------------------------
# compare runs as a job too
# ---------------------------------------------------------------------------
def _compare(client):
    return client.post("/api/compare", files={
        "file_a": ("a.csv", CSV, "text/csv"),
        "file_b": ("b.csv", CSV, "text/csv"),
    })


def test_compare_queues_a_job_that_returns_both_analyses(queued):
    client = TestClient(app)
    resp = _compare(client)

    assert resp.status_code == 202
    job_id = resp.json()["job_id"]
    assert resp.headers["location"] == f"/api/jobs/{job_id}"

    state = client.get(f"/api/jobs/{job_id}").json()
    assert state["status"] == JobStatus.COMPLETED
    # The same CompareResponse the inline path returns.
    assert set(state["result"]) == {"result_a", "result_b", "diff"}
    assert "kpi_deltas" in state["result"]["diff"]

    with session_scope() as session:
        job = session.get(AnalysisJob, job_id)
        assert job.job_type == JobType.COMPARE
        uploads = job.config["uploads"]
        assert [u["filename"] for u in uploads] == ["a.csv", "b.csv"]
        # Each input is a real dataset, not just a URI in a config blob.
        datasets = session.query(Dataset).order_by(Dataset.created_at).all()
        assert [d.name for d in datasets] == ["a.csv", "b.csv"]
        assert {str(d.id) for d in datasets} == {u["dataset_id"] for u in uploads}

    for upload in uploads:
        assert storage.read_dataset_file(upload["uri"]) == CSV


def test_compare_without_a_numeric_metric_fails_with_the_inline_message(queued):
    client = TestClient(app)
    no_metric = b"Name,City\nA,X\nB,Y\n"
    resp = client.post("/api/compare", files={
        "file_a": ("a.csv", CSV, "text/csv"),
        "file_b": ("b.csv", no_metric, "text/csv"),
    })

    assert resp.status_code == 202
    state = client.get(f"/api/jobs/{resp.json()['job_id']}").json()
    assert state["status"] == JobStatus.FAILED
    assert state["result"] is None
    assert "usable numeric metric" in state["error"]["message"]
    assert state["error"]["status_code"] == 400


def test_a_refused_compare_publish_discards_both_uploads(queued, monkeypatch):
    def broker_down(job_id, job_type):
        raise RuntimeError("redis://broker is refusing connections")

    monkeypatch.setattr(jobs, "_enqueue", broker_down)
    assert _compare(TestClient(app)).status_code == 503

    with session_scope() as session:
        assert session.query(AnalysisJob).count() == 0
        assert session.query(Dataset).count() == 0
    # Neither stored input may outlive the request it was never accepted for.
    assert [p for p in (queued / "data").rglob("*") if p.is_file()] == []


# ---------------------------------------------------------------------------
# exports run as jobs too
# ---------------------------------------------------------------------------
def test_cleaned_csv_queues_and_can_be_downloaded(queued):
    client = TestClient(app)
    resp = client.post(
        "/api/export/cleaned-csv", files={"file": ("d.csv", CSV, "text/csv")}
    )

    assert resp.status_code == 202
    job_id = resp.json()["job_id"]
    state = client.get(f"/api/jobs/{job_id}").json()
    assert state["status"] == JobStatus.COMPLETED
    # An export's payload is a file, so it is not embedded in the poll.
    assert state["result"] is None
    assert state["content_type"] == "text/csv"
    assert state["download_url"] == f"/api/jobs/{job_id}/download"

    artifact = client.get(state["download_url"])
    assert artifact.status_code == 200
    assert artifact.headers["content-type"].startswith("text/csv")
    assert "flagged_as_unusual" in artifact.text.splitlines()[0]
    assert "duplicates_removed" in json.loads(artifact.headers["x-clean-summary"])

    with session_scope() as session:
        job = session.get(AnalysisJob, job_id)
        assert job.job_type == JobType.EXPORT_CLEANED_CSV
        assert session.get(Dataset, job.dataset_id) is not None


def test_the_report_exports_each_queue_and_download(queued):
    client = TestClient(app)
    analyze_id = _post(client).json()["job_id"]
    v2 = client.get(f"/api/jobs/{analyze_id}").json()["result"]["v2"]

    expected = {
        "pdf": ("application/pdf", b"%PDF"),
        "html": ("text/html", b"<!DOCTYPE html>"),
        "code": ("text/x-python", b"pandas"),
    }
    for fmt, (content_type, marker) in expected.items():
        resp = client.post(f"/api/export/{fmt}", json={"file_name": "d.csv", "v2": v2})
        assert resp.status_code == 202, fmt

        state = client.get(f"/api/jobs/{resp.json()['job_id']}").json()
        assert state["status"] == JobStatus.COMPLETED, fmt
        assert state["content_type"] == content_type, fmt

        artifact = client.get(state["download_url"])
        assert artifact.status_code == 200, fmt
        assert marker in artifact.content, fmt


def test_a_report_export_without_a_payload_is_still_a_400(queued):
    client = TestClient(app)
    assert client.post("/api/export/pdf", json={"file_name": "d.csv", "v2": {}}).status_code == 400

    # Nothing was queued, so a bad request cannot leave a row behind.
    with session_scope() as session:
        assert session.query(AnalysisJob).count() == 0


def test_the_download_endpoint_refuses_unknown_and_non_export_jobs(queued):
    client = TestClient(app)
    assert client.get(f"/api/jobs/{uuid.uuid4()}/download").status_code == 404

    # An analysis is polled, not downloaded; only an export has a file.
    analyze_id = _post(client).json()["job_id"]
    assert client.get(f"/api/jobs/{analyze_id}/download").status_code == 409


def test_the_sweep_removes_every_upload_of_a_comparison_job(queued, monkeypatch):
    client = TestClient(app)
    job_id = _compare(client).json()["job_id"]
    with session_scope() as session:
        job = session.get(AnalysisJob, job_id)
        job.status = JobStatus.QUEUED
        job.started_at = None
        job.completed_at = None
        stale_stamp = jobs._now() - timedelta(minutes=120)
        job.created_at = stale_stamp
        config = dict(job.config)
        config["published"] = True
        config[jobs.ATTEMPT_QUEUED_CONFIG_KEY] = stale_stamp.isoformat()
        job.config = config

    monkeypatch.setenv(jobs.STALE_PUBLISHED_QUEUED_ENV, "1")
    report = jobs.sweep_stale_jobs()

    assert report["failed"] == [job_id]
    assert report["uploads_removed"] == 2
    with session_scope() as session:
        job = session.get(AnalysisJob, job_id)
        assert job.status == JobStatus.FAILED
        # Both inputs are gone, so both dataset rows say so.
        for upload in job.config["uploads"]:
            assert session.get(Dataset, upload["dataset_id"]).deleted_at is not None
            assert not storage.object_exists(upload["uri"])


def test_retention_removes_an_exports_artifact_and_its_payload(queued):
    client = TestClient(app)
    analyze_id = _post(client).json()["job_id"]
    v2 = client.get(f"/api/jobs/{analyze_id}").json()["result"]["v2"]
    job_id = client.post(
        "/api/export/html", json={"file_name": "d.csv", "v2": v2}
    ).json()["job_id"]
    state = client.get(f"/api/jobs/{job_id}").json()
    assert state["status"] == JobStatus.COMPLETED

    _backdate(job_id)
    report = jobs.prune_finished_jobs()

    assert report["pruned"] == [job_id]
    # The artifact and the stored request payload are both removed.
    assert report["objects_removed"] == 2
    after = client.get(f"/api/jobs/{job_id}").json()
    assert after["status"] == JobStatus.COMPLETED
    assert after["download_url"] is None
    # Retention deleted the file, so the job is still finished but the
    # download says it is gone rather than 404ing as an unknown job.
    assert client.get(f"/api/jobs/{job_id}/download").status_code == 410


# ---------------------------------------------------------------------------
# combine and join run as jobs too
# ---------------------------------------------------------------------------
ORDERS = pd.DataFrame({
    "Customer ID": range(1000, 1030),
    "Order Date": pd.date_range("2024-01-01", periods=30, freq="D").astype(str),
    "Sales": [100 + i * 5 for i in range(30)],
}).to_csv(index=False).encode()

CUSTOMERS = pd.DataFrame({
    "Customer ID": range(1000, 1030),
    "Customer Segment": ["Consumer", "Corporate", "Home Office"] * 10,
}).to_csv(index=False).encode()


def _combined(client, names=("a.csv", "b.csv")):
    return client.post(
        "/api/analyze-combined",
        files=[("files", (name, CSV, "text/csv")) for name in names],
    )


def _joined(client):
    return client.post(
        "/api/analyze-joined",
        files=[
            ("files", ("orders.csv", ORDERS, "text/csv")),
            ("files", ("customers.csv", CUSTOMERS, "text/csv")),
        ],
    )


def test_the_queue_dispatches_each_job_type_to_its_task(monkeypatch):
    import app.tasks as tasks

    calls = []

    def stub(name):
        class Stub:
            def delay(self, job_id):
                calls.append((name, job_id))

        return Stub()

    for name in ("run_analysis", "run_compare", "run_combined", "run_joined", "run_export"):
        monkeypatch.setattr(tasks, name, stub(name))

    expected = {
        JobType.ANALYZE: "run_analysis",
        JobType.COMPARE: "run_compare",
        JobType.ANALYZE_COMBINED: "run_combined",
        JobType.ANALYZE_JOINED: "run_joined",
        JobType.EXPORT_PDF: "run_export",
    }
    for index, (job_type, task_name) in enumerate(expected.items()):
        jobs._enqueue(f"job-{index}", job_type)
        assert calls[-1] == (task_name, f"job-{index}")


def test_combined_queues_one_dataset_per_upload(queued):
    client = TestClient(app)
    resp = _combined(client)

    assert resp.status_code == 202
    job_id = resp.json()["job_id"]
    state = client.get(f"/api/jobs/{job_id}").json()
    assert state["status"] == JobStatus.COMPLETED

    with session_scope() as session:
        job = session.get(AnalysisJob, job_id)
        assert job.job_type == JobType.ANALYZE_COMBINED
        uploads = job.config["uploads"]
        assert [u["filename"] for u in uploads] == ["a.csv", "b.csv"]
        assert job.config["filenames"] == ["a.csv", "b.csv"]
        # The single foreign key names the first input.
        assert job.dataset_id == uploads[0]["dataset_id"]
        datasets = session.query(Dataset).order_by(Dataset.created_at).all()
        assert [d.name for d in datasets] == ["a.csv", "b.csv"]
        assert {str(d.id) for d in datasets} == {u["dataset_id"] for u in uploads}
        assert {d.owner_id for d in datasets} == {job.owner_id}
        assert all(d.deleted_at is None for d in datasets)

    for upload in uploads:
        assert storage.read_dataset_file(upload["uri"]) == CSV
    assert state["result"]["source_files"] == ["a.csv", "b.csv"]


def test_joined_queues_exactly_two_uploads(queued):
    client = TestClient(app)
    resp = _joined(client)

    assert resp.status_code == 202
    job_id = resp.json()["job_id"]
    state = client.get(f"/api/jobs/{job_id}").json()
    assert state["status"] == JobStatus.COMPLETED

    with session_scope() as session:
        job = session.get(AnalysisJob, job_id)
        assert job.job_type == JobType.ANALYZE_JOINED
        uploads = job.config["uploads"]
        assert [u["filename"] for u in uploads] == ["orders.csv", "customers.csv"]
        assert job.dataset_id == uploads[0]["dataset_id"]
        datasets = session.query(Dataset).order_by(Dataset.created_at).all()
        assert [d.name for d in datasets] == ["orders.csv", "customers.csv"]
        assert {d.owner_id for d in datasets} == {job.owner_id}

    result = state["result"]
    assert result["source_files"] == ["orders.csv", "customers.csv"]
    assert result["join_info"]["key_in_fact_file"] == "Customer ID"
    assert result["join_info"]["matched_rows"] == result["join_info"]["total_rows"]
    assert "Customer Segment" in result["semantic_roles"]


def test_the_combined_job_returns_the_inline_payload(queued):
    from app.main import _analyze_combined_sync, _sanitize_json

    client = TestClient(app)
    job_id = _combined(client).json()["job_id"]
    queued_payload = client.get(f"/api/jobs/{job_id}").json()["result"]
    inline_payload = _sanitize_json(_analyze_combined_sync([("a.csv", CSV), ("b.csv", CSV)]))

    assert queued_payload == inline_payload
    # The whole analysis contract, not just the fields this test names.
    for field in (
        "detected_columns",
        "detection_confidence",
        "unmapped_columns",
        "kpis",
        "monthly_trend",
        "breakdowns",
        "insights",
        "source_files",
        "domain",
        "domain_confidence",
        "semantic_roles",
        "analyses",
        "v2",
    ):
        assert field in queued_payload, field


def test_the_joined_job_returns_the_inline_contract(queued):
    client = TestClient(app)
    job_id = _joined(client).json()["job_id"]
    result = client.get(f"/api/jobs/{job_id}").json()["result"]

    for field in (
        "detected_columns",
        "detection_confidence",
        "unmapped_columns",
        "kpis",
        "monthly_trend",
        "breakdowns",
        "insights",
        "source_files",
        "domain",
        "domain_confidence",
        "semantic_roles",
        "analyses",
        "v2",
        "join_info",
    ):
        assert field in result, field


def test_a_join_the_inline_path_rejects_fails_with_that_status_and_message(queued):
    client = TestClient(app)
    resp = client.post(
        "/api/analyze-joined",
        files=[
            ("files", ("a.csv", CSV, "text/csv")),
            ("files", ("customers.csv", CUSTOMERS, "text/csv")),
        ],
    )

    assert resp.status_code == 202
    state = client.get(f"/api/jobs/{resp.json()['job_id']}").json()
    assert state["status"] == JobStatus.FAILED
    assert state["result"] is None
    assert state["error"]["status_code"] == 400
    assert "shared between these two files" in state["error"]["message"]


def test_an_unexpected_combined_failure_uses_the_generic_message(queued, monkeypatch):
    import app.main as main_module

    def boom(_uploads):
        raise RuntimeError("pandas fell over")

    monkeypatch.setattr(main_module, "_analyze_combined_sync", boom)
    client = TestClient(app)
    job_id = _combined(client).json()["job_id"]

    state = client.get(f"/api/jobs/{job_id}").json()
    assert state["status"] == JobStatus.FAILED
    assert state["error"] == {
        "message": "The combined analysis failed unexpectedly. Please try again.",
        "status_code": 500,
    }


def test_a_duplicate_combined_message_does_not_run_the_job_twice(queued):
    from app.tasks import run_combined

    client = TestClient(app)
    job_id = _combined(client).json()["job_id"]

    assert run_combined.delay(job_id).get() == {"job_id": job_id, "status": "missing"}
    with session_scope() as session:
        job = session.get(AnalysisJob, job_id)
        assert job.status == JobStatus.COMPLETED
        assert job.retry_count == 0


def test_a_refused_combined_publish_discards_every_upload(queued, monkeypatch):
    def broker_down(job_id, job_type):
        raise RuntimeError("redis://broker is refusing connections")

    monkeypatch.setattr(jobs, "_enqueue", broker_down)
    assert _combined(TestClient(app)).status_code == 503

    with session_scope() as session:
        assert session.query(AnalysisJob).count() == 0
        assert session.query(Dataset).count() == 0
    assert [p for p in (queued / "data").rglob("*") if p.is_file()] == []


def test_cancelling_a_combined_job_removes_every_input(queued):
    client, owner_id = _session_client()
    job_id, uploads = _queued_multi_input(
        job_type=JobType.ANALYZE_COMBINED, owner_id=owner_id
    )

    resp = client.post(f"/api/jobs/{job_id}/cancel")

    assert resp.json()["status"] == JobStatus.CANCELLED
    with session_scope() as session:
        for upload in uploads:
            assert not storage.object_exists(upload["uri"])
            assert session.get(Dataset, upload["dataset_id"]).deleted_at is not None


def test_retention_prunes_every_input_of_a_combined_job(queued):
    client = TestClient(app)
    job_id = _combined(client).json()["job_id"]
    with session_scope() as session:
        uploads = session.get(AnalysisJob, job_id).config["uploads"]

    _backdate(job_id)
    report = jobs.prune_finished_jobs()

    assert report == {"pruned": [job_id], "objects_removed": 3}
    assert [u for u in uploads if storage.object_exists(u["uri"])] == []
    with session_scope() as session:
        for upload in uploads:
            assert session.get(Dataset, upload["dataset_id"]).deleted_at is not None


def test_the_sweep_removes_every_upload_of_a_combined_job(queued, monkeypatch):
    client = TestClient(app)
    job_id = _combined(client).json()["job_id"]
    with session_scope() as session:
        job = session.get(AnalysisJob, job_id)
        job.status = JobStatus.QUEUED
        job.started_at = None
        job.completed_at = None
        job.result_reference = None
        stale_stamp = jobs._now() - timedelta(minutes=120)
        job.created_at = stale_stamp
        config = dict(job.config)
        config["published"] = True
        config[jobs.ATTEMPT_QUEUED_CONFIG_KEY] = stale_stamp.isoformat()
        job.config = config

    monkeypatch.setenv(jobs.STALE_PUBLISHED_QUEUED_ENV, "1")
    report = jobs.sweep_stale_jobs()

    assert report["failed"] == [job_id]
    assert report["uploads_removed"] == 2
    with session_scope() as session:
        job = session.get(AnalysisJob, job_id)
        assert job.status == JobStatus.FAILED
        for upload in job.config["uploads"]:
            assert session.get(Dataset, upload["dataset_id"]).deleted_at is not None
            assert not storage.object_exists(upload["uri"])


def _failed_combined(owner_id: str | None = None) -> tuple[str, list[dict]]:
    """A failed combined job that still holds both of its inputs."""
    job_id, uploads = _queued_multi_input(
        job_type=JobType.ANALYZE_COMBINED, owner_id=owner_id
    )
    with session_scope() as session:
        job = session.get(AnalysisJob, job_id)
        job.status = JobStatus.FAILED
        job.error_info = {"message": "The combined analysis failed.", "status_code": 500}
        job.completed_at = jobs._now()
    return job_id, uploads


def test_retrying_a_combined_job_republishes_its_type_and_inputs(queued):
    client, owner_id = _session_client()
    job_id, uploads = _failed_combined(owner_id=owner_id)

    resp = client.post(f"/api/jobs/{job_id}/retry")

    assert resp.status_code == 202
    state = client.get(f"/api/jobs/{job_id}").json()
    assert state["status"] == JobStatus.COMPLETED
    assert state["result"]["source_files"] == ["a.csv", "b.csv"]
    with session_scope() as session:
        job = session.get(AnalysisJob, job_id)
        assert job.job_type == JobType.ANALYZE_COMBINED
        assert job.retry_count == 1
        # The same stored inputs, not copies.
        assert job.config["uploads"] == uploads


def test_retrying_a_combined_job_with_a_missing_input_is_a_conflict(queued):
    client, owner_id = _session_client()
    job_id, uploads = _failed_combined(owner_id=owner_id)
    assert storage.delete_object(uploads[1]["uri"])

    resp = client.post(f"/api/jobs/{job_id}/retry")

    assert resp.status_code == 409
    assert "no longer available" in resp.json()["detail"]
    with session_scope() as session:
        assert session.get(AnalysisJob, job_id).status == JobStatus.FAILED


def test_a_combined_upload_without_a_filename_falls_back_to_upload_csv(queued):
    """A multipart part with no filename must not become ``Path(None)``."""
    import asyncio
    import io

    from fastapi import UploadFile

    from app.main import analyze_combined

    from starlette.requests import Request

    token = client_session.new_token()
    client_session.ensure_owner(client_session.owner_id_for_token(token))
    request = Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/api/analyze-combined",
            "query_string": b"",
            "headers": [(b"cookie", f"{client_session.COOKIE_NAME}={token}".encode())],
            "scheme": "http",
            "server": ("testserver", 80),
            "client": ("testclient", 50000),
        }
    )
    files = [
        UploadFile(file=io.BytesIO(CSV), filename=None) for _ in range(2)
    ]
    response = asyncio.run(analyze_combined(request=request, files=files))
    body = json.loads(response.body)

    assert response.status_code == 202
    with session_scope() as session:
        assert session.get(AnalysisJob, body["job_id"]).config["filenames"] == [
            "upload.csv",
            "upload.csv",
        ]
    client = TestClient(app)
    client.cookies.set(client_session.COOKIE_NAME, token)
    state = client.get(f"/api/jobs/{body['job_id']}").json()
    assert state["status"] == JobStatus.COMPLETED
    assert state["result"]["source_files"] == ["upload.csv", "upload.csv"]
