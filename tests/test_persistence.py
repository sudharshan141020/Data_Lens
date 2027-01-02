"""The Phase 3 persistence layer, exercised against a real (SQLite) database.

The production target is PostgreSQL, but the models and the share store only use
portable SQLAlchemy constructs, so the whole persistence path can be tested with
a throwaway SQLite file and a temporary data directory. That is what keeps these
tests runnable without a database server, docker, or network access.
"""
import time

import pytest
from sqlalchemy import inspect

from app import share_cache, share_store, storage
from app.database import create_all, get_engine, reset_engine, session_scope
from app.models import ShareLink

PAYLOAD = {"file_name": "d.csv", "kpis": {}, "v2": {"profile": {"columns": ["Region"]}}}


@pytest.fixture
def database(tmp_path, monkeypatch):
    monkeypatch.setenv("DATALENS_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("DATALENS_DB_URL", f"sqlite:///{tmp_path / 'test.db'}")
    monkeypatch.setenv(share_store.STORE_ENV, "database")
    reset_engine()
    create_all()
    yield tmp_path
    reset_engine()


@pytest.fixture
def memory(monkeypatch):
    monkeypatch.delenv(share_store.STORE_ENV, raising=False)
    monkeypatch.setattr(share_cache, "_store", {})
    monkeypatch.setattr(share_cache, "_total_bytes", 0)


def _rows():
    with session_scope() as session:
        return session.query(ShareLink).all()


# ---------------------------------------------------------------------------
# the default backend is the existing in-memory cache
# ---------------------------------------------------------------------------
def test_the_default_backend_is_the_unchanged_in_memory_cache(memory):
    assert share_store.backend() == share_store.MEMORY
    token, _expires, revoke = share_store.create_share({"v2": {"a": 1}})
    assert token in share_cache._store
    assert share_store.get_share(token) == {"v2": {"a": 1}}
    assert share_store.revoke_share(token, revoke) == "revoked"


# ---------------------------------------------------------------------------
# database backend
# ---------------------------------------------------------------------------
def test_a_link_survives_a_restart(database):
    """The point of the database backend: the cache is not the only copy."""
    token, expires_at, _revoke = share_store.create_share(PAYLOAD, quota_key="203.0.113.7")
    assert expires_at > time.time()

    reset_engine()                       # as a process restart would
    assert share_store.get_share(token) == PAYLOAD


def test_the_row_points_at_the_payload_instead_of_holding_it(database):
    token, _expires, _revoke = share_store.create_share(PAYLOAD)

    rows = _rows()
    assert len(rows) == 1
    row = rows[0]
    assert row.token == token
    reference = row.result_reference
    assert reference["uri"].startswith("datalens://shares/")
    assert reference["size"] > 0 and len(reference["sha256"]) == 64
    assert "Region" not in str(reference)          # the payload is an object, not a column
    assert storage.read_object(reference["uri"], reference["sha256"])


def test_creating_returns_a_revoke_secret_that_is_only_stored_hashed(database):
    _token, _expires, revoke_token = share_store.create_share(PAYLOAD, quota_key="198.51.100.9")

    row = _rows()[0]
    assert revoke_token not in str(row.revoke_token_hash)
    assert len(row.revoke_token_hash) == 64
    # The caller key is hashed too: the quota only needs to tell callers apart.
    assert row.creator_key_hash != "198.51.100.9"
    assert len(row.creator_key_hash) == 64


def test_revoking_needs_the_matching_secret_and_removes_the_payload(database):
    token, _expires, revoke_token = share_store.create_share(PAYLOAD)
    uri = _rows()[0].result_reference["uri"]

    assert share_store.revoke_share(token, "guess") == "forbidden"
    assert share_store.get_share(token) == PAYLOAD        # a wrong guess destroys nothing
    assert storage.object_exists(uri)

    assert share_store.revoke_share(token, revoke_token) == "revoked"
    assert share_store.get_share(token) is None
    assert not storage.object_exists(uri)
    assert share_store.revoke_share(token, revoke_token) == "not_found"


def test_an_expired_link_is_pruned_instead_of_served(database, monkeypatch):
    monkeypatch.setattr(share_cache, "TTL_SECONDS", -1)
    token, _expires, _revoke = share_store.create_share(PAYLOAD)
    uri = _rows()[0].result_reference["uri"]

    assert share_store.get_share(token) is None
    assert _rows() == []
    assert not storage.object_exists(uri)


def test_one_caller_cannot_push_out_another_callers_links(database, monkeypatch):
    monkeypatch.setattr(share_cache, "MAX_ENTRY_BYTES", 10_000)
    monkeypatch.setattr(share_cache, "MAX_BYTES_PER_CLIENT", 3_000)
    monkeypatch.setattr(share_cache, "MAX_ENTRIES_PER_CLIENT", 100)
    monkeypatch.setattr(share_cache, "MAX_TOTAL_BYTES", 1_000_000)
    monkeypatch.setattr(share_cache, "MAX_ENTRIES", 500)

    host, _e, _r = share_store.create_share({"v2": {"data": "x" * 500}}, quota_key="host")
    flood = [share_store.create_share({"v2": {"data": "x" * 1_000}}, quota_key="flood")[0] for _ in range(10)]

    assert share_store.get_share(host) == {"v2": {"data": "x" * 500}}
    assert len([t for t in flood if share_store.get_share(t) is not None]) == 2


def test_a_payload_larger_than_the_budget_is_refused_before_it_is_stored(database, monkeypatch):
    monkeypatch.setattr(share_cache, "MAX_ENTRY_BYTES", 10_000)
    monkeypatch.setattr(share_cache, "MAX_TOTAL_BYTES", 500)

    with pytest.raises(ValueError):
        share_store.create_share({"v2": {"data": "x" * 1_000}})

    assert _rows() == []


def test_a_database_token_still_carries_its_expiry(database):
    token, expires_at, _revoke = share_store.create_share(PAYLOAD)
    assert share_cache.expiry_of(token) == pytest.approx(expires_at)


# ---------------------------------------------------------------------------
# migration runner and object storage
# ---------------------------------------------------------------------------
def test_the_migration_creates_every_model_table(database):
    tables = set(inspect(get_engine()).get_table_names())
    assert {"users", "datasets", "analysis_jobs", "share_links"} <= tables


def test_the_local_storage_backend_round_trips_an_object(database):
    uri = storage.store_object("exports", "report.json", b'{"ok": true}', "application/json")

    assert storage.object_exists(uri)
    assert storage.read_object(uri) == b'{"ok": true}'
    assert storage.storage_info(uri)["size"] == len(b'{"ok": true}')
    assert storage.delete_object(uri)
    assert not storage.object_exists(uri)
