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

A job can also be stopped while it waits or runs (``cancel_job``): the row
becomes ``cancelled``, every stored input is deleted and each dataset is marked
deleted, exactly as the stale sweep does. ``complete`` and ``fail`` only apply
to a row that is still ``processing``, so the worker that was running a
cancelled job discards its result instead of resurrecting the row. A failed job
can be queued again (``retry_job``) while it still holds its upload: the same
row is reset and published, so one upload keeps one row and one owner. Once
retention has removed a failed job's upload, a retry is refused and the client
has to upload again.

``AnalysisJob.owner_id`` is NOT NULL (the model was written before anonymous
use was considered) and authentication is Phase 7. Every queued job is owned by
the anonymous session that created it (``app.client_session``); the enqueue
helpers take that owner explicitly, so this module never invents an identity.
``_anonymous_owner_id`` remains only for the rows written before sessions and
for test fixtures; no request path uses it, so those legacy rows are not
reachable from a browser.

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
import threading
import uuid
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import PurePath

from sqlalchemy import delete, func, select, text, update

from app import client_session, storage
from app.database import SessionLocal, session_scope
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

# A queued export stores two things here, keyed by job id: the JSON payload it
# was asked to render (for PDF/HTML/code) and the artifact it produced.
EXPORT_NAMESPACE = "exports"

EXPORT_JOB_TYPES = frozenset(
    {
        JobType.EXPORT_CLEANED_CSV,
        JobType.EXPORT_PDF,
        JobType.EXPORT_HTML,
        JobType.EXPORT_CODE,
    }
)

# What one export task should render, recorded in the row's config so the task
# does not need the job type threaded through as a separate argument.
EXPORT_FORMATS = {
    JobType.EXPORT_CLEANED_CSV: "csv",
    JobType.EXPORT_PDF: "pdf",
    JobType.EXPORT_HTML: "html",
    JobType.EXPORT_CODE: "code",
}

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

# ISO-8601 UTC timestamp of when the current queue attempt was created (a new
# job or a retry). Staleness for a queued row is measured from this timestamp,
# never from AnalysisJob.created_at, which keeps the original historical
# creation time across retries. Rows written before this key existed fall back
# to created_at, preserving their previous behavior.
ATTEMPT_QUEUED_CONFIG_KEY = "attempt_queued_at"


class QueueUnavailable(RuntimeError):
    """The job could not be handed to the queue; nothing was accepted.

    Raised after the row and the upload have been removed again, so the caller
    can answer 503 and the client can retry without leaving a stranded job or an
    orphaned file behind.
    """


class JobLimitExceeded(RuntimeError):
    """Too many queued or processing jobs; nothing was accepted.

    Raised before a row or object is written, so the caller can answer 429 and
    the client can retry later without leaving a job, dataset, object, cookie or
    newly minted owner row behind.
    """


# F-2: queued and processing jobs both occupy a worker slot, so both count.
OUTSTANDING_STATUSES = (JobStatus.QUEUED, JobStatus.PROCESSING)
MAX_OUTSTANDING_GLOBAL_ENV = "DATALENS_MAX_OUTSTANDING_JOBS_GLOBAL"
MAX_OUTSTANDING_PER_OWNER_ENV = "DATALENS_MAX_OUTSTANDING_JOBS_PER_OWNER"
DEFAULT_MAX_OUTSTANDING_GLOBAL = 100
DEFAULT_MAX_OUTSTANDING_PER_OWNER = 10
OUTSTANDING_JOBS_MESSAGE = (
    "Too many jobs are already waiting or running. Wait for one to finish, then try again."
)
# One transaction-scoped PostgreSQL advisory lock serializes the admission check
# and insert. The lock is released automatically on commit or rollback.
ADMISSION_LOCK_KEY = 0x446174614C656E73
_SQLITE_ADMISSION_LOCK = threading.Lock()


