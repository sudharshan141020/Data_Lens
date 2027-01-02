"""F-3: anonymous session ownership.

Two browsers get two cookie jars. The tests here prove that one session cannot
read, cancel, retry or download another session's queued job, cannot list or
fetch another session's datasets, and that a missing or malformed cookie means
"no session" instead of "the shared owner".

They also pin the properties the design promises: one owner per session, the
raw token never in the database, cookie attributes, legacy shared-owner rows
inaccessible, share links still public without a cookie, and inline mode still
stateless.
"""
import json
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta

import pandas as pd
import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session
from starlette.requests import Request

from app import client_session, jobs, rate_limit, storage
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
ANON_EMAIL_LIKE = "anon-%@anonymous.invalid"


@pytest.fixture
def queued(tmp_path, monkeypatch):
    """A throwaway database + data dir, with the worker running eagerly."""
    monkeypatch.setenv("DATALENS_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("DATALENS_DB_URL", f"sqlite:///{tmp_path / 'ownership.db'}")
    monkeypatch.setenv(jobs.MODE_ENV, jobs.CELERY)
    reset_engine()
    create_all()

    from app.worker import app as celery_app

    celery_app.conf.task_always_eager = True
    celery_app.conf.task_eager_propagates = False
    yield tmp_path
    celery_app.conf.task_always_eager = False
    reset_engine()


def _post(client, name="d.csv", data=None, headers=None):
    return client.post(
        "/api/analyze",
        files={"file": (name, data if data is not None else CSV, "text/csv")},
        headers=headers,
    )


def _upload(client, name="d.csv"):
    resp = _post(client, name=name)
    assert resp.status_code == 202
    return resp.json()["job_id"]


def _session_client() -> tuple[TestClient, str]:
    token = client_session.new_token()
    owner_id = client_session.owner_id_for_token(token)
    client_session.ensure_owner(owner_id)
    client = TestClient(app)
    client.cookies.set(client_session.COOKIE_NAME, token)
    return client, owner_id


def _token_of(client) -> str:
    token = client.cookies.get(client_session.COOKIE_NAME)
    assert token
    return token


def _token_from_set_cookie(resp) -> str:
    header = resp.headers["set-cookie"]
    name, _, rest = header.partition("=")
    assert name == client_session.COOKIE_NAME
    return rest.split(";", 1)[0]


def _anon_user_count() -> int:
    with session_scope() as session:
        return session.query(User).filter(User.email.like(ANON_EMAIL_LIKE)).count()


def _set_owner_created_at(owner_id: str, when: datetime) -> None:
    with session_scope() as session:
        session.get(User, owner_id).created_at = when


def _replay_client(token: str) -> TestClient:
    client = TestClient(app)
    client.cookies.set(client_session.COOKIE_NAME, token)
    return client


def _insert_job(
    owner_id: str,
    status: str = JobStatus.QUEUED,
    filename: str = "stranded.csv",
    with_file: bool = True,
) -> tuple[str, str | None, str]:
    """A row as a crash or a worker leaves it, for tests that need a known owner.

    Returns ``(job_id, upload_uri or None, dataset_id)``.
    """
    job_id = str(uuid.uuid4())
    dataset_id = str(uuid.uuid4())
    uri = None
    if with_file:
        uri = storage.storage_uri_for_upload(filename, owner_id, job_id)
        storage.write_dataset_file(uri, CSV, len(CSV))
    with session_scope() as session:
        session.add(Dataset(
            id=dataset_id,
            owner_id=owner_id,
            name=filename,
            original_filename=filename,
            file_format="csv",
            storage_uri=uri or f"datalens://unused/{job_id}",
            size_bytes=len(CSV) if uri else 0,
        ))
        session.add(AnalysisJob(
            id=job_id,
            owner_id=owner_id,
            dataset_id=dataset_id,
            job_type=JobType.ANALYZE,
            status=status,
            progress=10 if status == JobStatus.PROCESSING else 0,
            current_stage=STAGES[status],
            config={"filename": filename, "column_overrides": None, "upload_uri": uri},
            error_info=(
                {"message": "The analysis failed.", "status_code": 500}
                if status == JobStatus.FAILED else None
            ),
        ))
    return job_id, uri, dataset_id


# ---------------------------------------------------------------------------
# cross-session denial: all six endpoints
# ---------------------------------------------------------------------------
def test_two_sessions_cannot_read_each_others_jobs(queued):
    alice, bob = TestClient(app), TestClient(app)
    alice_job = _upload(alice)

    assert alice.get(f"/api/jobs/{alice_job}").status_code == 200
    denied = bob.get(f"/api/jobs/{alice_job}")
    assert denied.status_code == 404
    assert denied.json()["detail"] == "No such analysis job."
    # The denial did not mint an identity, so bob still has no cookie.
    assert client_session.COOKIE_NAME not in bob.cookies


def test_two_sessions_cannot_download_each_others_artifacts(queued):
    alice, bob = TestClient(app), TestClient(app)
    resp = alice.post(
        "/api/export/cleaned-csv", files={"file": ("d.csv", CSV, "text/csv")}
    )
    assert resp.status_code == 202
    job_id = resp.json()["job_id"]

    assert alice.get(f"/api/jobs/{job_id}/download").status_code == 200
    assert bob.get(f"/api/jobs/{job_id}/download").status_code == 404


def test_a_foreign_session_cannot_cancel_a_job(queued, monkeypatch):
    def stays_queued(job_id, job_type):
        return None

    monkeypatch.setattr(jobs, "_enqueue", stays_queued)
    alice, bob = TestClient(app), TestClient(app)
    job_id = _upload(alice)
    with session_scope() as session:
        before = session.get(AnalysisJob, job_id)
        upload_uri = before.config["upload_uri"]
        assert before.status == JobStatus.QUEUED

    denied = bob.post(f"/api/jobs/{job_id}/cancel")
    assert denied.status_code == 404
    assert denied.json()["detail"] == "No such analysis job."

    with session_scope() as session:
        job = session.get(AnalysisJob, job_id)
        assert job.status == JobStatus.QUEUED
        assert job.error_info is None
        assert job.completed_at is None
    assert storage.object_exists(upload_uri)

    # The owner is still able to cancel its own job.
    assert alice.post(f"/api/jobs/{job_id}/cancel").status_code == 200


def test_a_foreign_session_cannot_retry_a_job(queued):
    alice, bob = TestClient(app), TestClient(app)
    job_id = _upload(alice, name="notes.txt")  # unsupported -> failed, keeps upload
    with session_scope() as session:
        before = session.get(AnalysisJob, job_id)
        assert before.status == JobStatus.FAILED
        upload_uri = before.config["upload_uri"]
        error_info = dict(before.error_info)

    denied = bob.post(f"/api/jobs/{job_id}/retry")
    assert denied.status_code == 404
    assert denied.json()["detail"] == "No such analysis job."

    with session_scope() as session:
        job = session.get(AnalysisJob, job_id)
        assert job.status == JobStatus.FAILED
        assert job.retry_count == 0
        assert job.error_info == error_info
    assert storage.object_exists(upload_uri)

    assert alice.post(f"/api/jobs/{job_id}/retry").status_code == 202


def test_two_sessions_see_only_their_own_datasets(queued):
    alice, bob = TestClient(app), TestClient(app)
    _upload(alice, name="a1.csv")
    _upload(alice, name="a2.csv")
    _upload(bob, name="b1.csv")

    alice_list = alice.get("/api/datasets").json()["datasets"]
    bob_list = bob.get("/api/datasets").json()["datasets"]
    assert [d["name"] for d in alice_list] == ["a2.csv", "a1.csv"]
    assert [d["name"] for d in bob_list] == ["b1.csv"]

    alice_dataset = alice_list[0]["dataset_id"]
    assert alice.get(f"/api/datasets/{alice_dataset}").status_code == 200
    denied = bob.get(f"/api/datasets/{alice_dataset}")
    assert denied.status_code == 404
    assert denied.json()["detail"] == "No such dataset."


def test_a_pruned_dataset_is_still_hidden_from_another_session(queued):
    alice, bob = TestClient(app), TestClient(app)
    _upload(alice)
    dataset_id = alice.get("/api/datasets").json()["datasets"][0]["dataset_id"]

    with session_scope() as session:
        session.get(Dataset, dataset_id).deleted_at = jobs._now() - timedelta(hours=1)

    # The owner can still ask about an id it already knows and learn it expired.
    body = alice.get(f"/api/datasets/{dataset_id}").json()
    assert body["deleted_at"] is not None
    # A different session cannot even learn that.
    assert bob.get(f"/api/datasets/{dataset_id}").status_code == 404


# ---------------------------------------------------------------------------
# missing and malformed cookies
# ---------------------------------------------------------------------------
def test_reads_without_a_cookie_return_nothing_and_mint_nothing(queued):
    anon = TestClient(app)

    listed = anon.get("/api/datasets")
    assert listed.status_code == 200
    assert listed.json() == {"datasets": []}
    assert "set-cookie" not in listed.headers

    assert anon.get(f"/api/datasets/{uuid.uuid4()}").status_code == 404
    assert anon.get(f"/api/jobs/{uuid.uuid4()}").status_code == 404
    assert anon.get(f"/api/jobs/{uuid.uuid4()}/download").status_code == 404
    assert anon.post(f"/api/jobs/{uuid.uuid4()}/cancel").status_code == 404
    assert anon.post(f"/api/jobs/{uuid.uuid4()}/retry").status_code == 404
    assert client_session.COOKIE_NAME not in anon.cookies
    assert _anon_user_count() == 0


def test_malformed_and_unknown_cookies_fail_closed(queued):
    alice, bob = TestClient(app), TestClient(app)
    job_id = _upload(alice)
    dataset_id = alice.get("/api/datasets").json()["datasets"][0]["dataset_id"]

    for bad in ("short", "A" * 43, "not a cookie value!", "x" * 44):
        probe = TestClient(app)
        probe.cookies.set(client_session.COOKIE_NAME, bad)

        assert probe.get("/api/datasets").json() == {"datasets": []}
        assert probe.get(f"/api/datasets/{dataset_id}").status_code == 404
        assert probe.get(f"/api/jobs/{job_id}").status_code == 404
        assert probe.post(f"/api/jobs/{job_id}/cancel").status_code == 404
        assert probe.post(f"/api/jobs/{job_id}/retry").status_code == 404

    # A read never turns a malformed cookie into a stored owner.
    assert _anon_user_count() == 1


# ---------------------------------------------------------------------------
# cookie attributes and identity lifecycle
# ---------------------------------------------------------------------------
def test_the_session_cookie_has_the_agreed_attributes(queued):
    client = TestClient(app)
    resp = _post(client)
    header = resp.headers["set-cookie"].lower()

    assert f"{client_session.COOKIE_NAME}=" in header
    assert "httponly" in header
    assert "samesite=lax" in header
    assert "path=/" in header
    assert "max-age=86400" in header
    # Host-only: no Domain attribute. Plain HTTP in the test: no Secure.
    assert "domain" not in header
    assert "secure" not in header


def test_the_session_cookie_is_secure_over_https(queued):
    client = TestClient(app, base_url="https://testserver")
    resp = _post(client)
    assert "secure" in resp.headers["set-cookie"].lower()


def test_one_user_row_per_session(queued):
    alice = TestClient(app)
    for _ in range(3):
        _upload(alice)
    bob = TestClient(app)
    _upload(bob)

    assert _anon_user_count() == 2
    with session_scope() as session:
        alice_owner = session.query(User).filter(User.email.like(ANON_EMAIL_LIKE)).first()
        assert alice_owner.password_hash == client_session.PASSWORD_HASH
        owners = {job.owner_id for job in session.query(AnalysisJob).all()}
        assert len(owners) == 2


def test_the_raw_session_token_is_never_stored(queued):
    client = TestClient(app)
    _upload(client)
    token = _token_of(client)
    owner_id = client_session.owner_id_for_token(token)

    with session_scope() as session:
        for user in session.query(User):
            assert token not in user.id
            assert token not in user.email
            assert token not in user.password_hash
            assert user.id == owner_id
        for dataset in session.query(Dataset):
            assert token not in dataset.storage_uri
            assert token not in dataset.name
        for job in session.query(AnalysisJob):
            assert token not in json.dumps(job.config, default=str)
            assert token not in json.dumps(job.result_reference, default=str)
            assert job.owner_id == owner_id


# ---------------------------------------------------------------------------
# SQL-level owner checks
# ---------------------------------------------------------------------------
def test_cancel_and_retry_put_the_owner_in_the_write(queued):
    """A direct call with the wrong owner changes nothing, even with the id."""
    alice, alice_owner = _session_client()
    bob_owner = client_session.owner_id_for_token(client_session.new_token())
    client_session.ensure_owner(bob_owner)

    queued_id, upload_uri, _dataset = _insert_job(alice_owner)
    with pytest.raises(LookupError):
        jobs.cancel_job(queued_id, bob_owner)
    with session_scope() as session:
        assert session.get(AnalysisJob, queued_id).status == JobStatus.QUEUED
    assert storage.object_exists(upload_uri)

    failed_id, _uri, _dataset = _insert_job(alice_owner, status=JobStatus.FAILED)
    with pytest.raises(LookupError):
        jobs.retry_job(failed_id, bob_owner)
    with session_scope() as session:
        job = session.get(AnalysisJob, failed_id)
        assert job.status == JobStatus.FAILED
        assert job.retry_count == 0


# ---------------------------------------------------------------------------
# legacy shared-owner rows stay inaccessible
# ---------------------------------------------------------------------------
def test_legacy_shared_owner_rows_are_not_reachable_from_a_session(queued):
    legacy_owner = jobs._anonymous_owner_id()
    job_id, _uri, dataset_id = _insert_job(legacy_owner)

    client = TestClient(app)
    _upload(client)  # give this browser a real session

    assert client.get(f"/api/datasets/{dataset_id}").status_code == 404
    assert client.get(f"/api/jobs/{job_id}").status_code == 404
    assert client.get(f"/api/jobs/{job_id}/download").status_code == 404
    assert client.post(f"/api/jobs/{job_id}/cancel").status_code == 404
    assert client.post(f"/api/jobs/{job_id}/retry").status_code == 404
    assert client.get("/api/datasets").json()["datasets"][0]["dataset_id"] != dataset_id

    # Fail closed means inaccessible, not deleted: the legacy row and its owner
    # are still there for the retention policy to handle later.
    with session_scope() as session:
        assert session.get(AnalysisJob, job_id).status == JobStatus.QUEUED
        assert session.get(Dataset, dataset_id) is not None
        assert session.get(User, legacy_owner).email == jobs.ANONYMOUS_EMAIL


# ---------------------------------------------------------------------------
# share links and inline mode are unchanged
# ---------------------------------------------------------------------------
def test_a_share_link_still_opens_without_a_session_cookie(queued):
    creator = TestClient(app)
    created = creator.post(
        "/api/share",
        json={"file_name": "d.csv", "kpis": {}, "v2": {"note": "public"}},
    )
    assert created.status_code == 200
    token = created.json()["token"]
    # Creating a share does not create an owner or a session cookie.
    assert "set-cookie" not in created.headers

    reader = TestClient(app)
    opened = reader.get(f"/api/share/{token}")
    assert opened.status_code == 200
    assert opened.json()["v2"] == {"note": "public"}
    assert client_session.COOKIE_NAME not in reader.cookies


def test_inline_mode_sets_no_cookie_and_stores_nothing(queued, monkeypatch):
    monkeypatch.setenv(jobs.MODE_ENV, jobs.INLINE)
    client = TestClient(app)

    resp = _post(client)

    assert resp.status_code == 200
    assert "set-cookie" not in resp.headers
    assert client_session.COOKIE_NAME not in client.cookies
    with session_scope() as session:
        assert session.query(AnalysisJob).count() == 0
        assert session.query(Dataset).count() == 0
        assert session.query(User).count() == 0


# ---------------------------------------------------------------------------
# server-side session expiration
# ---------------------------------------------------------------------------
def test_valid_session_is_accepted_before_expiry(queued):
    client = TestClient(app)
    job_id = _upload(client)
    token = _token_of(client)
    owner_id = client_session.owner_id_for_token(token)
    dataset_id = client.get("/api/datasets").json()["datasets"][0]["dataset_id"]

    _set_owner_created_at(owner_id, datetime.now(UTC) - timedelta(hours=1))

    assert client_session.session_is_active(owner_id)
    assert client.get(f"/api/jobs/{job_id}").status_code == 200
    assert client.get(f"/api/datasets/{dataset_id}").status_code == 200
    assert [d["dataset_id"] for d in client.get("/api/datasets").json()["datasets"]] == [dataset_id]


def test_expired_token_replay_using_backdated_created_at_is_rejected(queued):
    client = TestClient(app)
    job_id = _upload(client)
    token = _token_of(client)
    owner_id = client_session.owner_id_for_token(token)
    _set_owner_created_at(
        owner_id,
        datetime.now(UTC) - timedelta(hours=client_session._session_hours() + 1),
    )

    replay = _replay_client(token)
    denied = replay.get(f"/api/jobs/{job_id}")
    assert denied.status_code == 404
    assert denied.json()["detail"] == "No such analysis job."
    assert replay.get("/api/datasets").json() == {"datasets": []}
    assert not client_session.session_is_active(owner_id)


def test_expired_session_is_denied_on_all_protected_endpoints(queued):
    client, owner_id = _session_client()
    job_id, _uri, dataset_id = _insert_job(owner_id)
    _set_owner_created_at(
        owner_id,
        datetime.now(UTC) - timedelta(hours=client_session._session_hours() + 1),
    )

    assert client.get("/api/datasets").json() == {"datasets": []}
    assert client.get(f"/api/datasets/{dataset_id}").status_code == 404
    assert client.get(f"/api/jobs/{job_id}").status_code == 404
    assert client.get(f"/api/jobs/{job_id}/download").status_code == 404
    assert client.post(f"/api/jobs/{job_id}/cancel").status_code == 404
    assert client.post(f"/api/jobs/{job_id}/retry").status_code == 404

    with session_scope() as session:
        assert session.get(AnalysisJob, job_id).status == JobStatus.QUEUED
        assert session.get(Dataset, dataset_id) is not None
    assert _anon_user_count() == 1


def test_expired_token_on_queued_write_creates_a_new_owner(queued):
    client = TestClient(app)
    old_job = _upload(client)
    old_token = _token_of(client)
    old_owner = client_session.owner_id_for_token(old_token)
    old_dataset = client.get("/api/datasets").json()["datasets"][0]["dataset_id"]
    _set_owner_created_at(
        old_owner,
        datetime.now(UTC) - timedelta(hours=client_session._session_hours() + 1),
    )

    resp = _post(client)
    assert resp.status_code == 202
    new_job = resp.json()["job_id"]
    new_token = _token_of(client)
    assert new_token != old_token
    new_owner = client_session.owner_id_for_token(new_token)
    assert new_owner != old_owner
    assert _anon_user_count() == 2

    assert client.get(f"/api/jobs/{new_job}").status_code == 200
    datasets = client.get("/api/datasets").json()["datasets"]
    assert [d["dataset_id"] for d in datasets] != [old_dataset]
    assert all(d["dataset_id"] != old_dataset for d in datasets)

    # The old token is still expired when replayed.
    assert _replay_client(old_token).get(f"/api/jobs/{old_job}").status_code == 404


def test_expired_session_old_owner_data_stays_inaccessible_and_not_deleted(queued):
    client = TestClient(app)
    old_job = _upload(client)
    old_token = _token_of(client)
    old_owner = client_session.owner_id_for_token(old_token)
    old_dataset = client.get("/api/datasets").json()["datasets"][0]["dataset_id"]
    _set_owner_created_at(
        old_owner,
        datetime.now(UTC) - timedelta(hours=client_session._session_hours() + 1),
    )

    fresh = TestClient(app)
    _upload(fresh)

    assert fresh.get(f"/api/jobs/{old_job}").status_code == 404
    assert fresh.get(f"/api/jobs/{old_job}/download").status_code == 404
    assert fresh.get(f"/api/datasets/{old_dataset}").status_code == 404
    assert fresh.post(f"/api/jobs/{old_job}/cancel").status_code == 404
    assert fresh.post(f"/api/jobs/{old_job}/retry").status_code == 404
    replay = _replay_client(old_token)
    assert replay.get(f"/api/jobs/{old_job}").status_code == 404
    assert replay.get(f"/api/datasets/{old_dataset}").status_code == 404

    with session_scope() as session:
        assert session.get(AnalysisJob, old_job) is not None
        assert session.get(Dataset, old_dataset) is not None
        assert session.get(User, old_owner) is not None


def test_cookie_max_age_is_the_remaining_session_lifetime(queued, monkeypatch):
    fixed_now = datetime(2026, 6, 15, 12, 0, tzinfo=UTC)
    monkeypatch.setattr(client_session, "_now", lambda: fixed_now)
    client, owner_id = _session_client()
    _set_owner_created_at(owner_id, fixed_now - timedelta(hours=6))

    resp = _post(client)

    assert resp.status_code == 202
    assert "max-age=64800" in resp.headers["set-cookie"].lower()


def test_read_requests_do_not_refresh_the_session_cookie(queued):
    client, owner_id = _session_client()
    job_id, _uri, dataset_id = _insert_job(owner_id)
    past = datetime.now(UTC) - timedelta(hours=6)
    _set_owner_created_at(owner_id, past)

    for path in ("/api/datasets", f"/api/datasets/{dataset_id}", f"/api/jobs/{job_id}"):
        resp = client.get(path)
        assert resp.status_code == 200
        assert "set-cookie" not in resp.headers

    with session_scope() as session:
        stored = session.get(User, owner_id).created_at
    assert client_session._as_utc(stored) == past


def test_session_expiry_handles_naive_and_aware_utc_timestamps(queued, monkeypatch):
    fixed_now = datetime(2026, 6, 15, 12, 0, tzinfo=UTC)
    monkeypatch.setattr(client_session, "_now", lambda: fixed_now)
    naive_created = (fixed_now - timedelta(hours=1)).replace(tzinfo=None)
    aware_created = fixed_now - timedelta(hours=1)

    assert client_session.session_expires_at(naive_created) == (
        client_session.session_expires_at(aware_created)
    )
    assert client_session.session_expires_at(naive_created) == fixed_now + timedelta(
        hours=client_session._session_hours() - 1
    )

    client, owner_id = _session_client()
    _set_owner_created_at(owner_id, naive_created)
    assert client_session.session_is_active(owner_id)
    assert client_session.remaining_session_seconds(owner_id) == int(
        (client_session._session_hours() - 1) * 3600
    )

    _set_owner_created_at(
        owner_id,
        (fixed_now - timedelta(hours=client_session._session_hours() + 1)).replace(tzinfo=None),
    )
    assert not client_session.session_is_active(owner_id)


def test_session_owner_must_be_an_anonymous_session_account(queued):
    token = client_session.new_token()
    owner_id = client_session.owner_id_for_token(token)
    with session_scope() as session:
        session.add(User(id=owner_id, email="real@example.com", password_hash=client_session.PASSWORD_HASH))

    client = _replay_client(token)
    assert not client_session.session_is_active(owner_id)
    assert client.get("/api/datasets").json() == {"datasets": []}
    assert client.get(f"/api/jobs/{uuid.uuid4()}").status_code == 404


@pytest.mark.parametrize(
    "email, password_hash",
    [
        (None, client_session.PASSWORD_HASH),
        ("anon-{other}@anonymous.invalid", client_session.PASSWORD_HASH),
        ("anon-{owner}@anonymous.invalid", "pbkdf2:real-password-hash"),
        ("anon-{owner}@anonymous.invalid", "!anonymous-no-login"),
    ],
)
def test_ensure_owner_fails_closed_for_an_existing_non_session_row(queued, email, password_hash):
    owner_id = client_session.owner_id_for_token(client_session.new_token())
    other = client_session.owner_id_for_token(client_session.new_token())
    with session_scope() as session:
        session.add(User(
            id=owner_id,
            email=(
                email.format(owner=owner_id, other=other)
                if email is not None
                else "real@example.com"
            ),
            password_hash=password_hash,
        ))

    with pytest.raises(RuntimeError, match="not an anonymous session account"):
        client_session.ensure_owner(owner_id)

    with session_scope() as session:
        row = session.get(User, owner_id)
        assert row.email == (
            email.format(owner=owner_id, other=other) if email is not None else "real@example.com"
        )
        assert row.password_hash == password_hash
        assert session.query(AnalysisJob).count() == 0


def test_anonymous_looking_row_with_a_real_password_hash_cannot_be_reused(queued):
    token = client_session.new_token()
    owner_id = client_session.owner_id_for_token(token)
    with session_scope() as session:
        session.add(User(
            id=owner_id,
            email=client_session._anonymous_email(owner_id),
            password_hash="pbkdf2:real-password-hash",
        ))
    client = _replay_client(token)
    assert not client_session.session_is_active(owner_id)
    assert client.get("/api/datasets").json() == {"datasets": []}

    resp = _post(client)
    assert resp.status_code == 202
    new_token = _token_from_set_cookie(resp)
    assert new_token != token
    with session_scope() as session:
        job = session.get(AnalysisJob, resp.json()["job_id"])
        assert job.owner_id != owner_id
        existing = session.get(User, owner_id)
        assert existing.password_hash == "pbkdf2:real-password-hash"
    assert _anon_user_count() == 2


# ---------------------------------------------------------------------------
# reverse-proxy HTTPS detection
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "trusted, header, expected",
    [
        (1, "https", True),
        (1, "http", False),
        (1, "http, https", True),
        (1, "https, http", False),
        (1, "HTTPS", True),
        (1, "", False),
        (1, "   ", False),
        (1, "ht tps", False),
        (1, "https://", False),
        (1, None, False),
        (0, "https", False),
        # With two trusted proxies, the value appended by the outermost one is
        # at -2, and fewer than two values cannot cover both proxies.
        (2, "https", False),
        (2, "http, https", False),
        (2, "https, http", True),
        (2, "https, https", True),
        (2, "http, http, https", False),
    ],
)
def test_forwarded_proto_controls_secure_cookie(queued, monkeypatch, trusted, header, expected):
    monkeypatch.setattr(rate_limit, "TRUSTED_PROXIES", trusted)
    client = TestClient(app, base_url="http://testserver")
    headers = {"X-Forwarded-Proto": header} if header is not None else None
    resp = _post(client, headers=headers)

    assert resp.status_code == 202
    assert ("secure" in resp.headers["set-cookie"].lower()) is expected


