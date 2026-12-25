"""Combined upload limits are enforced while streaming.

/api/analyze-combined used to read every file in full and only then sum the
bytes, so ten large files went into memory before the cumulative cap refused
them. Both the per-file cap and the cumulative cap are now checked chunk by
chunk, and the file count is checked before any upload is read.
"""
import asyncio

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from app import jobs
from app import main as main_module
from app.database import create_all, reset_engine, session_scope
from app.main import _read_combined_uploads, app
from app.models import AnalysisJob, Dataset, User

MB = 1024 * 1024


class FakeUpload:
    def __init__(self, total_bytes, name="f.csv"):
        self.remaining = total_bytes
        self.filename = name
        self.bytes_read = 0
        self.reads = 0

    async def read(self, n=-1):
        take = min(self.remaining, n if n and n > 0 else self.remaining)
        self.remaining -= take
        self.bytes_read += take
        self.reads += 1
        return b"x" * take


def _read(files):
    return asyncio.run(_read_combined_uploads(files))


def test_too_many_files_is_refused_before_any_upload_is_read(monkeypatch):
    monkeypatch.setattr(main_module, "MAX_COMBINED_FILES", 3)
    files = [FakeUpload(100, f"f{i}.csv") for i in range(4)]

    with pytest.raises(HTTPException) as exc:
        _read(files)

    assert exc.value.status_code == 400
    assert "Combine at most 3 files" in exc.value.detail
    assert all(upload.bytes_read == 0 for upload in files)


def test_cumulative_overflow_stops_reading_the_file_that_crosses_the_limit(monkeypatch):
    monkeypatch.setattr(main_module, "MAX_COMBINED_UPLOAD_BYTES", 100)
    monkeypatch.setattr(main_module, "MAX_FILE_SIZE_MB", 1)
    first = FakeUpload(60, "a.csv")
    second = FakeUpload(10_000, "b.csv")

    with pytest.raises(HTTPException) as exc:
        _read([first, second])

    assert exc.value.status_code == 400
    assert "limit for a combined analysis" in exc.value.detail
    assert first.bytes_read == 60
    # The second file is read only to one byte past the remaining 40 bytes.
    assert second.bytes_read == 41
    assert second.remaining > 9_000


def test_an_oversized_individual_file_is_abandoned_part_way(monkeypatch):
    monkeypatch.setattr(main_module, "MAX_FILE_SIZE_MB", 0.01)   # ~10 KB
    monkeypatch.setattr(main_module, "MAX_COMBINED_UPLOAD_BYTES", 100 * MB)
    upload = FakeUpload(10 * MB)

    with pytest.raises(HTTPException) as exc:
        _read([upload])

    assert exc.value.status_code == 400
    assert "over the 0.01 MB limit" in exc.value.detail
    assert upload.bytes_read <= 10_486
    assert upload.remaining > 9 * MB


def test_files_exactly_at_both_limits_are_accepted(monkeypatch):
    monkeypatch.setattr(main_module, "MAX_FILE_SIZE_MB", 1)
    monkeypatch.setattr(main_module, "MAX_COMBINED_UPLOAD_BYTES", 100)

    uploads = _read([FakeUpload(40, "a.csv"), FakeUpload(60, "b.csv")])

    assert [(name, len(raw)) for name, raw in uploads] == [("a.csv", 40), ("b.csv", 60)]


def test_many_small_files_are_accepted_when_under_both_limits(monkeypatch):
    monkeypatch.setattr(main_module, "MAX_COMBINED_FILES", 10)
    monkeypatch.setattr(main_module, "MAX_FILE_SIZE_MB", 1)
    monkeypatch.setattr(main_module, "MAX_COMBINED_UPLOAD_BYTES", 1000)
    files = [FakeUpload(10, f"f{i}.csv") for i in range(10)]

    uploads = _read(files)

    assert len(uploads) == 10
    assert sum(len(raw) for _name, raw in uploads) == 100


def test_an_empty_file_counts_nothing_and_is_still_returned(monkeypatch):
    monkeypatch.setattr(main_module, "MAX_COMBINED_UPLOAD_BYTES", 100)
    uploads = _read([FakeUpload(0, "empty.csv"), FakeUpload(20, "b.csv")])
    assert [(name, len(raw)) for name, raw in uploads] == [("empty.csv", 0), ("b.csv", 20)]


# ---------------------------------------------------------------------------
# through the endpoint: no rows, files, owner or cookie are left behind
# ---------------------------------------------------------------------------
@pytest.fixture
def queued(tmp_path, monkeypatch):
    monkeypatch.setenv("DATALENS_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("DATALENS_DB_URL", f"sqlite:///{tmp_path / 'combined.db'}")
    monkeypatch.setenv(jobs.MODE_ENV, jobs.CELERY)
    reset_engine()
    create_all()
    yield tmp_path
    reset_engine()


def _counts():
    with session_scope() as session:
        return {
            "jobs": session.query(AnalysisJob).count(),
            "datasets": session.query(Dataset).count(),
            "users": session.query(User).count(),
        }


def test_a_cumulative_overflow_leaves_no_job_row_object_cookie_or_owner(queued, monkeypatch):
    monkeypatch.setattr(main_module, "MAX_COMBINED_UPLOAD_BYTES", 10)
    client = TestClient(app)
    resp = client.post("/api/analyze-combined", files=[
        ("files", ("a.csv", b"a,b\n1,2\n", "text/csv")),
        ("files", ("b.csv", b"c,d\n3,4\n", "text/csv")),
    ])

    assert resp.status_code == 400
    assert "limit for a combined analysis" in resp.json()["detail"]
    assert "set-cookie" not in resp.headers
    assert client.cookies.get("datalens_client") is None
    assert _counts() == {"jobs": 0, "datasets": 0, "users": 0}
    assert [p for p in (queued / "data").rglob("*") if p.is_file()] == []


def test_too_many_files_through_the_endpoint_leaves_nothing_behind(queued, monkeypatch):
    monkeypatch.setattr(main_module, "MAX_COMBINED_FILES", 2)
    client = TestClient(app)
    resp = client.post("/api/analyze-combined", files=[
        ("files", ("a.csv", b"a,b\n1,2\n", "text/csv")),
        ("files", ("b.csv", b"c,d\n3,4\n", "text/csv")),
        ("files", ("c.csv", b"e,f\n5,6\n", "text/csv")),
    ])

    assert resp.status_code == 400
    assert "Combine at most 2 files" in resp.json()["detail"]
    assert "set-cookie" not in resp.headers
    assert _counts() == {"jobs": 0, "datasets": 0, "users": 0}


def test_the_individual_upload_cap_still_wins_for_a_combined_file(queued, monkeypatch):
    monkeypatch.setattr(main_module, "MAX_FILE_SIZE_MB", 1)
    client = TestClient(app)
    big = b"a,b\n" + b"1,2\n" * 400_000
    resp = client.post("/api/analyze-combined", files=[
        ("files", ("a.csv", b"a,b\n1,2\n", "text/csv")),
        ("files", ("b.csv", big, "text/csv")),
    ])

    assert resp.status_code == 400
    assert "over the 1 MB limit" in resp.json()["detail"]
    assert _counts() == {"jobs": 0, "datasets": 0, "users": 0}
