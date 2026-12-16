"""
Background analysis tasks for DataLens (Phase 4).

The task is deliberately thin. It claims the ``AnalysisJob`` row, reads the
upload the API stored, and runs the *same* pure functions ``/api/analyze`` runs
inline (``app.main``'s ``_load_dataframe`` and ``_full_analyze_from_df``). No
analysis logic lives here, so the queued and inline paths cannot drift apart —
the failure mode this project has hit before with duplicated pipelines.

A bad file is not retried: the worker records the message the inline path would
have returned as a 400, and the job ends ``failed`` with that text. Anything
unexpected is recorded the same way but also re-raised, so the queue logs a
traceback while the polling client only ever sees a user-safe message.

``sweep_stale_jobs`` is the periodic recovery task (see ``app.worker``'s beat
schedule): it fails jobs left ``queued`` or ``processing`` past their cutoff,
which is how a row stranded by an API or worker crash is found.
"""

from __future__ import annotations

import json
import logging

from app.worker import app

logger = logging.getLogger(__name__)


@app.task(bind=True, max_retries=0)
def run_analysis(self, job_id: str) -> dict:
    """Execute one AnalysisJob to completion, updating its row as it goes."""
    from app import jobs, storage

    try:
        config = jobs.claim(job_id)
    except LookupError:
        # Missing, already claimed, failed by the sweep, or cancelled: there is
        # no queued row to run, so drop the message rather than retry it.
        logger.warning("analysis job %s is not claimable; dropping the task", job_id)
        return {"job_id": job_id, "status": "missing"}

    try:
        # Imported inside the task body: app.main builds the FastAPI app and
        # imports the whole analytics stack, and importing it at worker startup
        # would make app.main -> app.jobs -> app.tasks -> app.main circular.
        from fastapi import HTTPException

        from app.main import _full_analyze_from_df, _load_dataframe, _sanitize_json

        raw = storage.read_dataset_file(config["upload_uri"])
        df = _load_dataframe(config.get("filename") or "upload.csv", raw)
        result = _full_analyze_from_df(df, column_overrides=config.get("column_overrides"))
        jobs.complete(job_id, _sanitize_json(result))
        return {"job_id": job_id, "status": "completed"}
    except HTTPException as exc:
        jobs.fail(job_id, str(exc.detail), status_code=int(exc.status_code))
        return {"job_id": job_id, "status": "failed"}
    except Exception:
        jobs.fail(job_id, "The analysis failed unexpectedly. Please try again.")
        raise


@app.task(bind=True, max_retries=0)
def run_compare(self, job_id: str) -> dict:
    """Run one comparison job (see ``jobs.enqueue_compare``)."""
    from app import jobs, storage

    try:
        config = jobs.claim(job_id)
    except LookupError:
        logger.warning("compare job %s is not claimable; dropping the task", job_id)
        return {"job_id": job_id, "status": "missing"}

    try:
        from fastapi import HTTPException

        from app.main import _compare_sync, _sanitize_json

        uploads = [
            (item["filename"], storage.read_dataset_file(item["uri"]))
            for item in config["uploads"]
        ]
        jobs.complete(job_id, _sanitize_json(_compare_sync(uploads)))
        return {"job_id": job_id, "status": "completed"}
    except HTTPException as exc:
        jobs.fail(job_id, str(exc.detail), status_code=int(exc.status_code))
        return {"job_id": job_id, "status": "failed"}
    except Exception:
        jobs.fail(job_id, "The comparison failed unexpectedly. Please try again.")
        raise


@app.task(bind=True, max_retries=0)
def run_combined(self, job_id: str) -> dict:
    """Run one combined analysis job (see ``jobs.enqueue_combined``)."""
    from app import jobs, storage

    try:
        config = jobs.claim(job_id)
    except LookupError:
        logger.warning("combined job %s is not claimable; dropping the task", job_id)
        return {"job_id": job_id, "status": "missing"}

    try:
        from fastapi import HTTPException

        from app.main import _analyze_combined_sync, _sanitize_json

        uploads = [
            (item["filename"], storage.read_dataset_file(item["uri"]))
            for item in config["uploads"]
        ]
        jobs.complete(job_id, _sanitize_json(_analyze_combined_sync(uploads)))
        return {"job_id": job_id, "status": "completed"}
    except HTTPException as exc:
        jobs.fail(job_id, str(exc.detail), status_code=int(exc.status_code))
        return {"job_id": job_id, "status": "failed"}
    except Exception:
        jobs.fail(job_id, "The combined analysis failed unexpectedly. Please try again.")
        raise


