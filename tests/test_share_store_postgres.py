"""Live PostgreSQL 16 tests for transactional share creation and quota locking.

These tests require ``DATALENS_TEST_POSTGRES_URL`` to point at a PostgreSQL
server with a role that can create and drop databases. Missing configuration
fails the tests; it never silently skips them. Each test gets its own disposable
database named ``datalens_test_shares_<uuid>``.

The quota tests spawn separate Python processes, each with its own database
engine, to prove the advisory lock works across API processes and not only
across threads in one process.
"""

from __future__ import annotations

import hashlib
import multiprocessing
import os
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import psycopg2
import pytest
from psycopg2 import sql
from sqlalchemy.engine import make_url

from app import share_cache, share_store, storage
from app.database import create_all, reset_engine, session_scope
from app.models import ShareLink

PAYLOAD = {"file_name": "d.csv", "kpis": {}, "v2": {"profile": {"columns": ["Region"]}}}


def _connect(parsed_url):
    return psycopg2.connect(
        host=parsed_url.host or "localhost",
        port=parsed_url.port or 5432,
        user=parsed_url.username,
        password=parsed_url.password,
        dbname=parsed_url.database,
        connect_timeout=5,
    )


@pytest.fixture(scope="session")
def pg_admin_url():
    url = os.environ.get("DATALENS_TEST_POSTGRES_URL")
    if not url:
        pytest.fail(
            "DATALENS_TEST_POSTGRES_URL is required for PostgreSQL share-store "
            "tests; missing configuration must fail, not skip."
        )
    parsed = make_url(url)
    if parsed.get_backend_name() != "postgresql":
        pytest.fail(
            "DATALENS_TEST_POSTGRES_URL must use PostgreSQL, got "
            f"{parsed.get_backend_name()!r}."
        )
    try:
        connection = _connect(parsed)
    except Exception as exc:  # noqa: BLE001 - fail closed with a clear message
        pytest.fail(f"Cannot connect to PostgreSQL for share-store tests: {exc}")
    else:
        connection.close()
    return url


@pytest.fixture
def postgres_url(pg_admin_url, tmp_path, monkeypatch):
    admin_url = make_url(pg_admin_url)
    database_name = f"datalens_test_shares_{uuid.uuid4().hex}"
    assert database_name.startswith("datalens_test_shares_")
    assert database_name != (admin_url.database or "")
    admin_connection = _connect(admin_url)
    admin_connection.autocommit = True
    try:
        with admin_connection.cursor() as cursor:
            cursor.execute(
                sql.SQL("CREATE DATABASE {}").format(sql.Identifier(database_name))
            )
        url = admin_url.set(database=database_name).render_as_string(
            hide_password=False
        )
        monkeypatch.setenv("DATALENS_DB_URL", url)
        monkeypatch.setenv("DATALENS_DATA_DIR", str(tmp_path / "data"))
        monkeypatch.setenv(share_store.STORE_ENV, share_store.DATABASE)
        monkeypatch.setattr(share_cache, "MAX_ENTRY_BYTES", 15 * 1024 * 1024)
        monkeypatch.setattr(share_cache, "MAX_ENTRIES", 500)
        monkeypatch.setattr(share_cache, "MAX_TOTAL_BYTES", 64 * 1024 * 1024)
        monkeypatch.setattr(share_cache, "MAX_ENTRIES_PER_CLIENT", 20)
        monkeypatch.setattr(share_cache, "MAX_BYTES_PER_CLIENT", 15 * 1024 * 1024)
        reset_engine()
        create_all()
        yield url
    finally:
        reset_engine()
        try:
            with admin_connection.cursor() as cursor:
                cursor.execute(
                    sql.SQL(
                        "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                        "WHERE datname = %s AND pid <> pg_backend_pid()"
                    ),
                    (database_name,),
                )
                cursor.execute(
                    sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(
                        sql.Identifier(database_name)
                    )
                )
        finally:
            admin_connection.close()


def _rows() -> list[ShareLink]:
    with session_scope() as session:
        return list(session.query(ShareLink).all())


def _uri_of(token: str) -> str:
    with session_scope() as session:
        row = session.query(ShareLink).filter_by(token=token).one()
        return row.result_reference["uri"]


def _object_files(data_dir: str) -> list:
    path = Path(data_dir)
    if not path.exists():
        return []
    return sorted(item for item in path.rglob("*") if item.is_file())


def _collect_processes(processes, results) -> list[tuple]:
    try:
        outcomes = [results.get(timeout=60) for _ in processes]
    finally:
        for process in processes:
            process.join(timeout=30)
            if process.is_alive():
                process.terminate()
                process.join(timeout=10)
    assert [process.exitcode for process in processes] == [0] * len(processes)
    return outcomes