def test_explicit_cookie_secure_overrides(queued, monkeypatch):
    monkeypatch.setattr(rate_limit, "TRUSTED_PROXIES", 0)
    monkeypatch.setenv("DATALENS_COOKIE_SECURE", "always")
    resp = _post(TestClient(app, base_url="http://testserver"))
    assert "secure" in resp.headers["set-cookie"].lower()

    monkeypatch.setattr(rate_limit, "TRUSTED_PROXIES", 1)
    monkeypatch.setenv("DATALENS_COOKIE_SECURE", "never")
    resp = _post(TestClient(app, base_url="https://testserver"))
    assert "secure" not in resp.headers["set-cookie"].lower()


# ---------------------------------------------------------------------------
# review hardening: boundaries, configuration, failures and concurrency
# ---------------------------------------------------------------------------
def test_exact_expiry_boundary_is_denied(queued, monkeypatch):
    fixed_now = datetime(2026, 6, 15, 12, 0, tzinfo=UTC)
    monkeypatch.setattr(client_session, "_now", lambda: fixed_now)
    client, owner_id = _session_client()
    job_id, _uri, _dataset = _insert_job(owner_id)
    lifetime = timedelta(hours=client_session._session_hours())

    # One second before ``now == expires_at`` the session is still active.
    _set_owner_created_at(owner_id, fixed_now + timedelta(seconds=1) - lifetime)
    assert client_session.session_is_active(owner_id)
    assert client_session.remaining_session_seconds(owner_id) == 1
    assert client.get(f"/api/jobs/{job_id}").status_code == 200

    # At exactly ``now == expires_at`` the session is expired.
    _set_owner_created_at(owner_id, fixed_now - lifetime)
    assert not client_session.session_is_active(owner_id)
    assert client_session.remaining_session_seconds(owner_id) == 0
    denied = client.get(f"/api/jobs/{job_id}")
    assert denied.status_code == 404
    assert "set-cookie" not in denied.headers


