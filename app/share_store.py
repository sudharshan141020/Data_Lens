"""
Share-link storage for the share endpoints.

The endpoints keep the same contract they had with ``app.share_cache``: tokens
carry their own expiry, creation returns a separate revoke secret, payloads are
capped per entry and per caller, and a link can be revoked before it expires.

What changed is where the link lives. ``DATALENS_SHARE_STORE`` picks the
backend on every call:

- ``memory`` (the default): ``app.share_cache``, exactly as before. A single
  process, no database, nothing outlives a restart -- which is what the tests,
  ``uvicorn app.main:app`` on a laptop, and the Render deployment have.
- ``database``: a ``share_links`` row plus the payload in object storage
  (``app.storage``). This is what docker compose and the container deployment
  use, so a link survives an API restart and any API instance can serve it.

The switch is opt-in rather than "a database URL is configured": ``app.database``
always has a default PostgreSQL URL, and falling through to a database that is
not running would turn every share into a 500 on a laptop. Both backends are
therefore explicit, and the default path is unchanged.

In the database backend the payload is an object, not a JSONB column: a share
can be up to 15MB, and PostgreSQL is the wrong place for that. The row keeps a
reference (URI, size, SHA-256) so the object can be verified when read and
deleted when the link is revoked or expires.

The per-caller budget is stored as a hash of the caller key. The quota only
needs to tell callers apart, so there is no reason to persist the address
itself.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import threading
import time
from contextlib import contextmanager
from datetime import UTC, datetime

from sqlalchemy import func, select, text

from app import share_cache, storage
from app.database import SessionLocal, session_scope
from app.models import ShareLink

STORE_ENV = "DATALENS_SHARE_STORE"
MEMORY = "memory"
DATABASE = "database"

# One transaction-scoped PostgreSQL advisory lock serializes share creation,
# eviction, revocation and dead-row cleanup. The lock is released on commit or
# rollback, so separate API processes cannot both use the same quota slot.
# SQLite uses a process lock plus BEGIN IMMEDIATE (single-process development
# and tests only).
SHARE_LOCK_KEY = 0x446174614C656E74
_SQLITE_SHARE_LOCK = threading.Lock()


def backend() -> str:
    """Which backend this process should use. Read on every call so a test (or
    a worker started with a different environment) does not need a new import."""
    value = os.environ.get(STORE_ENV, MEMORY).strip().lower()
    return DATABASE if value in {"database", "db", "postgres", "postgresql"} else MEMORY


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _now() -> datetime:
    return datetime.now(tz=UTC)


def _as_utc(value: datetime) -> datetime:
    """SQLite hands timestamps back naive; PostgreSQL keeps the offset."""
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _uri_from_reference(reference) -> str | None:
    if not isinstance(reference, dict):
        return None
    uri = reference.get("uri")
    return uri if isinstance(uri, str) and uri else None


def _payload_uri(row: ShareLink) -> str | None:
    return _uri_from_reference(row.result_reference)


def _commit_session(session) -> None:
    """Single commit hook so transaction tests can fail only the commit."""
    session.commit()


def _rollback_session(session) -> None:
    session.rollback()


class _CommitState:
    """Whether a share transaction reached COMMIT, for post-error cleanup."""

    __slots__ = ("attempted",)

    def __init__(self) -> None:
        self.attempted = False


@contextmanager
def _locked_share_session(state: _CommitState | None = None):
    """A share mutation transaction that holds the quota lock until commit.

    PostgreSQL uses one transaction-scoped advisory lock shared by all API
    processes. SQLite holds a process lock and reserves the write transaction
    with BEGIN IMMEDIATE (single-process development and tests only). There is
    no nested lock and no other lock order: cleanup and object-storage work run
    only after the lock is released. The optional state records whether commit
    was attempted, so a pre-commit failure can remove a new unreferenced
    object while an ambiguous commit failure leaves it in place.
    """
    session = SessionLocal()
    sqlite_lock_held = False
    try:
        dialect = session.get_bind().dialect.name
        if dialect == "postgresql":
            session.execute(
                text("SELECT pg_advisory_xact_lock(:key)"), {"key": SHARE_LOCK_KEY}
            )
        elif dialect == "sqlite":
            _SQLITE_SHARE_LOCK.acquire()
            sqlite_lock_held = True
            session.execute(text("BEGIN IMMEDIATE"))
        else:
            raise RuntimeError(f"share store locking is not implemented for {dialect!r}")
        yield session
        if state is not None:
            state.attempted = True
        _commit_session(session)
    except BaseException:
        _rollback_session(session)
        raise
    finally:
        try:
            session.close()
        finally:
            if sqlite_lock_held:
                _SQLITE_SHARE_LOCK.release()


def _uri_is_referenced(uri: str) -> bool:
    """True when a committed, non-revoked share still uses this object."""
    with session_scope() as session:
        found = session.scalar(
            select(ShareLink.id)
            .where(
                ShareLink.revoked_at.is_(None),
                ShareLink.result_reference["uri"].as_string() == uri,
            )
            .limit(1)
        )
        return found is not None


def _delete_objects_after_commit(uris: list[str]) -> None:
    """Best-effort physical deletion of objects whose rows are already gone.

    Runs only after the authoritative transaction committed. If the reference
    check or storage fails, the committed database state stays intact. There is
    no durable cleanup record, so a failed delete is not retried automatically;
    calling this helper again for the same URI is safe and idempotent.
    """
    for uri in dict.fromkeys(uri for uri in uris if uri):
        try:
            if _uri_is_referenced(uri):
                continue
        except Exception:  # noqa: BLE001 - do not delete when the check fails
            continue
        try:
            storage.delete_object(uri)
        except Exception:  # noqa: BLE001 - cleanup of an already-dead object
            continue


def _drop(session, row: ShareLink, doomed: list[str]) -> None:
    """Remove a row now and record its object for post-commit deletion."""
    uri = _payload_uri(row)
    if uri:
        doomed.append(uri)
    session.delete(row)


def _prune_expired(session, doomed: list[str]) -> None:
    """Delete links that have aged out, the same lazy cleanup the in-memory
    cache does on write and on read."""
    now = _now()
    for row in session.scalars(select(ShareLink).where(ShareLink.expires_at < now)).all():
        _drop(session, row, doomed)


def _client_rows(session, key_hash: str | None) -> list[ShareLink]:
    if key_hash is None:
        return []
    return list(
        session.scalars(
            select(ShareLink)
            .where(ShareLink.creator_key_hash == key_hash)
            .order_by(ShareLink.expires_at.asc(), ShareLink.created_at.asc())
        ).all()
    )


def _global_usage(session) -> tuple[int, int]:
    count, held = session.execute(
        select(func.count(ShareLink.id), func.coalesce(func.sum(ShareLink.size_bytes), 0))
    ).one()
    return int(count), int(held or 0)


def _make_room(session, size: int, key_hash: str | None, doomed: list[str]) -> None:
    """Apply the cache's policy to the rows: this caller's budget first, then
    the global one, evicting whichever links are closest to expiring."""
    rows = _client_rows(session, key_hash)
    held = sum(row.size_bytes or 0 for row in rows)
    while rows and (len(rows) >= share_cache.MAX_ENTRIES_PER_CLIENT or held + size > share_cache.MAX_BYTES_PER_CLIENT):
        row = rows.pop(0)
        held -= row.size_bytes or 0
        _drop(session, row, doomed)
    session.flush()

    for row in session.scalars(
        select(ShareLink).order_by(ShareLink.expires_at.asc(), ShareLink.created_at.asc())
    ).all():
        count, held = _global_usage(session)
        if count < share_cache.MAX_ENTRIES and held + size <= share_cache.MAX_TOTAL_BYTES:
            break
        _drop(session, row, doomed)
        session.flush()


def create_share(payload: dict, size: int | None = None, quota_key: str | None = None) -> tuple:
    """Returns ``(token, expires_at_unix_ts, revoke_token)``.

    Signature-compatible with ``share_cache.create_share`` so the endpoints do
    not care which backend is active.
    """
    if backend() != DATABASE:
        return share_cache.create_share(payload, size=size, quota_key=quota_key)

    size = share_cache.check_size(payload) if size is None else size
    if size > share_cache.MAX_TOTAL_BYTES:
        raise ValueError(
            f"This analysis is too large to keep a share link for "
            f"({size / 1024 / 1024:.1f}MB, cache budget {share_cache.MAX_TOTAL_BYTES / 1024 / 1024:.0f}MB)."
        )

    key_hash = _hash(quota_key) if quota_key else None
    revoke_token = secrets.token_urlsafe(24)
    expires_at = time.time() + share_cache.TTL_SECONDS
    token = share_cache._new_token(expires_at)
    data = json.dumps(payload).encode("utf-8")
    uri = storage.store_object("shares", f"{token}.json", data, "application/json")
    reference = {
        "uri": uri,
        "size": size,
        "sha256": hashlib.sha256(data).hexdigest(),
        "content_type": "application/json",
    }

    doomed: list[str] = []
    state = _CommitState()
    try:
        with _locked_share_session(state) as session:
            _prune_expired(session, doomed)
            _make_room(session, size, key_hash, doomed)
            session.add(
                ShareLink(
                    token=token,
                    dataset_id=None,
                    result_reference=reference,
                    revoke_token_hash=_hash(revoke_token),
                    expires_at=datetime.fromtimestamp(expires_at, tz=UTC),
                    access="public",
                    creator_key_hash=key_hash,
                    size_bytes=size,
                )
            )
            session.flush()
    except BaseException:
        if not state.attempted:
            # Rollback completed before commit was attempted, so this object is
            # not referenced by any committed row and can be removed safely.
            _delete_objects_after_commit([uri])
        # If commit was attempted and failed, its outcome is uncertain; leave
        # the new object in place rather than risk deleting a committed payload.
        raise

    # Evicted and expired rows are authoritative only after the commit above.
    _delete_objects_after_commit(doomed)
    return token, expires_at, revoke_token


def _remove_dead_link(token: str) -> list[str]:
    """Delete a row whose link is no longer usable under the share lock."""
    doomed: list[str] = []
    with _locked_share_session() as session:
        row = session.scalar(select(ShareLink).where(ShareLink.token == token))
        if row is not None:
            _drop(session, row, doomed)
    return doomed


def get_share(token: str):
    """The stored payload, or None when the link is unknown, expired or revoked
    (dead rows are removed on the read that finds them)."""
    if backend() != DATABASE:
        return share_cache.get_share(token)

    with session_scope() as session:
        row = session.scalar(select(ShareLink).where(ShareLink.token == token))
        if row is None:
            return None
        revoked = row.revoked_at is not None
        expired = _as_utc(row.expires_at) < _now()
        reference = row.result_reference if isinstance(row.result_reference, dict) else {}
        uri = _uri_from_reference(reference)
        sha256 = reference.get("sha256")

    if revoked or expired or not uri:
        _delete_objects_after_commit(_remove_dead_link(token))
        return None

    try:
        data = storage.read_object(uri, sha256)
        payload = json.loads(data)
    except (FileNotFoundError, ValueError):
        # The reference is unusable or its payload is corrupt: the link is lost,
        # not broken. Remove the dead row and run best-effort object cleanup.
        _delete_objects_after_commit(_remove_dead_link(token))
        return None
    return payload


def revoke_share(token: str, revoke_token: str) -> str:
    """``revoked``, ``not_found`` (unknown or already expired) or ``forbidden``.

    The secret is compared as a hash with ``hmac.compare_digest``; a wrong guess
    changes nothing.
    """
    if backend() != DATABASE:
        return share_cache.revoke_share(token, revoke_token)

    doomed: list[str] = []
    with _locked_share_session() as session:
        row = session.scalar(select(ShareLink).where(ShareLink.token == token))
        if row is None:
            outcome = "not_found"
        elif row.revoked_at is not None or _as_utc(row.expires_at) < _now():
            _drop(session, row, doomed)
            outcome = "not_found"
        elif not isinstance(revoke_token, str) or not hmac.compare_digest(
            row.revoke_token_hash, _hash(revoke_token)
        ):
            outcome = "forbidden"
        else:
            uri = _payload_uri(row)
            if uri:
                doomed.append(uri)
            row.revoked_at = _now()
            outcome = "revoked"
    _delete_objects_after_commit(doomed)
    return outcome