def _positive_int_from_env(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        logger.warning("%s=%r is not an integer; using %s", name, raw, default)
        return default
    if value <= 0:
        logger.warning("%s=%r is not positive; using %s", name, raw, default)
        return default
    return value


def max_outstanding_global() -> int:
    return _positive_int_from_env(MAX_OUTSTANDING_GLOBAL_ENV, DEFAULT_MAX_OUTSTANDING_GLOBAL)


def max_outstanding_per_owner() -> int:
    return _positive_int_from_env(MAX_OUTSTANDING_PER_OWNER_ENV, DEFAULT_MAX_OUTSTANDING_PER_OWNER)


@contextmanager
def _admission_session():
    """One transaction that holds the admission lock until it commits.

    PostgreSQL uses a transaction-scoped advisory lock, so concurrent API
    processes and workers run the count and insert one at a time. SQLite (tests
    and local single-process runs) holds a process lock and reserves the write
    transaction with BEGIN IMMEDIATE. The lock is released only after commit or
    rollback, so a refused request cannot leave a partial write.
    """
    session = SessionLocal()
    sqlite_lock = None
    try:
        dialect = session.get_bind().dialect.name
        if dialect == "postgresql":
            session.execute(
                text("SELECT pg_advisory_xact_lock(:key)"), {"key": ADMISSION_LOCK_KEY}
            )
        elif dialect == "sqlite":
            sqlite_lock = _SQLITE_ADMISSION_LOCK
            sqlite_lock.acquire()
            session.execute(text("BEGIN IMMEDIATE"))
        else:
            raise RuntimeError(f"job admission locking is not implemented for {dialect!r}")
        yield session
        session.commit()
    except BaseException:
        session.rollback()
        raise
    finally:
        session.close()
        if sqlite_lock is not None:
            sqlite_lock.release()


def _check_admission(session, owner_id: str) -> None:
    """Refuse when this insert or retry would exceed either outstanding cap."""
    global_limit = max_outstanding_global()
    per_owner_limit = max_outstanding_per_owner()
    global_count = session.execute(
        select(func.count()).select_from(AnalysisJob).where(
            AnalysisJob.status.in_(OUTSTANDING_STATUSES)
        )
    ).scalar_one()
    if global_count >= global_limit:
        raise JobLimitExceeded(OUTSTANDING_JOBS_MESSAGE)
    owner_count = session.execute(
        select(func.count()).select_from(AnalysisJob).where(
            AnalysisJob.status.in_(OUTSTANDING_STATUSES),
            AnalysisJob.owner_id == str(owner_id),
        )
    ).scalar_one()
    if owner_count >= per_owner_limit:
        raise JobLimitExceeded(OUTSTANDING_JOBS_MESSAGE)


# What the client is told to wait between polls. One second is enough to feel
# live without turning polling into a load source.
POLL_AFTER_SECONDS = 1.0


def analyze_mode() -> str:
    """Which execution path /api/analyze should use in this process."""
    value = os.environ.get(MODE_ENV, INLINE).strip().lower()
    return CELERY if value in {"celery", "async", "queued", "queue"} else INLINE


def _now() -> datetime:
    return datetime.now(tz=UTC)


def _attempt_queued_at(job: AnalysisJob) -> datetime | None:
    """When the current queue attempt began, or None for a legacy row."""
    value = dict(job.config or {}).get(ATTEMPT_QUEUED_CONFIG_KEY)
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return _as_utc(parsed)


# ---------------------------------------------------------------------------
# Creating a job
# ---------------------------------------------------------------------------


def _anonymous_owner_id() -> str:
    """The id of the legacy shared owner, created once on first use.

    Rows written before per-session ownership still point at this account. It is
    deliberately not derivable from a session token, so no browser can reach
    those rows (the fail-closed policy). Only test fixtures and migration
tooling call this now.
    """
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


def _enqueue(job_id: str, job_type: str) -> None:
    """Publish the task for an already-committed row, chosen by its job type."""
    # Imported here, not at module scope: app.tasks builds the Celery app, and
    # importing it while app.main is still importing this module would be a
    # circular import at API startup.
    from app.tasks import run_analysis, run_combined, run_compare, run_export, run_joined

    if job_type == JobType.COMPARE:
        task = run_compare
    elif job_type == JobType.ANALYZE_COMBINED:
        task = run_combined
    elif job_type == JobType.ANALYZE_JOINED:
        task = run_joined
    elif job_type in EXPORT_JOB_TYPES:
        task = run_export
    else:
        task = run_analysis
    task.delay(job_id)


def _discard_unpublished(
    job_id: str,
    upload_uris: list[str],
    dataset_ids: list[str],
    owner_id: str | None = None,
    owner_created: bool = False,
) -> AnalysisJob | None:
    """Undo an accepted job whose object write or publish failed.

    The delete is conditional on the row still being ``queued``: a publish can
    report an error (a dropped connection) after the message actually reached
    the broker, and in that case a worker has set ``processing`` and is the one
    that must finish. Such a row is returned so the request can still answer
    202; a row that is still queued is deleted with every dataset it named, then
    its stored inputs are removed.

    The rows go before the files: a worker that picks the message up now finds
    no job, ``claim`` raises ``LookupError`` and the task drops without ever
    reading an input that is being removed. If this request also created the
    anonymous owner row, that row is removed too when no job or dataset still
    names it, so a refused write leaves no orphan owner behind.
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
        # Nothing was accepted, so the dataset rows go too: an upload with no
        # job would be an orphan only retention could find.
        if dataset_ids:
            session.execute(
                delete(Dataset)
                .where(Dataset.id.in_([str(i) for i in dataset_ids]))
                .execution_options(synchronize_session=False)
            )
        if owner_created and owner_id:
            remaining_jobs = session.execute(
                select(func.count()).select_from(AnalysisJob).where(
                    AnalysisJob.owner_id == str(owner_id)
                )
            ).scalar_one()
            remaining_datasets = session.execute(
                select(func.count()).select_from(Dataset).where(
                    Dataset.owner_id == str(owner_id)
                )
            ).scalar_one()
            if remaining_jobs == 0 and remaining_datasets == 0:
                session.execute(
                    delete(User)
                    .where(User.id == str(owner_id))
                    .execution_options(synchronize_session=False)
                )

    for upload_uri in upload_uris:
        try:
            storage.delete_object(upload_uri)
        except Exception:  # noqa: BLE001 - the job is gone; a stray file is not a 500
            logger.warning(
                "could not remove %s for unpublishable job %s",
                upload_uri,
                job_id,
                exc_info=True,
            )
    return None


def _store_input(owner_id: str, key: str, filename: str, raw: bytes) -> tuple[str, Dataset]:
    """Return the URI and unsaved Dataset row for one upload, without writing it.

    The row commits first (F-4), then the caller writes the bytes to the URI,
    and only then publishes the task. ``key`` names the object inside the
    owner's storage space: the job id for a single upload, or
    ``<job id>-<index>`` for a job that holds several, so two uploads with the
    same filename cannot overwrite each other.
    """
    dataset_id = str(uuid.uuid4())
    uri = storage.storage_uri_for_upload(filename, owner_id, key)
    dataset = Dataset(
        id=dataset_id,
        owner_id=owner_id,
        # Until Phase 7 names uploads, the filename the user chose is the name.
        name=filename,
        original_filename=filename,
        file_format=_file_format(filename),
        storage_uri=uri,
        size_bytes=len(raw),
    )
    return uri, dataset


def _accept_job(
    job: AnalysisJob,
    datasets: list[Dataset],
    writes: list[tuple[str, object]],
    owner_id: str,
) -> AnalysisJob:
    """Commit rows, write objects, then publish: the F-4 ordering for every job.

    The admission check, the optional new owner row, the dataset rows and the
    job row commit in one locked transaction. No object exists yet, so a
    refused request has written nothing outside that transaction. Objects are
    written next; if a write fails, the rows are removed and any object already
    written is deleted. The publish is last, so a worker can never receive a
    task whose rows or files are missing.
    """
    with _admission_session() as session:
        _check_admission(session, owner_id)
        owner_created = client_session.ensure_owner_in_session(session, owner_id)
        if datasets:
            session.add_all(datasets)
        session.add(job)

    attempted: list[str] = []
    try:
        for uri, write in writes:
            attempted.append(uri)
            write()
    except Exception:
        _discard_unpublished(
            str(job.id),
            attempted,
            [str(dataset.id) for dataset in datasets],
            owner_id=owner_id,
            owner_created=owner_created,
        )
        raise
    return _publish(
        job,
        [uri for uri, _write in writes],
        [str(dataset.id) for dataset in datasets],
        owner_id=owner_id,
        owner_created=owner_created,
    )


def _publish(
    job: AnalysisJob,
    upload_uris: list[str],
    dataset_ids: list[str],
    owner_id: str | None = None,
    owner_created: bool = False,
) -> AnalysisJob:
    """Publish a committed job, undoing its rows and files if it is refused."""
    try:
        _enqueue(str(job.id), job.job_type)
    except Exception as exc:  # noqa: BLE001 - every publish failure means the same thing here
        # Without this the committed row would stay queued forever: the client
        # gets an error and never sees an id, and no worker ever claims it.
        logger.warning(
            "could not publish %s job %s; discarding it", job.job_type, job.id, exc_info=True
        )
        running = _discard_unpublished(
            str(job.id), upload_uris, dataset_ids,
            owner_id=owner_id, owner_created=owner_created,
        )
        if running is not None:
            return running
        raise QueueUnavailable(
            "The analysis queue is unavailable, so the upload was not accepted. Please try again."
        ) from exc
    _mark_published(str(job.id))
    return job


def enqueue_analysis(
    raw: bytes, filename: str, column_overrides: str | None, owner_id: str
) -> AnalysisJob:
    """Create the dataset and job rows, store the upload, and publish the job.

    The order is fixed (F-4): the admission check and both rows commit first,
    the file is written second, and the task is published last. A worker can
    never pick up a task whose row or file is missing. ``owner_id`` is the
    anonymous session that made the request; if its row does not exist yet it is
    created in the same admission transaction, so a refused request leaves no
    orphan owner.
    """
    job_id = str(uuid.uuid4())
    upload_uri, dataset = _store_input(owner_id, job_id, filename, raw)
    dataset.metadata_ = {"column_overrides": column_overrides}
    job = AnalysisJob(
        id=job_id,
        owner_id=owner_id,
        dataset_id=str(dataset.id),
        job_type=JobType.ANALYZE,
        status=JobStatus.QUEUED,
        progress=0,
        current_stage=STAGES[JobStatus.QUEUED],
        config={
            "filename": filename,
            "column_overrides": column_overrides,
            "upload_uri": upload_uri,
            ATTEMPT_QUEUED_CONFIG_KEY: _now().isoformat(),
        },
    )
    writes = [(
        upload_uri,
        lambda uri=upload_uri: storage.write_dataset_file(uri, raw, len(raw)),
    )]
    return _accept_job(job, [dataset], writes, owner_id)


MULTI_INPUT_JOB_TYPES = frozenset(
    {JobType.COMPARE, JobType.ANALYZE_COMBINED, JobType.ANALYZE_JOINED}
)


def enqueue_multi(job_type: str, files: list[tuple[str, bytes]], owner_id: str) -> AnalysisJob:
    """Queue one job that analyses several uploads together.

    Every file is stored as its own dataset, so each input is listed and owned
    exactly like a single upload; the job holds all of them in ``config`` in the
    order the request sent them, and its single ``dataset_id`` names the first.
    Rows commit before any object is written, and objects are written before the
    task is published (F-4).
    """
    if job_type not in MULTI_INPUT_JOB_TYPES:
        raise ValueError(f"{job_type} is not a multi-input job type")
    job_id = str(uuid.uuid4())
    datasets: list[Dataset] = []
    inputs: list[dict] = []
    writes: list[tuple[str, object]] = []
    for index, (filename, raw) in enumerate(files):
        uri, dataset = _store_input(owner_id, f"{job_id}-{index}", filename, raw)
        datasets.append(dataset)
        inputs.append({"uri": uri, "dataset_id": str(dataset.id), "filename": filename})
        writes.append((uri, lambda uri=uri, raw=raw: storage.write_dataset_file(uri, raw, len(raw))))
    job = AnalysisJob(
        id=job_id,
        owner_id=owner_id,
        dataset_id=inputs[0]["dataset_id"],
        job_type=job_type,
        status=JobStatus.QUEUED,
        progress=0,
        current_stage=STAGES[JobStatus.QUEUED],
        config={
            "uploads": inputs,
            "filenames": [name for name, _raw in files],
            ATTEMPT_QUEUED_CONFIG_KEY: _now().isoformat(),
        },
    )
    return _accept_job(job, datasets, writes, owner_id)


def enqueue_compare(files: list[tuple[str, bytes]], owner_id: str) -> AnalysisJob:
    """Queue one comparison of two independently analysed uploads."""
    return enqueue_multi(JobType.COMPARE, files, owner_id)


def enqueue_combined(files: list[tuple[str, bytes]], owner_id: str) -> AnalysisJob:
    """Queue one combined analysis of every upload in the request."""
    return enqueue_multi(JobType.ANALYZE_COMBINED, files, owner_id)


def enqueue_joined(files: list[tuple[str, bytes]], owner_id: str) -> AnalysisJob:
    """Queue one joined analysis of the two uploads in the request."""
    return enqueue_multi(JobType.ANALYZE_JOINED, files, owner_id)


def enqueue_cleaned_csv(raw: bytes, filename: str, owner_id: str) -> AnalysisJob:
    """Queue a cleaned-CSV export of one upload."""
    job_id = str(uuid.uuid4())
    uri, dataset = _store_input(owner_id, job_id, filename, raw)
    inputs = [{"uri": uri, "dataset_id": str(dataset.id), "filename": filename}]
    writes = [(
        uri,
        lambda uri=uri: storage.write_dataset_file(uri, raw, len(raw)),
    )]
    return _export_job(
        JobType.EXPORT_CLEANED_CSV, filename, job_id, owner_id, inputs, [dataset], writes
    )


def enqueue_report(job_type: str, filename: str, payload: bytes, owner_id: str) -> AnalysisJob:
    """Queue a PDF/HTML/code export of a client-supplied analysis payload.

    The payload is stored like any other job input so the worker — a separate
    process — can read it. It gets no Dataset row because it is an analysis
    result, not an uploaded dataset. The row commits before the payload object
    is written, and the task is published last (F-4).
    """
    job_id = str(uuid.uuid4())
    uri = storage.object_uri_for(EXPORT_NAMESPACE, f"{job_id}/input.json")
    inputs = [{"uri": uri, "dataset_id": None, "filename": f"{job_id}.json"}]
    writes = [(
        uri,
        lambda uri=uri: storage.write_object(uri, payload, "application/json"),
    )]
    return _export_job(job_type, filename, job_id, owner_id, inputs, [], writes)


def _export_job(
    job_type: str,
    filename: str,
    job_id: str,
    owner_id: str,
    inputs: list[dict],
    datasets: list[Dataset],
    writes: list[tuple[str, object]],
) -> AnalysisJob:
    """Commit, store and publish an export job around prepared inputs."""
    job = AnalysisJob(
        id=job_id,
        owner_id=owner_id,
        dataset_id=inputs[0]["dataset_id"],
        job_type=job_type,
        status=JobStatus.QUEUED,
        progress=0,
        current_stage=STAGES[JobStatus.QUEUED],
        config={
            "filename": filename,
            "export_format": EXPORT_FORMATS[job_type],
            "uploads": inputs,
            ATTEMPT_QUEUED_CONFIG_KEY: _now().isoformat(),
        },
    )
    return _accept_job(job, datasets, writes, owner_id)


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
    if not _finish(job_id, reference):
        _delete_objects([(str(job_id), uri)])


def complete_artifact(
    job_id: str,
    data: bytes,
    content_type: str,
    filename: str,
    summary: dict | None = None,
) -> None:
    """Store an export job's rendered file and mark the job completed.

    The row references the artifact the same way an analysis references its
    result; the download endpoint turns that reference back into bytes, so a
    poll never carries the file itself.
    """
    uri = storage.store_object(
        EXPORT_NAMESPACE, f"{job_id}/{filename}", data, content_type=content_type
    )
    reference = {
        "uri": uri,
        "size": len(data),
        "sha256": hashlib.sha256(data).hexdigest(),
        "content_type": content_type,
        "filename": filename,
    }
    if summary is not None:
        reference["summary"] = summary
    if not _finish(job_id, reference):
        _delete_objects([(str(job_id), uri)])


def _finish(job_id: str, reference: dict) -> bool:
    """Record a result on a job that is still processing.

    Returns whether the row was updated. Conditional on ``processing`` so a job
    cancelled while its worker was running stays cancelled; the caller deletes
    the result it just stored rather than resurrecting the row.
    """
    now = _now()
    with session_scope() as session:
        changed = session.execute(
            update(AnalysisJob)
            .where(AnalysisJob.id == str(job_id), AnalysisJob.status == JobStatus.PROCESSING)
            .values(
                result_reference=reference,
                status=JobStatus.COMPLETED,
                progress=100,
                current_stage=STAGES[JobStatus.COMPLETED],
                completed_at=now,
                error_info=None,
                updated_at=now,
            )
            .execution_options(synchronize_session=False)
        ).rowcount
    if not changed:
        logger.info("analysis job %s is no longer processing; discarding its result", job_id)
    return bool(changed)


def fail(job_id: str, message: str, status_code: int = 500) -> None:
    """Record a user-safe failure. The worker logs the rest.

    Only a row that is still ``processing`` is failed: a job cancelled while
    its worker was running must stay cancelled, and a late failure must not
    overwrite the state the client was already told.
    """
    now = _now()
    with session_scope() as session:
        changed = session.execute(
            update(AnalysisJob)
            .where(AnalysisJob.id == str(job_id), AnalysisJob.status == JobStatus.PROCESSING)
            .values(
                status=JobStatus.FAILED,
                error_info={"message": message, "status_code": int(status_code)},
                current_stage=STAGES[JobStatus.FAILED],
                completed_at=now,
                updated_at=now,
            )
            .execution_options(synchronize_session=False)
        ).rowcount
    if not changed:
        logger.info("analysis job %s is no longer processing; not failing it", job_id)


# ---------------------------------------------------------------------------
# Cancelling and retrying
# ---------------------------------------------------------------------------

CANCELLABLE_STATUSES = (JobStatus.QUEUED, JobStatus.PROCESSING)
CANCEL_MESSAGE = "This job was cancelled."
RETRY_UPLOAD_GONE = "This job's upload is no longer available, so it cannot be retried."


class JobConflict(RuntimeError):
    """The job is in no state for the requested transition (answered as a 409)."""


def cancel_job(job_id: str, owner_id: str) -> AnalysisJob:
    """Stop a queued or processing job and free everything it is holding.

    Only the session that owns the row can stop it. The owner is part of the
    read and of the conditional update, so a change of owner (or a racing
    request from another session) cannot cross the boundary. A foreign id is
    the same ``LookupError`` as a missing one, which the endpoint answers 404.

    Only a row this call actually cancelled has its inputs removed: a job that
    already finished is refused with ``JobConflict``. The conditional update is
    what makes the two racing workers safe -- a worker that claims the row a
    moment earlier turns it ``processing`` (still cancellable), and one that
    finishes first turns it terminal (refused).

    The dataset rows are marked deleted in the same write as the status, the
    way the stale sweep does it, so no row keeps promising a file that is gone.
    The objects themselves go afterwards: a worker still reading its upload is
    discarded by ``complete``/``fail``, which only apply to a ``processing``
    row, and a queued message that arrives later is dropped by ``claim``.
    """
    now = _now()
    with session_scope() as session:
        job = session.get(AnalysisJob, str(job_id))
        if job is None or job.owner_id != str(owner_id):
            raise LookupError(f"No analysis job {job_id}")
        changed = session.execute(
            update(AnalysisJob)
            .where(
                AnalysisJob.id == str(job_id),
                AnalysisJob.owner_id == str(owner_id),
                AnalysisJob.status.in_(CANCELLABLE_STATUSES),
            )
            .values(
                status=JobStatus.CANCELLED,
                error_info={"message": CANCEL_MESSAGE},
                current_stage=STAGES[JobStatus.CANCELLED],
                completed_at=now,
                updated_at=now,
            )
            .execution_options(synchronize_session=False)
        ).rowcount
        if not changed:
            raise JobConflict(f"This job is already {job.status}.")
        inputs = _job_inputs(job)
        for _uri, dataset_id in inputs:
            _mark_dataset_deleted(session, dataset_id, now)

    removed = _delete_objects([(str(job_id), uri) for uri, _dataset_id in inputs])
    logger.info("cancelled analysis job %s and removed %d stored input(s)", job_id, removed)
    return _existing_job(str(job_id))


def retry_job(job_id: str, owner_id: str) -> AnalysisJob:
    """Queue a failed job again with the upload it still holds.

    Only the session that owns the row can retry it; a foreign id is the same
    ``LookupError`` as a missing one. The owner is also in the reset's
    ``WHERE`` clause, so the boundary holds even under a race.

    A failed job keeps its input until retention removes it, so retrying works
    only while the file is there; after that the client must upload again, which
    is what the conflict says. The row is reset rather than copied: a second row
    would name the same upload, and whichever row retention pruned first would
    delete the other's input.

    The reset and the publish cannot be one transaction (the worker needs the
    committed row), so a publish the broker refuses restores the failure and
    ``retry_count``, instead of leaving a queued row the client was told was not
    accepted.
    """
    with session_scope() as session:
        job = session.get(AnalysisJob, str(job_id))
        if job is None or job.owner_id != str(owner_id):
            raise LookupError(f"No analysis job {job_id}")
        if job.status != JobStatus.FAILED:
            raise JobConflict(f"Only a failed job can be retried; this one is {job.status}.")
        job_type = job.job_type
        inputs = _job_inputs(job)
        previous = {
            "config": dict(job.config or {}),
            "error_info": dict(job.error_info) if job.error_info else None,
            "completed_at": job.completed_at,
            "retry_count": job.retry_count,
        }

    if not inputs:
        raise JobConflict(RETRY_UPLOAD_GONE)
    for uri, _dataset_id in inputs:
        if not storage.object_exists(uri):
            raise JobConflict(RETRY_UPLOAD_GONE)

    now = _now()
    # A retry takes an outstanding slot just like a fresh upload, so the cap
    # check and the failed -> queued reset happen in the same locked transaction.
    with _admission_session() as session:
        job = session.get(AnalysisJob, str(job_id))
        if job is None or job.owner_id != str(owner_id):
            raise LookupError(f"No analysis job {job_id}")
        if job.status != JobStatus.FAILED:
            raise JobConflict("This job is no longer failed, so it was not retried.")
        job_type = job.job_type
        if not _job_inputs(job):
            raise JobConflict(RETRY_UPLOAD_GONE)
        previous = {
            "config": dict(job.config or {}),
            "error_info": dict(job.error_info) if job.error_info else None,
            "completed_at": job.completed_at,
            "retry_count": job.retry_count,
        }
        config = dict(previous["config"])
        config.pop(PUBLISHED_CONFIG_KEY, None)
        # A retry is a new queue attempt: reset the attempt timestamp in the
        # same UPDATE as the failed -> queued reset. created_at is untouched so
        # historical reporting still shows when the job was first created.
        config[ATTEMPT_QUEUED_CONFIG_KEY] = now.isoformat()
        _check_admission(session, owner_id)
        changed = session.execute(
            update(AnalysisJob)
            .where(
                AnalysisJob.id == str(job_id),
                AnalysisJob.owner_id == str(owner_id),
                AnalysisJob.status == JobStatus.FAILED,
            )
            .values(
                status=JobStatus.QUEUED,
                progress=0,
                current_stage=STAGES[JobStatus.QUEUED],
                error_info=None,
                result_reference=None,
                started_at=None,
                completed_at=None,
                retry_count=AnalysisJob.retry_count + 1,
                config=config,
                updated_at=now,
            )
            .execution_options(synchronize_session=False)
        ).rowcount
        if not changed:
            raise JobConflict("This job is no longer failed, so it was not retried.")

    logger.info("retrying analysis job %s", job_id)
    try:
        _enqueue(str(job_id), job_type)
    except Exception as exc:  # noqa: BLE001 - the retry was not accepted
        logger.warning("could not publish the retry of job %s", job_id, exc_info=True)
        _restore_failed(str(job_id), previous)
        raise QueueUnavailable(
            "The analysis queue is unavailable, so the job was not retried. Please try again."
        ) from exc
    _mark_published(str(job_id))
    return _existing_job(str(job_id))


def _restore_failed(job_id: str, previous: dict) -> None:
    """Undo a retry reset whose publish was refused (see ``retry_job``).

    Conditional on the row still being the queued copy this request made: if a
    worker already claimed it, the task did reach the broker and is running, so
    the failure is not restored.
    """
    try:
        with session_scope() as session:
            session.execute(
                update(AnalysisJob)
                .where(AnalysisJob.id == str(job_id), AnalysisJob.status == JobStatus.QUEUED)
                .values(
                    status=JobStatus.FAILED,
                    error_info=previous["error_info"],
                    completed_at=previous["completed_at"],
                    retry_count=previous["retry_count"],
                    config=previous["config"],
                )
                .execution_options(synchronize_session=False)
            )
    except Exception:  # noqa: BLE001 - the 503 is the answer either way
        logger.warning("could not restore the failure of job %s", job_id, exc_info=True)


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


def _job_inputs(job: AnalysisJob) -> list[tuple[str, str | None]]:
    """The stored objects a job holds, as (uri, dataset id or None).

    A job created now lists every input in ``config["uploads"]`` (a comparison
    holds two). A row written before that list existed has a single
    ``upload_uri``, so both shapes are read here rather than migrated.
    """
    config = dict(job.config or {})
    items = config.get("uploads")
    if items:
        return [(str(item["uri"]), item.get("dataset_id")) for item in items]
    uri = config.get("upload_uri")
    return [(str(uri), job.dataset_id)] if uri else []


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
            # A queued job is judged by the start of its current queue attempt
            # (a retry resets that timestamp), not its original created_at. A
            # processing job is judged by when its worker started. Legacy rows
            # without an attempt timestamp fall back to created_at.
            if status == JobStatus.PROCESSING:
                reference = job.started_at or job.created_at
            else:
                reference = _attempt_queued_at(job) or job.created_at
            reference = _as_utc(reference or job.updated_at)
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
            for input_uri, dataset_id in _job_inputs(job):
                _mark_dataset_deleted(session, dataset_id, now)
                uploads.append((str(job.id), input_uri))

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
            inputs = _job_inputs(job)
            reference = dict(job.result_reference or {})
            if not inputs and not reference:
                continue
            pruned.append(str(job.id))
            config.pop("upload_uri", None)
            config.pop("uploads", None)
            job.config = config
            for input_uri, dataset_id in inputs:
                _mark_dataset_deleted(session, dataset_id, now)
                objects.append((str(job.id), input_uri))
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


def _get_job(job_id: str) -> AnalysisJob | None:
    """One job row, detached from the session that read it, with no owner check.

    Internal use only (the worker and the helpers that just wrote the row).
    Request handlers go through ``get_job``.
    """
    with session_scope() as session:
        job = session.get(AnalysisJob, str(job_id))
        if job is None:
            return None
        session.expunge(job)
        return job


def get_job(job_id: str, owner_id: str) -> AnalysisJob | None:
    """One job row, only when ``owner_id`` owns it.

    A foreign job is indistinguishable from a missing one, so the endpoint can
    answer the same 404 without confirming that the id exists.
    """
    job = _get_job(job_id)
    if job is None or job.owner_id != str(owner_id):
        return None
    return job


def _existing_job(job_id: str) -> AnalysisJob:
    """``_get_job`` for a row a caller has just written, so it cannot be None."""
    job = _get_job(job_id)
    if job is None:
        raise LookupError(f"No analysis job {job_id}")
    return job


def _read_result(reference: dict) -> dict:
    raw = storage.read_object(reference["uri"], reference.get("sha256"))
    return json.loads(raw)


def read_artifact(job: AnalysisJob) -> tuple[bytes, dict]:
    """The stored download of an export job, with its reference metadata."""
    reference = dict(job.result_reference or {})
    if not reference.get("uri"):
        raise LookupError("This job has no stored result")
    return storage.read_object(reference["uri"], reference.get("sha256")), reference


def job_state(job: AnalysisJob) -> dict:
    """The polling payload for one job: status, progress, error, and result."""
    state = {
        "job_id": str(job.id),
        "status": job.status,
        "progress": float(job.progress or 0),
        "stage": job.current_stage or STAGES.get(job.status, job.status),
        "error": dict(job.error_info) if job.error_info else None,
        "result": None,
        "download_url": None,
        "content_type": None,
        "poll_after_seconds": POLL_AFTER_SECONDS,
    }
    if job.status == JobStatus.COMPLETED and job.result_reference:
        reference = dict(job.result_reference)
        if job.job_type in EXPORT_JOB_TYPES:
            # An export's result is a file, not a JSON payload: the poll says
            # where to fetch it and the download endpoint streams the bytes.
            state["download_url"] = f"/api/jobs/{job.id}/download"
            state["content_type"] = reference.get("content_type")
            return state
        try:
            state["result"] = _read_result(reference)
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