@pytest.mark.parametrize(
    "raw",
    ["abc", "0", "-1", "nan", "inf", "-inf", "1e300", "999999999999"],
)
def test_unusable_session_hours_fall_back_to_the_default(queued, monkeypatch, raw):
    monkeypatch.setenv(client_session.SESSION_HOURS_ENV, raw)

    assert client_session._session_hours() == client_session.DEFAULT_SESSION_HOURS
    start = datetime(2026, 1, 1, tzinfo=UTC)
    assert client_session.session_expires_at(start) == start + timedelta(
        hours=client_session.DEFAULT_SESSION_HOURS
    )
    # A queued write must not turn bad configuration into a 500.
    resp = _post(TestClient(app))
    assert resp.status_code == 202
    assert "max-age=86400" in resp.headers["set-cookie"].lower()


@pytest.mark.parametrize("raw, expected", [("12", 12.0), ("0.5", 0.5), (" 6 ", 6.0)])
def test_valid_session_hours_are_used(queued, monkeypatch, raw, expected):
    monkeypatch.setenv(client_session.SESSION_HOURS_ENV, raw)

    assert client_session._session_hours() == expected
    start = datetime(2026, 1, 1, tzinfo=UTC)
    assert client_session.session_expires_at(start) == start + timedelta(hours=expected)


