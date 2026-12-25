"""
Uploaded datasets: read helpers for the rows ``jobs.enqueue_analysis`` records.

A queued upload creates a ``Dataset`` row (owner, original name, format, size and
the storage location of the file) in the same commit as its ``AnalysisJob``.
This module is the read side: the list and fetch responses behind
``GET /api/datasets`` and ``GET /api/datasets/{dataset_id}``.

Only metadata is served. The file itself stays in object storage and is what the
worker reads; the stored URI is not part of a response, so an unauthenticated
caller does not learn the layout of the data directory.

Every row belongs to the anonymous session that uploaded it
(``app.client_session``), and both readers require that owner. One session
cannot list or fetch another session's rows. A foreign id returns the same
``None`` as a missing id, so the endpoint answers 404 either way.
``deleted_at`` is stamped when a row's file is removed (the stale sweep, or
retention), and a deleted row is left out of the list while still being
fetchable by its owner — a client that asks for an id it already knows is told
the upload expired instead of that the id never existed.
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import select

from app.database import session_scope
from app.models import Dataset

DEFAULT_LIST_LIMIT = 50
MAX_LIST_LIMIT = 200


def _timestamp(value: datetime | None) -> str | None:
    """ISO-8601 for a response, or None. SQLite returns these naive (UTC)."""
    return value.isoformat() if value is not None else None


def dataset_state(dataset: Dataset) -> dict:
    """The API view of one dataset row."""
    return {
        "dataset_id": str(dataset.id),
        "name": dataset.name,
        "original_filename": dataset.original_filename,
        "file_format": dataset.file_format,
        "size_bytes": dataset.size_bytes,
        "row_count": dataset.row_count,
        "column_count": dataset.column_count,
        "created_at": _timestamp(dataset.created_at),
        "deleted_at": _timestamp(dataset.deleted_at),
    }


def list_datasets(owner_id: str, limit: int = DEFAULT_LIST_LIMIT) -> list[dict]:
    """This owner's live datasets, newest first, at most ``limit`` of them.

    Live means its stored file is still there: a pruned upload is not offered,
    because the analysis job that read it has finished and the object is gone.
    The owner is part of the query, not a check after it, so one session can
    never see another's rows even if an id leaks.

    ``limit`` is bounded by the endpoint (1..``MAX_LIST_LIMIT``); it is not
    clamped again here, so an out-of-range value is refused once rather than
    silently accepted in this path and rejected in the other.
    """
    with session_scope() as session:
        rows = session.execute(
            select(Dataset)
            .where(Dataset.owner_id == str(owner_id), Dataset.deleted_at.is_(None))
            .order_by(Dataset.created_at.desc())
            .limit(limit)
        ).scalars().all()
        return [dataset_state(row) for row in rows]


def get_dataset(dataset_id: str, owner_id: str) -> dict | None:
    """One of this owner's dataset rows by id, deleted or not.

    Returns ``None`` for a foreign id exactly as for a missing one, so the
    endpoint cannot confirm that another session's row exists.
    """
    with session_scope() as session:
        row = session.get(Dataset, str(dataset_id))
        if row is None or row.owner_id != str(owner_id):
            return None
        return dataset_state(row)
