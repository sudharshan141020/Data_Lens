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
import time
from datetime import UTC, datetime

from sqlalchemy import func, select

from app import share_cache, storage
from app.database import session_scope
from app.models import ShareLink

STORE_ENV = "DATALENS_SHARE_STORE"
MEMORY = "memory"
DATABASE = "database"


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


def _payload_uri(row: ShareLink) -> str | None:
    uri = (row.result_reference or {}).get("uri")
    return uri if isinstance(uri, str) and uri else None


def _delete_payload(row: ShareLink) -> None:
    """Best effort: storage being unavailable must not keep a dead row, and it
    must not turn a revoke into a 500 after the row was already changed."""
    uri = _payload_uri(row)
    if not uri:
        return
    try:
        storage.delete_object(uri)
    except Exception:  # noqa: BLE001 - cleanup of an already-dead object
        pass


def _drop(session, row: ShareLink) -> None:
    _delete_payload(row)
    session.delete(row)


def _prune_expired(session) -> None:
    """Delete links that have aged out, the same lazy cleanup the in-memory
    cache does on write and on read."""
    now = _now()
    for row in session.scalars(select(ShareLink).where(ShareLink.expires_at < now)).all():
        _drop(session, row)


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


def _make_room(session, size: int, key_hash: str | None) -> None:
    """Apply the cache's policy to the rows: this caller's budget first, then
    the global one, evicting whichever links are closest to expiring."""
    rows = _client_rows(session, key_hash)
    held = sum(row.size_bytes or 0 for row in rows)
    while rows and (len(rows) >= share_cache.MAX_ENTRIES_PER_CLIENT or held + size > share_cache.MAX_BYTES_PER_CLIENT):
        row = rows.pop(0)
        held -= row.size_bytes or 0
        _drop(session, row)
    session.flush()

    for row in session.scalars(
        select(ShareLink).order_by(ShareLink.expires_at.asc(), ShareLink.created_at.asc())
    ).all():
        count, held = _global_usage(session)
        if count < share_cache.MAX_ENTRIES and held + size <= share_cache.MAX_TOTAL_BYTES:
            break
        _drop(session, row)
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
    key_hash = _hash(quota_key) if quota_key else None

    try:
        with session_scope() as session:
            _prune_expired(session)
            _make_room(session, size, key_hash)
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
    except Exception:
        # The row never landed, so the payload it was for should not linger.
        try:
            storage.delete_object(uri)
        except Exception:  # noqa: BLE001
            pass
        raise

    return token, expires_at, revoke_token


def get_share(token: str):
    """The stored payload, or None when the link is unknown, expired or revoked
    (dead rows are removed on the read that finds them)."""
    if backend() != DATABASE:
        return share_cache.get_share(token)

    with session_scope() as session:
        row = session.scalar(select(ShareLink).where(ShareLink.token == token))
        if row is None:
            return None
        if row.revoked_at is not None or _as_utc(row.expires_at) < _now():
            _drop(session, row)
            return None

        uri = _payload_uri(row)
        if not uri:
            _drop(session, row)
            return None
        try:
            data = storage.read_object(uri, (row.result_reference or {}).get("sha256"))
        except (FileNotFoundError, ValueError):
            # The reference is unusable, so the link is lost, not broken.
            _drop(session, row)
            return None
        try:
            return json.loads(data)
        except json.JSONDecodeError:
            _drop(session, row)
            return None


def revoke_share(token: str, revoke_token: str) -> str:
    """``revoked``, ``not_found`` (unknown or already expired) or ``forbidden``.

    The secret is compared as a hash with ``hmac.compare_digest``; a wrong guess
    changes nothing.
    """
    if backend() != DATABASE:
        return share_cache.revoke_share(token, revoke_token)

    with session_scope() as session:
        row = session.scalar(select(ShareLink).where(ShareLink.token == token))
        if row is None:
            return "not_found"
        if row.revoked_at is not None or _as_utc(row.expires_at) < _now():
            _drop(session, row)
            return "not_found"
        if not isinstance(revoke_token, str) or not hmac.compare_digest(
            row.revoke_token_hash, _hash(revoke_token)
        ):
            return "forbidden"
        _delete_payload(row)
        row.revoked_at = _now()
        return "revoked"