@pytest.mark.parametrize("cookie", ["short", "A" * 43, "not a cookie value!", "A" * 43 + "\n"])
def test_invalid_cookie_on_queued_write_mints_a_new_session(queued, cookie):
    client = TestClient(app)
    client.cookies.set(client_session.COOKIE_NAME, cookie)

    resp = _post(client)

    assert resp.status_code == 202
    new_token = _token_from_set_cookie(resp)
    assert client_session._TOKEN_RE.fullmatch(new_token)
    new_owner = client_session.owner_id_for_token(new_token)
    with session_scope() as session:
        job = session.get(AnalysisJob, resp.json()["job_id"])
        assert job.owner_id == new_owner
        assert session.get(User, new_owner) is not None
    assert _anon_user_count() == 1


def test_unknown_cookie_on_queued_write_mints_a_new_session(queued):
    unknown = client_session.new_token()
    client = _replay_client(unknown)
    old_owner = client_session.owner_id_for_token(unknown)

    resp = _post(client)

    assert resp.status_code == 202
    new_token = _token_from_set_cookie(resp)
    assert new_token != unknown
    assert client_session.owner_id_for_token(new_token) != old_owner
    with session_scope() as session:
        assert session.get(User, old_owner) is None
        assert session.get(AnalysisJob, resp.json()["job_id"]).owner_id == client_session.owner_id_for_token(new_token)
    assert _anon_user_count() == 1


