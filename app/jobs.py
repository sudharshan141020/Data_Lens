"""
Analysis jobs: the queued execution path for ``/api/analyze`` (Phase 4).

Two modes, read per request from ``DATALENS_ANALYZE_MODE``:

``inline`` (the default)
    The API process runs the analysis while the request waits, exactly as it did
    before this module existed. A laptop, the Render deployment (which has no
    Redis) and the whole test suite use this, so nothing changes unless the mode
    is switched on.

``celery``
    The upload is written to object storage, an ``AnalysisJob`` row is created,
    the job id is published to the worker, and the request answers 202 with that
    id. ``GET /api/jobs/{id}`` then reports status, progress, stage, an error,
    and — once completed — the analysis payload.

The *row* is what the client polls, not the Celery result backend. The API and
the worker are separate processes, so the database is the only place both can
see; the result backend also expires its entries and carries no progress or
stage to report.

Publishing can fail — the broker is down, Redis refuses a write, the connection
drops. A row committed but never published would sit ``queued`` forever: no
worker will pick it up and the client never received its id. So a publish error
discards the row (only while it is still ``queued``) and its stored upload, and
raises ``QueueUnavailable``, which ``/api/analyze`` answers as a 503: nothing was
accepted, so retrying is safe. If a worker already claimed the row before the
error surfaced, the publish did land; the job is returned as accepted instead of
throwing work in progress away.

``AnalysisJob.owner_id`` is NOT NULL (the model was written before anonymous
use was considered) and authentication is Phase 7. Until then every queued job
is owned by one well-known local account whose password hash can never verify,
so the row is valid without inventing a per-request user.

Nothing here holds a dataset or a result payload: the upload and the result are
objects, and the row keeps a URI, a size and a SHA-256.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import uuid
from datetime import UTC, datetime

from sqlalchemy import delete, select

from app import storage
from app.database import session_scope
from app.models import STAGES, AnalysisJob, JobStatus, JobType, User

logger = logging.getLogger(__name__)

MODE_ENV = "DATALENS_ANALYZE_MODE"
INLINE = "inline"
CELERY = "celery"

# One owner for everything created without an account. The stored hash is not a
# valid password hash, so no login can ever authenticate as this user; Phase 7
# authentication adds real owners and this stays the anonymous bucket.
ANONYMOUS_EMAIL = "anonymous@datalens.local"
_ANONYMOUS_PASSWORD_HASH = "!anonymous-no-login"

RESULT_NAMESPACE = "results"


class QueueUnavailable(RuntimeError):
    """The job could not be handed to the queue; nothing was accepted.

    Raised after the row and the upload have been removed again, so the caller
    can answer 503 and the client can retry without leaving a stranded job or an
    orphaned file behind.
    """


# What the client is told to wait between polls. One second is enough to feel
# live without turning polling into a load source.
POLL_AFTER_SECONDS = 1.0


def analyze_mode() -> str:
    """Which execution path /api/analyze should use in this process."""
    value = os.environ.get(MODE_ENV, INLINE).strip().lower()
    return CELERY if value in {"celery", "async", "queued", "queue"} else INLINE


def _now() -> datetime:
    return datetime.now(tz=UTC)


# ---------------------------------------------------------------------------
# Creating a job
# ---------------------------------------------------------------------------


def _anonymous_owner_id() -> str:
    """The id of the anonymous owner, created once on first use."""
    with session_scope() as session:
        user = session.execute(
            select(User).where(User.email == ANONYMOUS_EMAIL)
        ).scalar_one_or_none()
        if user is None:
            user = User(email=ANONYMOUS_EMAIL, password_hash=_ANONYMOUS_PASSWORD_HASH)
            session.add(user)
            session.flush()
        return str(user.id)


def _enqueue(job_id: str) -> None:
    """Publish the task for an already-committed row."""
    # Imported here, not at module scope: app.tasks builds the Celery app, and
    # importing it while app.main is still importing this module would be a
    # circular import at API startup.
    from app.tasks import run_analysis

    run_analysis.delay(job_id)


def _discard_unpublished(job_id: str, upload_uri: str) -> AnalysisJob | None:
    """Undo an accepted job whose publish failed.

    The delete is conditional on the row still being ``queued``: a publish can
    report an error (a dropped connection) after the message actually reached
    the broker, and in that case a worker has set ``processing`` and is the one
    that must finish. Such a row is returned so the request can still answer
    202; a row that is still queued is deleted, then its upload is removed.

    The row goes before the file: a worker that picks the message up now finds
    no row, ``claim`` raises ``LookupError`` and the task drops without ever
    reading the upload.
    """
    with session_scope() as session:
        removed = session.execute(
            delete(AnalysisJob)
            .where(AnalysisJob.id == str(job_id), AnalysisJob.status == JobStatus.QUEUED)
            .execution_options(synchronize_session=False)
        ).rowcount
        if not removed:
            job = session.get(AnalysisJob, str(job_id))
            if job is None:
                return None
            session.expunge(job)
            return job

    try:
        storage.delete_object(upload_uri)
    except Exception:  # noqa: BLE001 - the job is already gone; a stray file is not a 500
        logger.warning(
            "could not remove the upload %s for unpublishable job %s",
            upload_uri,
            job_id,
            exc_info=True,
        )
    return None


def enqueue_analysis(raw: bytes, filename: str, column_overrides: str | None) -> AnalysisJob:
    """Store the upload, create the job row, and publish it to the worker.

    The order matters: the upload and the row are committed before the task is
    published, because a worker can pick the task up the instant it is queued
    and must find a row (and a file) that already exist.
    """
    owner_id = _anonymous_owner_id()
    job_id = str(uuid.uuid4())

    upload_uri = storage.storage_uri_for_upload(filename, owner_id, job_id)
    storage.write_dataset_file(upload_uri, raw, len(raw))

    job = AnalysisJob(
        id=job_id,
        owner_id=owner_id,
        job_type=JobType.ANALYZE,
        status=JobStatus.QUEUED,
        progress=0,
        current_stage=STAGES[JobStatus.QUEUED],
        config={
            "filename": filename,
            "column_overrides": column_overrides,
            "upload_uri": upload_uri,
        },
    )
    with session_scope() as session:
        session.add(job)

    try:
        _enqueue(job_id)
    except Exception as exc:  # noqa: BLE001 - every publish failure means the same thing here
        # Without this the committed row would stay queued forever: the client
        # gets an error and never sees an id, and no worker ever claims it.
        logger.warning("could not publish analysis job %s; discarding it", job_id, exc_info=True)
        running = _discard_unpublished(job_id, upload_uri)
        if running is not None:
            return running
        raise QueueUnavailable(
            "The analysis queue is unavailable, so the upload was not accepted. Please try again."
        ) from exc
    return job


# ---------------------------------------------------------------------------
# Worker side
# ---------------------------------------------------------------------------


def claim(job_id: str) -> dict:
    """Mark a queued job as processing and return its config.

    Raises ``LookupError`` when the row does not exist (removed between publish
    and pickup), so the task can drop work instead of retrying forever.
    """
    with session_scope() as session:
        job = session.get(AnalysisJob, str(job_id))
        if job is None:
            raise LookupError(f"No analysis job {job_id}")
        job.status = JobStatus.PROCESSING
        job.started_at = _now()
        job.current_stage = "Loading dataset"
        job.progress = 10
        return dict(job.config or {})


def complete(job_id: str, result: dict) -> None:
    """Store the finished payload and mark the job completed.

    ``result`` must already be JSON-safe (the task sanitises it with the same
    NaN/numpy handler every other response uses); ``allow_nan=False`` here means
    an unsanitised value fails loudly in the worker instead of writing a payload
    the polling client cannot parse.
    """
    payload = json.dumps(result, allow_nan=False).encode("utf-8")
    uri = storage.store_object(
        RESULT_NAMESPACE, f"{job_id}.json", payload, content_type="application/json"
    )
    reference = {
        "uri": uri,
        "size": len(payload),
        "sha256": hashlib.sha256(payload).hexdigest(),
    }
    with session_scope() as session:
        job = session.get(AnalysisJob, str(job_id))
        if job is None:
            logger.warning("analysis job %s vanished before its result was recorded", job_id)
            return
        job.result_reference = reference
        job.status = JobStatus.COMPLETED
        job.progress = 100
        job.current_stage = STAGES[JobStatus.COMPLETED]
        job.completed_at = _now()
        job.error_info = None


def fail(job_id: str, message: str, status_code: int = 500) -> None:
    """Record a user-safe failure. The worker logs the rest."""
    with session_scope() as session:
        job = session.get(AnalysisJob, str(job_id))
        if job is None:
            return
        job.status = JobStatus.FAILED
        job.error_info = {"message": message, "status_code": int(status_code)}
        job.current_stage = STAGES[JobStatus.FAILED]
        job.completed_at = _now()


# ---------------------------------------------------------------------------
# Client side
# ---------------------------------------------------------------------------


def get_job(job_id: str) -> AnalysisJob | None:
    """One job row, detached from the session that read it."""
    with session_scope() as session:
        job = session.get(AnalysisJob, str(job_id))
        if job is None:
            return None
        session.expunge(job)
        return job


def _read_result(reference: dict) -> dict:
    raw = storage.read_object(reference["uri"], reference.get("sha256"))
    return json.loads(raw)


def job_state(job: AnalysisJob) -> dict:
    """The polling payload for one job: status, progress, error, and result."""
    state = {
        "job_id": str(job.id),
        "status": job.status,
        "progress": float(job.progress or 0),
        "stage": job.current_stage or STAGES.get(job.status, job.status),
        "error": dict(job.error_info) if job.error_info else None,
        "result": None,
        "poll_after_seconds": POLL_AFTER_SECONDS,
    }
    if job.status == JobStatus.COMPLETED and job.result_reference:
        try:
            state["result"] = _read_result(dict(job.result_reference))
        except (FileNotFoundError, ValueError, KeyError):
            # The row says completed but the object is gone (pruned, or the
            # backend lost it). Say so rather than answering "completed" with no
            # result, which a polling client would wait on forever. The URI
            # stays in the log, not in an unauthenticated response.
            logger.warning(
                "completed job %s has no readable result at %s",
                job.id,
                (job.result_reference or {}).get("uri"),
                exc_info=True,
            )
            state["error"] = {"message": "The stored result could not be read."}
    return state
