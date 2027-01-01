"""
Celery worker for DataLens background analysis jobs.

This module is the entry point the worker container runs
(``celery -A app.worker worker ...``). The real task definitions live in
``app.tasks.py`` (added in Phase 4) once the job models and queue
infrastructure exist.

For now this is a minimal, startable Celery app with the broker and backend
configured from the environment, so the worker container is a real part of the
architecture from the start rather than a placeholder that is replaced later.
"""

from __future__ import annotations

import os
from urllib.parse import urlsplit, urlunsplit

from celery import Celery

from app import database, storage

# Fail fast at worker startup on unusable database timeout/pool settings or an
# explicitly configured but invalid object-storage URL, exactly like the API.
database.validate_configuration()
storage.validate_configuration()

# ---------------------------------------------------------------------------
# Configuration from environment
# ---------------------------------------------------------------------------

_redis_url = os.environ.get("DATALENS_REDIS_URL", "redis://localhost:6379/0")


def result_backend_for(broker_url: str) -> str:
    """The result backend: the next Redis database on the same instance.

    Parsed rather than string-replaced. ``redis://host:63790/0`` and
    ``redis://host/10`` both occur in real deployments, and a naive
    ``replace("/0", "/1")`` corrupts the first (it rewrites the port) and
    collides the second with database 1's keys. Only the path is changed, so a
    TLS scheme, password, host, port and query string all survive.
    """
    parts = urlsplit(broker_url)
    if not parts.scheme.startswith("redis"):
        return broker_url
    current = parts.path.strip("/")
    index = int(current) + 1 if current.isdigit() else 1
    return urlunsplit(parts._replace(path=f"/{index}"))


_broker = _redis_url
_result_backend = result_backend_for(_redis_url)

app = Celery(
    "datalens",
    broker=_broker,
    backend=_result_backend,
    include=["app.tasks"],
)

app.conf.update(
    task_serializer="json",
    result_serializer="json",
    accept_content=["json"],
    timezone="UTC",
    enable_utc=True,
    task_track_started=True,
    task_time_limit=int(os.environ.get("CELERY_TASK_TIME_LIMIT", "3600")),
    task_soft_time_limit=int(os.environ.get("CELERY_TASK_SOFT_TIME_LIMIT", "3000")),
    task_max_retries=int(os.environ.get("CELERY_TASK_MAX_RETRIES", "3")),
    worker_prefetch_multiplier=1,
    worker_max_tasks_per_child=int(os.environ.get("CELERY_WORKER_MAX_TASKS_PER_CHILD", "200")),
    # Retry the broker connection on boot instead of exiting: a worker that
    # starts a moment before Redis is reachable is a normal container race.
    broker_connection_retry_on_startup=True,
)


def _interval_seconds(name: str, default: float) -> float:
    """A positive number of seconds from the environment, or the default."""
    raw = os.environ.get(name, "").strip()
    try:
        seconds = float(raw)
    except ValueError:
        return default
    return seconds if seconds > 0 else default


# Housekeeping that has to happen without a request. docker compose starts a
# dedicated beat service next to the worker; the tasks live in app.tasks.
# - sweep-stale-jobs: fail rows no process will ever finish (an API killed
#   between the commit and the publish, a worker killed mid-analysis) and delete
#   their uploads.
# - prune-finished-jobs: delete the uploads and results of jobs that finished
#   more than DATALENS_RETENTION_HOURS ago.
app.conf.beat_schedule = {
    "sweep-stale-jobs": {
        "task": "app.tasks.sweep_stale_jobs",
        "schedule": _interval_seconds("DATALENS_JOB_SWEEP_SECONDS", 300.0),
    },
    "prune-finished-jobs": {
        "task": "app.tasks.prune_finished_jobs",
        "schedule": _interval_seconds("DATALENS_RETENTION_SWEEP_SECONDS", 3600.0),
    },
}


@app.task(bind=True, max_retries=0)
def health_check(self):
    """A trivially small task that proves the worker can pick up and finish
    work. Used by integration tests and by the deploy health check before
    real analysis tasks are trusted to the worker."""
    return {"status": "ok", "worker": self.request.hostname}