def test_non_anonymous_owner_on_queued_write_mints_a_new_session(queued):
    token = client_session.new_token()
    owner_id = client_session.owner_id_for_token(token)
    with session_scope() as session:
        session.add(User(id=owner_id, email="real@example.com", password_hash=client_session.PASSWORD_HASH))
    client = _replay_client(token)

    resp = _post(client)

    assert resp.status_code == 202
    new_token = _token_from_set_cookie(resp)
    assert new_token != token
    with session_scope() as session:
        job = session.get(AnalysisJob, resp.json()["job_id"])
        assert job.owner_id != owner_id
    assert _anon_user_count() == 1


def test_write_at_the_exact_expiry_boundary_mints_a_new_session(queued):
    client, owner_id = _session_client()
    old_token = _token_of(client)
    lifetime = timedelta(hours=client_session._session_hours())
    _set_owner_created_at(owner_id, datetime.now(UTC) - lifetime)

    resp = _post(client)

    assert resp.status_code == 202
    new_token = _token_from_set_cookie(resp)
    assert new_token != old_token
    assert _anon_user_count() == 2
    header = resp.headers["set-cookie"].lower()
    max_age = int(header.split("max-age=", 1)[1].split(";", 1)[0])
    assert 86399 <= max_age <= 86400


_ORDERS = pd.DataFrame({
    "Customer ID": range(1000, 1030),
    "Order Date": pd.date_range("2024-01-01", periods=30, freq="D").astype(str),
    "Sales": [100 + i * 5 for i in range(30)],
}).to_csv(index=False).encode()
_CUSTOMERS = pd.DataFrame({
    "Customer ID": range(1000, 1030),
    "Customer Segment": ["Consumer", "Corporate", "Home Office"] * 10,
}).to_csv(index=False).encode()