@app.task(bind=True, max_retries=0)
def run_joined(self, job_id: str) -> dict:
    """Run one joined analysis job (see ``jobs.enqueue_joined``)."""
    from app import jobs, storage

    try:
        config = jobs.claim(job_id)
    except LookupError:
        logger.warning("joined job %s is not claimable; dropping the task", job_id)
        return {"job_id": job_id, "status": "missing"}

    try:
        from fastapi import HTTPException

        from app.main import _analyze_joined_sync, _sanitize_json

        (name_a, uri_a), (name_b, uri_b) = [
            (item["filename"], item["uri"]) for item in config["uploads"]
        ]
        upload_a = (name_a, storage.read_dataset_file(uri_a))
        upload_b = (name_b, storage.read_dataset_file(uri_b))
        jobs.complete(job_id, _sanitize_json(_analyze_joined_sync(upload_a, upload_b)))
        return {"job_id": job_id, "status": "completed"}
    except HTTPException as exc:
        jobs.fail(job_id, str(exc.detail), status_code=int(exc.status_code))
        return {"job_id": job_id, "status": "failed"}
    except Exception:
        jobs.fail(job_id, "The joined analysis failed unexpectedly. Please try again.")
        raise


@app.task(bind=True, max_retries=0)
def run_export(self, job_id: str) -> dict:
    """Render one queued export (PDF, HTML, cleaned CSV or code) to an artifact."""
    from app import jobs, storage

    try:
        config = jobs.claim(job_id)
    except LookupError:
        logger.warning("export job %s is not claimable; dropping the task", job_id)
        return {"job_id": job_id, "status": "missing"}

    try:
        from fastapi import HTTPException

        from app.main import (
            _cleaned_csv_export,
            _code_export,
            _html_export,
            _load_dataframe,
            _pdf_export,
        )

        fmt = config["export_format"]
        filename = config.get("filename") or "upload.csv"
        input_uri = config["uploads"][0]["uri"]

        if fmt == "csv":
            df = _load_dataframe(filename, storage.read_dataset_file(input_uri))
            if df.empty:
                raise HTTPException(400, "The uploaded file has no rows.")
            data, download_name, summary = _cleaned_csv_export(df, filename)
            jobs.complete_artifact(job_id, data, "text/csv", download_name, summary=summary)
        else:
            payload = json.loads(storage.read_object(input_uri))
            v2 = payload.get("v2") or {}
            if not v2:
                raise HTTPException(400, "No analysis data provided.")
            if fmt == "pdf":
                data, download_name = _pdf_export(filename, v2)
                content_type = "application/pdf"
            elif fmt == "html":
                data, download_name = _html_export(filename, v2)
                content_type = "text/html"
            else:
                data, download_name = _code_export(filename, v2, payload.get("filters"))
                content_type = "text/x-python"
            jobs.complete_artifact(job_id, data, content_type, download_name)
        return {"job_id": job_id, "status": "completed"}
    except HTTPException as exc:
        jobs.fail(job_id, str(exc.detail), status_code=int(exc.status_code))
        return {"job_id": job_id, "status": "failed"}
    except Exception:
        jobs.fail(job_id, "The export failed unexpectedly. Please try again.")
        raise


@app.task(bind=True, max_retries=0)
def sweep_stale_jobs(self) -> dict:
    """Fail abandoned jobs and delete their uploads (see ``jobs.sweep_stale_jobs``)."""
    from app import jobs

    return jobs.sweep_stale_jobs()


@app.task(bind=True, max_retries=0)
def prune_finished_jobs(self) -> dict:
    """Delete finished jobs' stored objects (see ``jobs.prune_finished_jobs``)."""
    from app import jobs

    return jobs.prune_finished_jobs()
