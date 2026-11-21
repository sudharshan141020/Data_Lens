"""
Background analysis tasks for DataLens.

The real task definitions (dataset validation, profiling, analytics execution,
result serialization, object storage writes, progress updates) are added here in
Phase 4, after the database models, object storage interface and job status API
exist.

For now this module only exists so ``app.worker`` (whose Celery app includes it)
can be imported without error.
"""

from __future__ import annotations


def _always_available() -> dict:
    """Stub used by any early integration test that wants a known-good task to
    call before the real analysis tasks exist."""
    return {"ok": True}