_WRITE_REQUESTS = [
    ("analyze", lambda c: c.post("/api/analyze", files={"file": ("d.csv", CSV, "text/csv")})),
    ("compare", lambda c: c.post("/api/compare", files={
        "file_a": ("a.csv", CSV, "text/csv"),
        "file_b": ("b.csv", CSV, "text/csv"),
    })),
    ("combined", lambda c: c.post(
        "/api/analyze-combined",
        files=[("files", ("a.csv", CSV, "text/csv")), ("files", ("b.csv", CSV, "text/csv"))],
    )),
    ("joined", lambda c: c.post("/api/analyze-joined", files=[
        ("files", ("orders.csv", _ORDERS, "text/csv")),
        ("files", ("customers.csv", _CUSTOMERS, "text/csv")),
    ])),
    ("cleaned-csv", lambda c: c.post(
        "/api/export/cleaned-csv", files={"file": ("d.csv", CSV, "text/csv")}
    )),
    ("pdf", lambda c: c.post("/api/export/pdf", json={"file_name": "d.csv", "v2": {"note": "x"}})),
    ("html", lambda c: c.post("/api/export/html", json={"file_name": "d.csv", "v2": {"note": "x"}})),
    ("code", lambda c: c.post("/api/export/code", json={"file_name": "d.csv", "v2": {"note": "x"}})),
]


