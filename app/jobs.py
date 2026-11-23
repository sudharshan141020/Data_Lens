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

A crash cannot be prevented, only found afterwards: an API process killed
between the row commit and the publish leaves a queued row no message will ever
reach, and a worker killed mid-analysis leaves a ``processing`` row nobody will
finish. ``sweep_stale_jobs`` is the recovery half — it fails rows that have been
``queued`` or ``processing`` past a configurable cutoff and deletes the upload
they were holding. It is run periodically by the worker's beat schedule
(``app.tasks.sweep_stale_jobs``).

The sweep distinguishes the two kinds of queued row. One whose task never
reached the broker can never run, so it is failed after a short cutoff. One that
*was* published and is only waiting behind other jobs is legitimate backlog:
with up to 100 accepted jobs, two workers and a one-hour task limit, a job can
wait around 50 hours before it even starts, so that row gets a much longer
window (72h by default) and is failed only when the queue has evidently stopped
consuming it. ``enqueue_analysis`` records ``published`` in the row's ``config``
after the broker accepts the task, which is what tells the sweep the difference
(the row's only other signal, its status, is ``queued`` in both cases).

Only a ``queued`` row can be claimed. A message that arrives after the job
stopped being runnable — the sweep failed it and deleted its upload, a duplicate
delivery arrived after the first worker finished, or it was cancelled — is
dropped instead of turned into work against a file that may no longer exist.

``AnalysisJob.owner_id`` is NOT NULL (the model was written before anonymous
use was considered) and authentication is Phase 7. Until then every queued job
is owned by one well-known local account whose password hash can never verify,
so the row is valid without inventing a per-request user.

Nothing here holds a dataset or a result payload: the upload and the result are
objects, and the row keeps a URI, a size and a SHA-256. `prune_finished_jobs`
deletes those objects once a finished job is past the retention window (the row
stays as the client's record), so storage does not grow with every upload.

An accepted upload also gets a ``Dataset`` row — owner, original name, format,
size and the storage location of the file the job will read — and the job points
at it with ``AnalysisJob.dataset_id``. The two are written in one commit, so a
queued job always names a real dataset. A job the broker refuses takes its
dataset row with it, and when the upload's file is deleted (the stale sweep, or
retention) the dataset's ``deleted_at`` is stamped, so the row never claims a
file that is no longer there.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import PurePath

from sqlalchemy import delete, func, select, update

from app import storage
from app.database import session_scope
from app.models import STAGES, AnalysisJob, Dataset, JobStatus, JobType, User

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

STALE_QUEUED_ENV = "DATALENS_STALE_QUEUED_MINUTES"
STALE_PUBLISHED_QUEUED_ENV = "DATALENS_STALE_PUBLISHED_QUEUED_HOURS"
STALE_PROCESSING_ENV = "DATALENS_STALE_PROCESSING_MINUTES"

# A queued row whose task was never published cannot ever run, so it is failed
# quickly. A queued row that *was* published is legitimate backlog: this design
# accepts up to 100 jobs and runs them as resources allow, so at two workers and
# a one-hour task limit it can wait ~50 hours before starting. Failing it at 60
# minutes would throw away an accepted job and delete its upload while the
# message was still in the broker. The published window is therefore long (three
# days); raise it if a deployment routinely queues more work than that. The
# processing cutoff is longer than CELERY_TASK_TIME_LIMIT (3600s by default): a
# job still ``processing`` after it cannot still be running, so its worker is
# gone.
DEFAULT_STALE_QUEUED_MINUTES = 60.0
DEFAULT_STALE_PUBLISHED_QUEUED_HOURS = 72.0
DEFAULT_STALE_PROCESSING_MINUTES = 90.0

# The sweep's failure messages: a queued row no worker received, a published row
# the queue stopped consuming, and a worker that stopped responding.
STALE_QUEUED_AFTER_PUBLISH_MESSAGE = (
    "This analysis waited too long in the queue, so it was stopped. Please upload the file again."
)

STALE_MESSAGES = {
    JobStatus.QUEUED: (
        "This analysis never reached a worker, so it was stopped. Please upload the file again."
    ),
    JobStatus.PROCESSING: (
        "The worker stopped responding while running this analysis, so it was stopped. "
        "Please upload the file again."
    ),
}

# Where enqueue_analysis records that the broker accepted the task (see
# _mark_published). The sweep uses it to tell backlog from a stranded row.
PUBLISHED_CONFIG_KEY = "published"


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


def _file_format(filename: str) -> str:
    """The upload's format, as its Dataset row records it: the lower-case suffix.

    The worker decides whether a format is supported, not this path, so a queued
    upload can arrive with any extension (and fails the job later). Its dataset
    row records what actually came in rather than refusing the file here.
    """
    return PurePath(str(filename)).suffix.lower().lstrip(".") or "unknown"


def _enqueue(job_id: str) -> None:
    """Publish the task for an already-committed row."""
    # Imported here, not at module scope: app.tasks builds the Celery app, and
    # importing it while app.main is still importing this module would be a
    # circular import at API startup.
    from app.tasks import run_analysis

    run_analysis.delay(job_id)


def _discard_unpublished(job_id: str, upload_uri: str, dataset_id: str) -> AnalysisJob | None:
    """Undo an accepted job whose publish failed.

    The delete is conditional on the row still being ``queued``: a publish can
    report an error (a dropped connection) after the message actually reached
    the broker, and in that case a worker has set ``processing`` and is the one
    that must finish. Such a row is returned so the request can still answer
    202; a row that is still queued is deleted with the dataset it named, then
    its upload is removed.

    The rows go before the file: a worker that picks the message up now finds
    no job, ``claim`` raises ``LookupError`` and the task drops without ever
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
        # Nothing was accepted, so the dataset row goes too: an upload with no
        # job would be an orphan only retention could find.
        session.execute(
            delete(Dataset)
            .where(Dataset.id == str(dataset_id))
            .execution_options(synchronize_session=False)
        )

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
    """Store the upload, create the dataset and job rows, and publish the job.

    The order matters: the upload and both rows are committed before the task is
    published, because a worker can pick the task up the instant it is queued
    and must find a job whose dataset names a file that already exists.
    """
    owner_id = _anonymous_owner_id()
    job_id = str(uuid.uuid4())
    dataset_id = str(uuid.uuid4())

    upload_uri = storage.storage_uri_for_upload(filename, owner_id, job_id)
    storage.write_dataset_file(upload_uri, raw, len(raw))

    dataset = Dataset(
        id=dataset_id,
        owner_id=owner_id,
        # Until Phase 7 names uploads, the filename the user chose is the name.
        name=filename,
        original_filename=filename,
        file_format=_file_format(filename),
        storage_uri=upload_uri,
        size_bytes=len(raw),
        metadata_={"column_overrides": column_overrides},
    )
    job = AnalysisJob(
        id=job_id,
        owner_id=owner_id,
        dataset_id=dataset_id,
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
    # One commit for both rows: a job never names a dataset that does not exist,
    # and a dataset never outlives a job that was never accepted.
    with session_scope() as session:
        session.add(dataset)
        session.add(job)

    try:
        _enqueue(job_id)
    except Exception as exc:  # noqa: BLE001 - every publish failure means the same thing here
        # Without this the committed row would stay queued forever: the client
        # gets an error and never sees an id, and no worker ever claims it.
        logger.warning("could not publish analysis job %s; discarding it", job_id, exc_info=True)
        running = _discard_unpublished(job_id, upload_uri, dataset_id)
        if running is not None:
            return running
        raise QueueUnavailable(
            "The analysis queue is unavailable, so the upload was not accepted. Please try again."
        ) from exc
    _mark_published(job_id)
    return job


def _mark_published(job_id: str) -> None:
    """Record that the task reached the broker.

    The sweep uses this to tell a queued row no message will ever reach from one
    that is simply waiting behind other jobs; without it both look identical and
    a busy queue would be swept as if it were broken. It has to be a separate
    write because the row must exist *before* the publish (a worker can take the
    message instantly), so its creation cannot know the outcome.

    Best effort: the job is already published and a worker will claim it. If this
    write fails, the row looks unpublished and the short cutoff applies — log it
    rather than fail a request for a job the queue accepted.
    """
    try:
        with session_scope() as session:
            job = session.get(AnalysisJob, str(job_id))
            if job is None:
                return
            config = dict(job.config or {})
            config[PUBLISHED_CONFIG_KEY] = True
            job.config = config
    except Exception:  # noqa: BLE001 - the job is published either way
        logger.warning("could not record the publish of analysis job %s", job_id, exc_info=True)


# ---------------------------------------------------------------------------
# Worker side
# ---------------------------------------------------------------------------


def claim(job_id: str) -> dict:
    """Mark a queued job as processing and return its config.

    Only a ``queued`` row is claimable. A message can arrive after the job
    stopped being runnable — the stale sweep failed it and deleted its upload, a
    duplicate delivery arrived after the first worker finished, or it was
    cancelled — and such a message must be dropped, not turned into work against
    a file that may already be gone.

    Raises ``LookupError`` when the row does not exist or is no longer queued,
    so the task drops the message instead of retrying forever.
    """
    now = _now()
    with session_scope() as session:
        job = session.get(AnalysisJob, str(job_id))
        if job is None:
            raise LookupError(f"No analysis job {job_id}")
        config = dict(job.config or {})
        # Conditional update, so a sweep that failed the row after the read
        # above (or another delivery that claimed it) is not overwritten.
        changed = session.execute(
            update(AnalysisJob)
            .where(AnalysisJob.id == str(job_id), AnalysisJob.status == JobStatus.QUEUED)
            .values(
                status=JobStatus.PROCESSING,
                started_at=now,
                current_stage="Loading dataset",
                progress=10,
                updated_at=now,
            )
            .execution_options(synchronize_session=False)
        ).rowcount
        if not changed:
            raise LookupError(f"Analysis job {job_id} is {job.status}, not queued")
        return config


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
# Recovering jobs that no process is working on any more
# ---------------------------------------------------------------------------


def _number_from_env(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        logger.warning("%s=%r is not a number; using %s", name, raw, default)
        return default
    return value if value > 0 else default


def stale_after(status: str, published: bool = False) -> timedelta:
    """How long a job may sit in ``status`` before it is considered abandoned.

    ``published`` separates a queued row whose task never reached the broker
    (short cutoff: nothing will ever run it) from one that is waiting behind
    other jobs (long cutoff: the queue is simply busy).
    """
    if status == JobStatus.PROCESSING:
        minutes = _number_from_env(STALE_PROCESSING_ENV, DEFAULT_STALE_PROCESSING_MINUTES)
        return timedelta(minutes=minutes)
    if published:
        hours = _number_from_env(STALE_PUBLISHED_QUEUED_ENV, DEFAULT_STALE_PUBLISHED_QUEUED_HOURS)
        return timedelta(hours=hours)
    return timedelta(minutes=_number_from_env(STALE_QUEUED_ENV, DEFAULT_STALE_QUEUED_MINUTES))


def _as_utc(value: datetime | None) -> datetime | None:
    """SQLite returns the stored timestamps naive; compare them as UTC."""
    if value is None:
        return None
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _mark_dataset_deleted(session, dataset_id: str | None, when: datetime) -> None:
    """Note on the upload's dataset that its stored file is gone.

    ``storage_uri`` stays as the record of what was stored (the column is NOT
    NULL), so ``deleted_at`` is what tells a later reader the file no longer
    exists rather than leaving a row that promises a readable upload.
    """
    if not dataset_id:
        return
    dataset = session.get(Dataset, str(dataset_id))
    if dataset is not None and dataset.deleted_at is None:
        dataset.deleted_at = when


def _delete_objects(objects: list[tuple[str, str]]) -> int:
    """Best-effort removal of stored objects, returning how many were deleted.

    The rows are already updated when this runs, so a storage error must not turn
    finished bookkeeping into a failed job; it is logged, and a missing object is
    simply not counted (deleting one is a no-op).
    """
    removed = 0
    for job_id, uri in objects:
        try:
            removed += 1 if storage.delete_object(uri) else 0
        except Exception:  # noqa: BLE001 - the row is already updated
            logger.warning("could not remove %s of job %s", uri, job_id, exc_info=True)
    return removed


def sweep_stale_jobs(now: datetime | None = None) -> dict:
    """Fail abandoned jobs and delete the uploads they are holding on to.

    A ``queued`` row is stale when nobody claimed it before the queued cutoff
    (the API died between the commit and the publish, or the broker lost the
    message). A ``processing`` row is stale when its worker started it before
    the processing cutoff and never finished (the worker was killed, or the row
    was orphaned). Either way no process will ever move the row again, so it
    would stay pollable forever and its upload would be kept for nothing.

    Each row is failed with a conditional ``UPDATE ... WHERE status = <status
    read>``, so a worker that claims the job between the read and the write is
    not failed after the fact. An upload is removed only for a row this sweep
    actually failed, and the dataset row that named it is marked deleted in the
    same write; a delete that races another sweep is harmless (deleting a
    missing object is a no-op).

    Returns ``{"failed": [job ids], "uploads_removed": n}`` so the task (and a
    test) can report what happened.
    """
    now = now or _now()
    failed: list[str] = []
    uploads: list[tuple[str, str]] = []

    with session_scope() as session:
        candidates = session.execute(
            select(AnalysisJob).where(
                AnalysisJob.status.in_([JobStatus.QUEUED, JobStatus.PROCESSING])
            )
        ).scalars().all()

        for job in candidates:
            status = job.status
            published = status == JobStatus.QUEUED and bool(
                dict(job.config or {}).get(PUBLISHED_CONFIG_KEY)
            )
            # A queued job is judged by when it was created; a processing job by
            # when its worker started (falling back to created_at for a row that
            # predates claim setting started_at).
            reference = job.started_at if status == JobStatus.PROCESSING else job.created_at
            reference = _as_utc(reference or job.created_at or job.updated_at)
            if reference is None or now - reference < stale_after(status, published):
                continue

            message = STALE_QUEUED_AFTER_PUBLISH_MESSAGE if published else STALE_MESSAGES[status]
            changed = session.execute(
                update(AnalysisJob)
                .where(AnalysisJob.id == job.id, AnalysisJob.status == status)
                .values(
                    status=JobStatus.FAILED,
                    error_info={"message": message, "status_code": 504},
                    current_stage=STAGES[JobStatus.FAILED],
                    completed_at=now,
                    updated_at=now,
                )
                .execution_options(synchronize_session=False)
            ).rowcount
            if not changed:
                # A worker claimed it in the meantime: it is not ours to fail.
                continue

            failed.append(str(job.id))
            upload_uri = dict(job.config or {}).get("upload_uri")
            if upload_uri:
                _mark_dataset_deleted(session, job.dataset_id, now)
                uploads.append((str(job.id), upload_uri))

    removed = _delete_objects(uploads)
    if failed:
        logger.warning(
            "failed %d stale analysis job(s) and removed %d upload(s): %s",
            len(failed),
            removed,
            ", ".join(failed),
        )
    return {"failed": failed, "uploads_removed": removed}


# ---------------------------------------------------------------------------
# Retention for finished jobs
# ---------------------------------------------------------------------------

RETENTION_ENV = "DATALENS_RETENTION_HOURS"
DEFAULT_RETENTION_HOURS = 24.0
FINISHED_STATUSES = (JobStatus.COMPLETED, JobStatus.FAILED, JobStatus.CANCELLED)


def prune_finished_jobs(now: datetime | None = None) -> dict:
    """Delete the uploads and results of jobs that finished long ago.

    A finished job will never read its upload again, and once a client has had
    the retention window to fetch its result, the stored payload is dead weight.
    The row stays: it is the client's record of what happened and the answer a
    poll gets. Only the objects go, and the references to them are cleared in the
    same write, so a later poll cannot claim a result still exists — it answers
    ``completed`` with no result, which the API client already reports as
    "finished, but its result is no longer available".

    The clock is ``completed_at`` (``updated_at`` if a row somehow has none).
    Queued and processing rows are left alone: they still need their upload, and
    ``sweep_stale_jobs`` owns rows that stopped moving. The dataset row that
    named the upload is marked deleted in the same write, since its file is the
    thing being removed.

    Returns ``{"pruned": [job ids], "objects_removed": n}``.
    """
    now = now or _now()
    cutoff = now - timedelta(hours=_number_from_env(RETENTION_ENV, DEFAULT_RETENTION_HOURS))
    pruned: list[str] = []
    objects: list[tuple[str, str]] = []

    with session_scope() as session:
        candidates = session.execute(
            select(AnalysisJob).where(
                AnalysisJob.status.in_(FINISHED_STATUSES),
                func.coalesce(AnalysisJob.completed_at, AnalysisJob.updated_at) < cutoff,
            )
        ).scalars().all()

        for job in candidates:
            config = dict(job.config or {})
            upload_uri = config.pop("upload_uri", None)
            reference = dict(job.result_reference or {})
            if upload_uri is None and not reference:
                continue
            pruned.append(str(job.id))
            job.config = config
            if upload_uri:
                _mark_dataset_deleted(session, job.dataset_id, now)
                objects.append((str(job.id), upload_uri))
            if reference:
                job.result_reference = None
                if reference.get("uri"):
                    objects.append((str(job.id), reference["uri"]))

    removed = _delete_objects(objects)
    if pruned:
        logger.info(
            "pruned %d finished analysis job(s), removed %d stored object(s)",
            len(pruned),
            removed,
        )
    return {"pruned": pruned, "objects_removed": removed}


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
