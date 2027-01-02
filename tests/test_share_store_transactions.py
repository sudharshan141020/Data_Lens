"""Transactional share-store tests: rollback, post-commit deletion and quota races.

All tests here use a disposable SQLite file. PostgreSQL 16 locking and
multi-process behavior are covered in ``tests/test_share_store_postgres.py``.
"""

from __future__ import annotations

import hashlib
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import event

from app import share_cache, share_store, storage
from app.database import create_all, reset_engine, session_scope
from app.models import ShareLink

PAYLOAD = {"file_name": "d.csv", "kpis": {}, "v2": {"profile": {"columns": ["Region"]}}}


@pytest.fixture
def database(tmp_path, monkeypatch):
    monkeypatch.setenv("DATALENS_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("DATALENS_DB_URL", f"sqlite:///{tmp_path / 'shares.db'}")
    monkeypatch.setenv(share_store.STORE_ENV, share_store.DATABASE)
    monkeypatch.setattr(share_cache, "MAX_ENTRY_BYTES", 15 * 1024 * 1024)
    monkeypatch.setattr(share_cache, "MAX_ENTRIES", 500)
    monkeypatch.setattr(share_cache, "MAX_TOTAL_BYTES", 64 * 1024 * 1024)
    monkeypatch.setattr(share_cache, "MAX_ENTRIES_PER_CLIENT", 20)
    monkeypatch.setattr(share_cache, "MAX_BYTES_PER_CLIENT", 15 * 1024 * 1024)
    reset_engine()
    create_all()
    yield tmp_path
    reset_engine()


def _rows() -> list[ShareLink]:
    with session_scope() as session:
        return list(session.query(ShareLink).all())


def _uri_of(token: str) -> str:
    with session_scope() as session:
        row = session.query(ShareLink).filter_by(token=token).one()
        return row.result_reference["uri"]


def _object_files(tmp_path) -> list:
    data_dir = tmp_path / "data"
    if not data_dir.exists():
        return []
    return sorted(path for path in data_dir.rglob("*") if path.is_file())


def _add_share_referencing(token: str, reference: dict, expires_at: datetime) -> None:
    with session_scope() as session:
        session.add(
            ShareLink(
                token=token,
                dataset_id=None,
                result_reference=dict(reference),
                revoke_token_hash=hashlib.sha256(b"other").hexdigest(),
                expires_at=expires_at,
                access="public",
                creator_key_hash=None,
                size_bytes=reference.get("size", 0),
            )
        )


# ---------------------------------------------------------------------------
# Rollback and transaction boundaries
# ---------------------------------------------------------------------------
def test_create_share_commits_row_and_object(database):
    token, _expires, _revoke = share_store.create_share(PAYLOAD, quota_key="a")

    rows = _rows()
    assert [row.token for row in rows] == [token]
    assert storage.object_exists(rows[0].result_reference["uri"])
    assert share_store.get_share(token) == PAYLOAD


def test_insert_failure_rolls_back_without_deleting_existing_objects(database, monkeypatch):
    monkeypatch.setattr(share_cache, "MAX_ENTRIES", 1)
    old, _expires, _revoke = share_store.create_share({"v2": {"old": True}}, quota_key="a")
    old_uri = _uri_of(old)

    def fail_insert(mapper, connection, target):
        raise RuntimeError("simulated insert failure")

    event.listen(ShareLink, "before_insert", fail_insert)
    try:
        with pytest.raises(RuntimeError, match="simulated insert failure"):
            share_store.create_share({"v2": {"new": True}}, quota_key="b")
    finally:
        event.remove(ShareLink, "before_insert", fail_insert)

    rows = _rows()
    assert [row.token for row in rows] == [old]
    assert storage.object_exists(old_uri)
    assert len(_object_files(database)) == 1
    assert share_store.get_share(old) == {"v2": {"old": True}}


def test_quota_failure_rolls_back_without_deleting_existing_objects(database, monkeypatch):
    monkeypatch.setattr(share_cache, "MAX_ENTRIES", 1)
    old, _expires, _revoke = share_store.create_share({"v2": {"old": True}}, quota_key="a")
    old_uri = _uri_of(old)

    def fail_room(*args, **kwargs):
        raise RuntimeError("simulated quota failure")

    monkeypatch.setattr(share_store, "_make_room", fail_room)
    with pytest.raises(RuntimeError, match="simulated quota failure"):
        share_store.create_share({"v2": {"new": True}}, quota_key="b")

    rows = _rows()
    assert [row.token for row in rows] == [old]
    assert storage.object_exists(old_uri)
    assert len(_object_files(database)) == 1


def test_commit_failure_keeps_committed_row_and_existing_object(database, monkeypatch):
    monkeypatch.setattr(share_cache, "MAX_ENTRIES", 1)
    old, _expires, _revoke = share_store.create_share({"v2": {"old": True}}, quota_key="a")
    old_uri = _uri_of(old)

    real_commit = share_store._commit_session
    commits = 0

    def fail_commit(session):
        nonlocal commits
        commits += 1
        if commits == 1:
            raise RuntimeError("simulated commit failure")
        return real_commit(session)

    monkeypatch.setattr(share_store, "_commit_session", fail_commit)
    with pytest.raises(RuntimeError, match="simulated commit failure"):
        share_store.create_share({"v2": {"new": True}}, quota_key="b")

    rows = _rows()
    assert [row.token for row in rows] == [old]
    assert storage.object_exists(old_uri)
    # The new object is left in place because the commit outcome is uncertain.
    assert len(_object_files(database)) == 2
    assert share_store.get_share(old) == {"v2": {"old": True}}


def test_commit_success_then_error_keeps_committed_row_and_all_objects(database, monkeypatch):
    monkeypatch.setattr(share_cache, "MAX_ENTRIES", 1)
    old, _expires, _revoke = share_store.create_share({"v2": {"old": True}}, quota_key="a")
    old_uri = _uri_of(old)

    real_commit = share_store._commit_session

    def commit_then_raise(session):
        real_commit(session)
        raise RuntimeError("simulated lost commit acknowledgement")

    monkeypatch.setattr(share_store, "_commit_session", commit_then_raise)
    with pytest.raises(RuntimeError, match="lost commit acknowledgement"):
        share_store.create_share({"v2": {"new": True}}, quota_key="b")

    rows = _rows()
    assert len(rows) == 1
    new = rows[0].token
    assert new != old
    assert storage.object_exists(_uri_of(new))
    # The old evicted object is not deleted because the commit outcome is unknown.
    assert storage.object_exists(old_uri)
    assert len(_object_files(database)) == 2
    assert share_store.get_share(new) == {"v2": {"new": True}}
    assert share_store.get_share(old) is None


def test_existing_object_is_deleted_only_after_commit(database, monkeypatch):
    monkeypatch.setattr(share_cache, "MAX_ENTRIES", 1)
    old, _expires, _revoke = share_store.create_share({"v2": {"old": True}}, quota_key="a")
    old_uri = _uri_of(old)

    deletions = []
    real_delete = storage.delete_object
    real_commit = share_store._commit_session

    def spy_delete(uri):
        deletions.append(uri)
        return real_delete(uri)

    def check_commit(session):
        assert deletions == []
        return real_commit(session)

    monkeypatch.setattr(storage, "delete_object", spy_delete)
    monkeypatch.setattr(share_store, "_commit_session", check_commit)

    new, _expires, _revoke = share_store.create_share({"v2": {"new": True}}, quota_key="b")

    assert deletions and all(uri == old_uri for uri in deletions)
    assert [row.token for row in _rows()] == [new]
    assert not storage.object_exists(old_uri)
    assert storage.object_exists(_uri_of(new))


# ---------------------------------------------------------------------------
# Eviction, deletion failures and shared references
# ---------------------------------------------------------------------------
def test_eviction_deletes_the_correct_object_after_commit(database, monkeypatch):
    monkeypatch.setattr(share_cache, "MAX_ENTRIES", 2)
    first, _e1, _r1 = share_store.create_share({"v2": {"n": 1}}, quota_key="a")
    second, _e2, _r2 = share_store.create_share({"v2": {"n": 2}}, quota_key="b")
    first_uri = _uri_of(first)
    second_uri = _uri_of(second)

    third, _e3, _r3 = share_store.create_share({"v2": {"n": 3}}, quota_key="c")

    rows = _rows()
    assert {row.token for row in rows} == {second, third}
    assert not storage.object_exists(first_uri)
    assert storage.object_exists(second_uri)
    assert storage.object_exists(_uri_of(third))
    assert len(_object_files(database)) == 2


def test_deletion_failure_keeps_committed_state_and_cleanup_is_idempotent(database, monkeypatch):
    monkeypatch.setattr(share_cache, "MAX_ENTRIES", 1)
    old, _expires, _revoke = share_store.create_share({"v2": {"old": True}}, quota_key="a")
    old_uri = _uri_of(old)

    real_delete = storage.delete_object
    attempts = []

    def fail_once(uri):
        attempts.append(uri)
        if uri == old_uri and attempts.count(uri) == 1:
            raise RuntimeError("simulated storage failure")
        return real_delete(uri)

    monkeypatch.setattr(storage, "delete_object", fail_once)
    new, _expires, _revoke = share_store.create_share({"v2": {"new": True}}, quota_key="b")

    # The database commit stands even though the old object could not be deleted.
    assert [row.token for row in _rows()] == [new]
    assert storage.object_exists(_uri_of(new))
    assert storage.object_exists(old_uri)

    # A repeated cleanup attempt is safe and removes the orphan once storage works.
    share_store._delete_objects_after_commit([old_uri])
    assert not storage.object_exists(old_uri)
    share_store._delete_objects_after_commit([old_uri])
    assert not storage.object_exists(old_uri)
    assert attempts.count(old_uri) == 3


def test_object_referenced_by_another_committed_share_is_not_deleted(database, monkeypatch):
    token, _expires, revoke = share_store.create_share(PAYLOAD, quota_key="a")
    with session_scope() as session:
        reference = session.query(ShareLink).filter_by(token=token).one().result_reference
    uri = reference["uri"]
    other = "committed-reference-token"
    _add_share_referencing(other, reference, datetime.now(tz=UTC) + timedelta(hours=1))

    assert share_store.revoke_share(token, revoke) == "revoked"

    # The revoked row no longer protects itself, but the other committed share does.
    assert storage.object_exists(uri)
    assert share_store.get_share(other) == PAYLOAD

    # Removing the last committed reference allows a later cleanup to delete it.
    with session_scope() as session:
        session.query(ShareLink).filter_by(token=other).delete()
        session.query(ShareLink).filter_by(token=token).delete()
    share_store._delete_objects_after_commit([uri])
    assert not storage.object_exists(uri)


def test_object_referenced_by_another_share_survives_eviction(database, monkeypatch):
    monkeypatch.setattr(share_cache, "MAX_ENTRIES", 2)
    token, _expires, _revoke = share_store.create_share(PAYLOAD, quota_key="a")
    with session_scope() as session:
        reference = session.query(ShareLink).filter_by(token=token).one().result_reference
    uri = reference["uri"]
    other = "committed-eviction-reference-token"
    _add_share_referencing(other, reference, datetime.now(tz=UTC) + timedelta(hours=48))

    # The new share evicts the older share (earliest expiry), not the longer-lived reference.
    new, _expires, _revoke = share_store.create_share({"v2": {"new": True}}, quota_key="b")

    rows = _rows()
    assert {row.token for row in rows} == {other, new}
    assert storage.object_exists(uri)
    assert share_store.get_share(other) == PAYLOAD


def test_reference_check_failure_keeps_committed_state_and_object(database, monkeypatch):
    token, _expires, revoke = share_store.create_share(PAYLOAD, quota_key="a")
    uri = _uri_of(token)

    def fail_check(_uri):
        raise RuntimeError("simulated reference check failure")

    monkeypatch.setattr(share_store, "_uri_is_referenced", fail_check)
    assert share_store.revoke_share(token, revoke) == "revoked"

    rows = _rows()
    assert [row.token for row in rows] == [token]
    assert rows[0].revoked_at is not None
    assert storage.object_exists(uri)

    monkeypatch.setattr(share_store, "_uri_is_referenced", lambda _uri: False)
    share_store._delete_objects_after_commit([uri])
    assert not storage.object_exists(uri)


def test_expired_share_row_and_object_are_removed(database, monkeypatch):
    monkeypatch.setattr(share_cache, "TTL_SECONDS", -1)
    token, _expires, _revoke = share_store.create_share(PAYLOAD, quota_key="a")
    uri = _uri_of(token)

    assert share_store.get_share(token) is None
    assert _rows() == []
    assert not storage.object_exists(uri)


# ---------------------------------------------------------------------------
# SQLite concurrency
# ---------------------------------------------------------------------------
def test_sqlite_two_concurrent_requests_cannot_exceed_last_client_slot(database, monkeypatch):
    monkeypatch.setattr(share_cache, "MAX_ENTRIES", 100)
    monkeypatch.setattr(share_cache, "MAX_ENTRIES_PER_CLIENT", 1)
    barrier = threading.Barrier(2)

    def attempt(index):
        barrier.wait(timeout=10)
        return share_store.create_share({"v2": {"i": index}}, quota_key="same-client")[0]

    with ThreadPoolExecutor(max_workers=2) as pool:
        tokens = list(pool.map(attempt, range(2)))

    rows = _rows()
    assert len(rows) == 1
    assert rows[0].token in tokens
    assert len(_object_files(database)) == 1
    assert storage.object_exists(_uri_of(rows[0].token))


def test_sqlite_concurrent_creates_cannot_exceed_global_quota(database, monkeypatch):
    monkeypatch.setattr(share_cache, "MAX_ENTRIES", 3)
    limit = 8
    barrier = threading.Barrier(limit)

    def attempt(index):
        barrier.wait(timeout=10)
        return share_store.create_share(
            {"v2": {"i": index, "data": "x" * 64}}, quota_key=f"client-{index}"
        )[0]

    with ThreadPoolExecutor(max_workers=limit) as pool:
        tokens = list(pool.map(attempt, range(limit)))

    rows = _rows()
    assert len(rows) == 3
    assert {row.token for row in rows} <= set(tokens)
    assert len(_object_files(database)) == 3
    for row in rows:
        assert storage.object_exists(row.result_reference["uri"])


def test_sqlite_concurrent_expiration_cleanup_and_eviction_keep_objects_consistent(
    database, monkeypatch
):
    monkeypatch.setattr(share_cache, "MAX_ENTRIES", 1)
    expired, _expires, _revoke = share_store.create_share({"v2": {"old": True}}, quota_key="a")
    expired_uri = _uri_of(expired)
    with session_scope() as session:
        row = session.query(ShareLink).filter_by(token=expired).one()
        row.expires_at = datetime.now(tz=UTC) - timedelta(minutes=5)

    barrier = threading.Barrier(2)

    def read_expired():
        barrier.wait(timeout=10)
        return share_store.get_share(expired)

    def create_new():
        barrier.wait(timeout=10)
        return share_store.create_share({"v2": {"new": True}}, quota_key="b")

    with ThreadPoolExecutor(max_workers=2) as pool:
        read = pool.submit(read_expired)
        created = pool.submit(create_new)
        assert read.result() is None
        token, _expires, _revoke = created.result()

    rows = _rows()
    assert [row.token for row in rows] == [token]
    assert storage.object_exists(_uri_of(token))
    assert not storage.object_exists(expired_uri)
    assert len(_object_files(database)) == 1


def test_sqlite_concurrent_revocation_and_creation_keep_consistent_state(database, monkeypatch):
    monkeypatch.setattr(share_cache, "MAX_ENTRIES", 1)
    old, _expires, revoke = share_store.create_share({"v2": {"old": True}}, quota_key="a")
    old_uri = _uri_of(old)
    barrier = threading.Barrier(2)

    def revoke_old():
        barrier.wait(timeout=10)
        return share_store.revoke_share(old, revoke)

    def create_new():
        barrier.wait(timeout=10)
        return share_store.create_share({"v2": {"new": True}}, quota_key="b")[0]

    with ThreadPoolExecutor(max_workers=2) as pool:
        revoked = pool.submit(revoke_old)
        created = pool.submit(create_new)
        outcome = revoked.result()
        new = created.result()

    assert outcome in {"revoked", "not_found"}
    rows = _rows()
    assert [row.token for row in rows] == [new]
    assert storage.object_exists(_uri_of(new))
    assert not storage.object_exists(old_uri)
    assert len(_object_files(database)) == 1


def test_sqlite_rollback_restores_quota_and_objects(database, monkeypatch):
    monkeypatch.setattr(share_cache, "MAX_ENTRIES", 1)
    old, _expires, _revoke = share_store.create_share({"v2": {"old": True}}, quota_key="a")
    old_uri = _uri_of(old)

    real_commit = share_store._commit_session
    fail_next = True

    def fail_commit(session):
        nonlocal fail_next
        if fail_next:
            fail_next = False
            raise RuntimeError("simulated commit failure")
        return real_commit(session)

    monkeypatch.setattr(share_store, "_commit_session", fail_commit)
    with pytest.raises(RuntimeError, match="simulated commit failure"):
        share_store.create_share({"v2": {"new": True}}, quota_key="b")

    assert [row.token for row in _rows()] == [old]
    assert storage.object_exists(old_uri)

    # The failed attempt consumed no quota; the next create still makes room.
    new, _expires, _revoke = share_store.create_share({"v2": {"new": True}}, quota_key="b")
    assert [row.token for row in _rows()] == [new]
    assert not storage.object_exists(old_uri)
    assert storage.object_exists(_uri_of(new))