@pytest.mark.parametrize("name, send", _WRITE_REQUESTS, ids=[name for name, _ in _WRITE_REQUESTS])
def test_expired_token_on_every_queued_write_mints_a_new_owner(queued, name, send):
    client = TestClient(app)
    assert send(client).status_code == 202
    old_token = _token_of(client)
    old_owner = client_session.owner_id_for_token(old_token)
    _set_owner_created_at(
        old_owner,
        datetime.now(UTC) - timedelta(hours=client_session._session_hours() + 1),
    )

    resp = send(client)

    assert resp.status_code == 202, name
    new_token = _token_of(client)
    assert new_token != old_token, name
    new_owner = client_session.owner_id_for_token(new_token)
    assert new_owner != old_owner, name
    with session_scope() as session:
        job = session.get(AnalysisJob, resp.json()["job_id"])
        assert job.owner_id == new_owner, name
    assert _anon_user_count() == 2, name


def test_expired_token_on_reads_and_destructive_endpoints_never_mints(queued):
    client, owner_id = _session_client()
    job_id, _uri, dataset_id = _insert_job(owner_id)
    _set_owner_created_at(
        owner_id,
        datetime.now(UTC) - timedelta(hours=client_session._session_hours() + 1),
    )

    for method, path in [
        ("get", "/api/datasets"),
        ("get", f"/api/datasets/{dataset_id}"),
        ("get", f"/api/jobs/{job_id}"),
        ("get", f"/api/jobs/{job_id}/download"),
        ("post", f"/api/jobs/{job_id}/cancel"),
        ("post", f"/api/jobs/{job_id}/retry"),
    ]:
        resp = getattr(client, method)(path)
        assert "set-cookie" not in resp.headers, path
    assert _anon_user_count() == 1
    assert _token_of(client) is not None