def _pg_worker(
    url: str,
    data_dir: str,
    quota_key: str,
    max_entries: int,
    max_entries_per_client: int,
    index: int,
    barrier,
    results,
) -> None:
    """Separate process: configure its own engine and create one share."""
    os.environ["DATALENS_DB_URL"] = url
    os.environ["DATALENS_DATA_DIR"] = data_dir
    os.environ["DATALENS_SHARE_STORE"] = "database"
    from app import database

    share_cache.MAX_ENTRY_BYTES = 15 * 1024 * 1024
    share_cache.MAX_ENTRIES = max_entries
    share_cache.MAX_TOTAL_BYTES = 64 * 1024 * 1024
    share_cache.MAX_ENTRIES_PER_CLIENT = max_entries_per_client
    share_cache.MAX_BYTES_PER_CLIENT = 15 * 1024 * 1024
    database.get_engine()  # open the engine before the simultaneous start
    try:
        barrier.wait(timeout=30)
        token, _expires, _revoke = share_store.create_share(
            {"v2": {"i": index, "data": "x" * 64}}, quota_key=quota_key
        )
        results.put(("ok", token))
    except BaseException as exc:  # noqa: BLE001 - report to the parent process
        results.put(("error", type(exc).__name__, str(exc)))


def _run_processes(
    url: str,
    data_dir: str,
    quota_keys: list[str],
    max_entries: int,
    max_entries_per_client: int,
) -> list[tuple]:
    context = multiprocessing.get_context("spawn")
    barrier = context.Barrier(len(quota_keys))
    results = context.Queue()
    processes = [
        context.Process(
            target=_pg_worker,
            args=(
                url,
                data_dir,
                quota_key,
                max_entries,
                max_entries_per_client,
                index,
                barrier,
                results,
            ),
        )
        for index, quota_key in enumerate(quota_keys)
    ]
    for process in processes:
        process.start()
    return _collect_processes(processes, results)


def _pg_revoke_worker(
    url: str,
    data_dir: str,
    token: str,
    revoke_token: str,
    barrier,
    results,
) -> None:
    """Separate process: configure its own engine and revoke one share."""
    os.environ["DATALENS_DB_URL"] = url
    os.environ["DATALENS_DATA_DIR"] = data_dir
    os.environ["DATALENS_SHARE_STORE"] = "database"
    from app import database

    database.get_engine()
    try:
        barrier.wait(timeout=30)
        outcome = share_store.revoke_share(token, revoke_token)
        results.put(("ok", "revoke", outcome))
    except BaseException as exc:  # noqa: BLE001 - report to the parent process
        results.put(("error", type(exc).__name__, str(exc)))


# ---------------------------------------------------------------------------
# Rollback and post-commit deletion on PostgreSQL
# ---------------------------------------------------------------------------
def test_postgresql_commit_failure_keeps_committed_row_and_object(postgres_url, tmp_path, monkeypatch):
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
    # The new object is left in place because the commit outcome is uncertain.
    assert len(_object_files(str(tmp_path / "data"))) == 2

    new, _expires, _revoke = share_store.create_share({"v2": {"new": True}}, quota_key="b")
    assert [row.token for row in _rows()] == [new]
    assert not storage.object_exists(old_uri)
    assert storage.object_exists(_uri_of(new))


def test_postgresql_rollback_preserves_committed_objects(postgres_url, tmp_path, monkeypatch):
    monkeypatch.setattr(share_cache, "MAX_ENTRIES", 1)
    old, _expires, _revoke = share_store.create_share({"v2": {"old": True}}, quota_key="a")
    old_uri = _uri_of(old)
    data_dir = str(tmp_path / "data")

    def fail_room(*args, **kwargs):
        raise RuntimeError("simulated quota failure")

    monkeypatch.setattr(share_store, "_make_room", fail_room)
    with pytest.raises(RuntimeError, match="simulated quota failure"):
        share_store.create_share({"v2": {"new": True}}, quota_key="b")

    assert [row.token for row in _rows()] == [old]
    assert storage.object_exists(old_uri)
    assert len(_object_files(data_dir)) == 1
    assert share_store.get_share(old) == {"v2": {"old": True}}


def test_postgresql_deletion_failure_keeps_committed_state(postgres_url, tmp_path, monkeypatch):
    monkeypatch.setattr(share_cache, "MAX_ENTRIES", 1)
    old, _expires, _revoke = share_store.create_share({"v2": {"old": True}}, quota_key="a")
    old_uri = _uri_of(old)

    real_delete = storage.delete_object

    def fail_delete(uri):
        if uri == old_uri:
            raise RuntimeError("simulated storage failure")
        return real_delete(uri)

    monkeypatch.setattr(storage, "delete_object", fail_delete)
    new, _expires, _revoke = share_store.create_share({"v2": {"new": True}}, quota_key="b")

    assert [row.token for row in _rows()] == [new]
    assert storage.object_exists(_uri_of(new))
    assert storage.object_exists(old_uri)


