"""
Celery worker for DataLens background analysis jobs.

This module is the entry point the worker container runs
(``celery -A app.worker worker ...``). The real task definitions live in
``app/tasks.py`` (added in Phase 4) once the job models and queue
infrastructure exist.

For now this is a minimal, startable Celery app with the broker and backend
configured from the environment, so the worker container is a real part of the
architecture from the start rather than a placeholder that is replaced later.
"""

from __future__ import annotations

import os

from celery import Celery

# ---------------------------------------------------------------------------
# Configuration from environment
# ---------------------------------------------------------------------------

_redis_url = os.environ.get("DATALENS_REDIS_URL", "redis://localhost:6379/0")

# Appendonly is off in the dev compose service, so the broker does not try to
# fsync a journal it does not need. The result backend uses the same Redis
# instance under a different database number so job state does not collide with
# the broker.

_broker = _redis_url
_result_backend = _redis_url.replace("/0", "/1")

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
)


@app.task(bind=True, max_retries=0)
def health_check(self):
    """A trivially small task that proves the worker can pick up and finish
    work. Used by integration tests and by the deploy health check before
    real analysis tasks are trusted to the worker."""
    return {"status": "ok", "worker": self.request.hostname}