def test_database_lookup_failure_does_not_authorize_a_session(queued, monkeypatch):
    client, owner_id = _session_client()
    token = _token_of(client)
    _insert_job(owner_id)

    def broken():
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(client_session, "session_scope", broken)
    with pytest.raises(RuntimeError):
        client_session.session_is_active(owner_id)
    with pytest.raises(RuntimeError):
        client_session.owner_id_from_request(Request({
            "type": "http",
            "http_version": "1.1",
            "method": "GET",
            "scheme": "http",
            "path": "/api/datasets",
            "raw_path": b"/api/datasets",
            "query_string": b"",
            "headers": [(b"cookie", f"{client_session.COOKIE_NAME}={token}".encode("latin-1"))],
            "server": ("testserver", 80),
            "client": ("127.0.0.1", 1234),
        }))

    failing = TestClient(app, raise_server_exceptions=False)
    failing.cookies.set(client_session.COOKIE_NAME, token)
    assert failing.get("/api/datasets").status_code == 500
    resp = _post(failing)
    assert resp.status_code == 500
    assert "set-cookie" not in resp.headers
    assert _anon_user_count() == 1


def test_ensure_owner_recovers_from_a_concurrent_insert(queued, monkeypatch):
    token = client_session.new_token()
    owner_id = client_session.owner_id_for_token(token)
    first = client_session.ensure_owner(owner_id)

    original_get = Session.get
    calls = {"count": 0}

    def stale_get(self, entity, ident, *args, **kwargs):
        # Simulate another request inserting the row between our lookup and our
        # insert: the first lookup misses, the IntegrityError recovery re-reads.
        if entity is User and calls["count"] == 0:
            calls["count"] += 1
            return None
        return original_get(self, entity, ident, *args, **kwargs)

    monkeypatch.setattr(Session, "get", stale_get)
    again = client_session.ensure_owner(owner_id)

    assert again == first
    assert calls["count"] == 1
    assert _anon_user_count() == 1


def test_concurrent_ensure_owner_creates_one_row(queued, monkeypatch):
    token = client_session.new_token()
    owner_id = client_session.owner_id_for_token(token)
    original_get = Session.get
    barrier = threading.Barrier(2)
    first_call = threading.local()

    def racing_get(self, entity, ident, *args, **kwargs):
        if entity is User and not getattr(first_call, "seen", False):
            first_call.seen = True
            barrier.wait(timeout=5)
            return None
        return original_get(self, entity, ident, *args, **kwargs)

    monkeypatch.setattr(Session, "get", racing_get)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: client_session.ensure_owner(owner_id), range(2)))

    assert results[0] == results[1]
    assert _anon_user_count() == 1
    with session_scope() as session:
        assert session.query(User).filter(User.id == owner_id).first() is not None


def test_repeated_forwarded_proto_headers_use_the_trusted_end(monkeypatch):
    monkeypatch.setattr(rate_limit, "TRUSTED_PROXIES", 1)

    def request_with(*values):
        raw = [(b"x-forwarded-proto", value.encode("latin-1")) for value in values]
        return Request({
            "type": "http",
            "http_version": "1.1",
            "method": "GET",
            "scheme": "http",
            "path": "/",
            "raw_path": b"/",
            "query_string": b"",
            "headers": raw,
            "server": ("testserver", 80),
            "client": ("127.0.0.1", 1234),
        })

    assert client_session._request_is_https(request_with("https"))
    assert client_session._request_is_https(request_with("http, https"))
    assert not client_session._request_is_https(request_with("http"))
    # The caller-supplied first header must not win when a proxy appends one.
    assert not client_session._request_is_https(request_with("https", "http"))
    assert client_session._request_is_https(request_with("http", "https"))


def test_untrusted_and_nonstandard_forwarding_headers_are_ignored(queued, monkeypatch):
    monkeypatch.setattr(rate_limit, "TRUSTED_PROXIES", 0)
    resp = _post(
        TestClient(app, base_url="http://testserver"),
        headers={
            "X-Forwarded-Proto": "https",
            "Forwarded": "proto=https",
            "X-Forwarded-Ssl": "on",
        },
    )
    assert "secure" not in resp.headers["set-cookie"].lower()


def test_direct_https_ignores_a_spoofed_http_forwarded_header(queued, monkeypatch):
    monkeypatch.setattr(rate_limit, "TRUSTED_PROXIES", 1)
    resp = _post(TestClient(app, base_url="https://testserver"), headers={"X-Forwarded-Proto": "http"})
    assert "secure" in resp.headers["set-cookie"].lower()


def test_invalid_cookie_secure_mode_falls_back_to_auto(queued, monkeypatch):
    monkeypatch.setattr(rate_limit, "TRUSTED_PROXIES", 0)
    monkeypatch.setenv("DATALENS_COOKIE_SECURE", "sometimes")
    http_resp = _post(TestClient(app, base_url="http://testserver"))
    assert "secure" not in http_resp.headers["set-cookie"].lower()
    https_resp = _post(TestClient(app, base_url="https://testserver"))
    assert "secure" in https_resp.headers["set-cookie"].lower()