def test_postgresql_multi_process_revocation_and_creation(postgres_url, tmp_path, monkeypatch):
    monkeypatch.setattr(share_cache, "MAX_ENTRIES", 1)
    data_dir = str(tmp_path / "data")
    old, _expires, revoke = share_store.create_share({"v2": {"old": True}}, quota_key="a")
    old_uri = _uri_of(old)

    context = multiprocessing.get_context("spawn")
    barrier = context.Barrier(2)
    results = context.Queue()
    processes = [
        context.Process(
            target=_pg_revoke_worker,
            args=(postgres_url, data_dir, old, revoke, barrier, results),
        ),
        context.Process(
            target=_pg_worker,
            args=(postgres_url, data_dir, "b", 1, 100, 0, barrier, results),
        ),
    ]
    for process in processes:
        process.start()
    outcomes = _collect_processes(processes, results)

    assert all(outcome[0] == "ok" for outcome in outcomes), outcomes
    outcome = next(item[2] for item in outcomes if len(item) == 3)
    new = next(item[1] for item in outcomes if len(item) == 2)
    assert outcome in {"revoked", "not_found"}
    assert [row.token for row in _rows()] == [new]
    assert storage.object_exists(_uri_of(new))
    assert not storage.object_exists(old_uri)
    assert len(_object_files(data_dir)) == 1


def test_postgresql_existing_object_is_deleted_only_after_commit(
    postgres_url, tmp_path, monkeypatch
):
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

    assert old_uri in deletions
    assert [row.token for row in _rows()] == [new]
    assert not storage.object_exists(old_uri)
    assert storage.object_exists(_uri_of(new))


# ---------------------------------------------------------------------------
# Separate PostgreSQL processes
# ---------------------------------------------------------------------------
def test_postgresql_multi_process_creates_respect_global_quota(
    postgres_url, tmp_path, monkeypatch
):
    monkeypatch.setattr(share_cache, "MAX_ENTRIES", 2)
    monkeypatch.setattr(share_cache, "MAX_ENTRIES_PER_CLIENT", 100)
    data_dir = str(tmp_path / "data")
    keys = [f"client-{index}" for index in range(6)]

    outcomes = _run_processes(
        postgres_url, data_dir, keys, max_entries=2, max_entries_per_client=100
    )

    assert all(outcome[0] == "ok" for outcome in outcomes), outcomes
    rows = _rows()
    assert len(rows) == 2
    assert {row.token for row in rows} <= {outcome[1] for outcome in outcomes}
    assert len(_object_files(data_dir)) == 2
    for row in rows:
        assert storage.object_exists(row.result_reference["uri"])


def test_postgresql_multi_process_creates_respect_per_client_quota(
    postgres_url, tmp_path, monkeypatch
):
    monkeypatch.setattr(share_cache, "MAX_ENTRIES", 100)
    monkeypatch.setattr(share_cache, "MAX_ENTRIES_PER_CLIENT", 1)
    data_dir = str(tmp_path / "data")
    keys = ["same-client"] * 6

    outcomes = _run_processes(
        postgres_url, data_dir, keys, max_entries=100, max_entries_per_client=1
    )

    assert all(outcome[0] == "ok" for outcome in outcomes), outcomes
    rows = _rows()
    assert len(rows) == 1
    assert rows[0].token in {outcome[1] for outcome in outcomes}
    assert len(_object_files(data_dir)) == 1
    assert storage.object_exists(rows[0].result_reference["uri"])


def test_postgresql_revoked_share_object_survives_when_another_share_references_it(
    postgres_url, tmp_path, monkeypatch
):
    token, _expires, revoke = share_store.create_share(PAYLOAD, quota_key="a")
    with session_scope() as session:
        reference = session.query(ShareLink).filter_by(token=token).one().result_reference
    uri = reference["uri"]
    other = "committed-reference-token"
    with session_scope() as session:
        session.add(
            ShareLink(
                token=other,
                dataset_id=None,
                result_reference=dict(reference),
                revoke_token_hash=hashlib.sha256(b"other").hexdigest(),
                expires_at=datetime.now(tz=UTC) + timedelta(hours=1),
                access="public",
                creator_key_hash=None,
                size_bytes=reference.get("size", 0),
            )
        )

    assert share_store.revoke_share(token, revoke) == "revoked"
    assert storage.object_exists(uri)
    assert share_store.get_share(other) == PAYLOAD
