"""
Anonymous client sessions: the owner of data created without an account.

Queued analyses and exports store a ``Dataset`` and an ``AnalysisJob``, and
both rows require an owner. Before this module existed every one of those rows
belonged to a single well-known account, so one shared boundary covered every
visitor. This module gives each browser its own silent session instead, with
no registration and no personal data.

How it works
------------
The first queued write in a browser mints a 256-bit random token and returns it
as a cookie. The owner id is derived from that token with SHA-256, so the
database stores an opaque owner id and never the token itself. A later request
in the same browser sends the cookie, derives the same owner id, and can read
only the rows that owner wrote.

The owner is a ``User`` row because ``Dataset.owner_id`` and
``AnalysisJob.owner_id`` are NOT NULL foreign keys. That row has:

- an ``@anonymous.invalid`` address (reserved by RFC 2606, so it cannot receive
  mail), which only distinguishes rows from one another;
- a password hash that no password can ever match, so no login can authenticate
  as a session owner.

It is an internal owner key, not an account.

Privacy rules
-------------
- Nothing else is stored: no IP address, user agent, fingerprint, referrer or
  analytics identifier.
- The cookie is ``HttpOnly`` (page JavaScript cannot read it), ``SameSite=Lax``
  (a cross-site POST does not send it) and host-only (no ``Domain``).
- ``Secure`` is set on HTTPS. ``DATALENS_COOKIE_SECURE`` can force it on or off
  for a local HTTP deployment; the default is ``auto``. In ``auto`` mode,
  ``X-Forwarded-Proto`` is trusted only when ``DATALENS_TRUSTED_PROXIES`` names
  the reverse proxies that append to the forwarding headers (the same
  declaration ``app/rate_limit.py`` uses). At least that many values must be
  present, and the value appended by the outermost trusted proxy (``-N`` from
  the right, the same end ``rate_limit`` reads) is the one that counts.
- The lifetime follows ``DATALENS_CLIENT_SESSION_HOURS`` (default 24), which
  should not exceed the server's data-retention window. Unusable values (not a
  number, zero, negative, non-finite or above ``MAX_SESSION_HOURS``) fall back
  to the default. Expiry is enforced on the server from the owner row's
  ``User.created_at``; replaying an expired token does not restore access. A
  queued write with an expired token mints a new session and owner instead of
  reusing the old one.
- Inline-mode requests store nothing, so they never mint a cookie or create an
  owner row.

Fail closed
-----------
A missing, malformed or unknown cookie means "no session": reads return nothing
and can never reach another owner's rows. Reads never mint a session. The shared
``anonymous@datalens.local`` owner from before this module is not derivable from
any token, so those legacy rows stay inaccessible.
"""

from __future__ import annotations

import hashlib
import logging
import math
import os
import re
import secrets
import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy.exc import IntegrityError

from app import rate_limit
from app.database import session_scope
from app.models import User

logger = logging.getLogger(__name__)

COOKIE_NAME = "datalens_client"
SESSION_HOURS_ENV = "DATALENS_CLIENT_SESSION_HOURS"
SECURE_COOKIE_ENV = "DATALENS_COOKIE_SECURE"

DEFAULT_SESSION_HOURS = 24.0
# A sanity bound far below datetime's overflow point. A larger value is
# unusable configuration: it falls back to the default instead of crashing
# every request in ``timedelta(hours=...)``.
MAX_SESSION_HOURS = 24.0 * 365.0 * 100.0
PASSWORD_HASH = "!anonymous-session-no-login"
ANONYMOUS_EMAIL_DOMAIN = "anonymous.invalid"
# The same prefix the account email uses, kept in one place for readers.
EMAIL_PREFIX = "anon-"

# token_urlsafe(32) is 43 URL-safe characters. Anything else is not a token
# this server issued, so it is treated as "no session" rather than hashed.
# ``fullmatch`` anchors both ends.
_TOKEN_RE = re.compile(r"[A-Za-z0-9_-]{43}")


def new_token() -> str:
    """A fresh 256-bit session token, URL-safe and cookie-safe."""
    return secrets.token_urlsafe(32)


def owner_id_for_token(token: str) -> str:
    """The stable owner id for a token. Only the id is ever persisted.

    SHA-256 makes the derivation one-way: a database dump cannot be turned back
    into a token, and the token is never part of a row. The first 128 bits become
    a UUID so the id fits the existing ``String(36)`` owner columns.
    """
    digest = hashlib.sha256(f"datalens-anon:{token}".encode("utf-8")).hexdigest()
    return str(uuid.UUID(hex=digest[:32]))


def _session_hours() -> float:
    """The cookie lifetime in hours, falling back on an unusable value."""
    raw = os.environ.get(SESSION_HOURS_ENV, "").strip()
    if not raw:
        return DEFAULT_SESSION_HOURS
    try:
        value = float(raw)
    except ValueError:
        logger.warning("%s=%r is not a number; using %s", SESSION_HOURS_ENV, raw, DEFAULT_SESSION_HOURS)
        return DEFAULT_SESSION_HOURS
    if not math.isfinite(value) or value <= 0 or value > MAX_SESSION_HOURS:
        logger.warning("%s=%r is out of range; using %s", SESSION_HOURS_ENV, raw, DEFAULT_SESSION_HOURS)
        return DEFAULT_SESSION_HOURS
    return value


def _now() -> datetime:
    return datetime.now(tz=UTC)


def _as_utc(value: datetime) -> datetime:
    """Normalise a timestamp to aware UTC, including SQLite's naive values."""
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def session_expires_at(created_at: datetime) -> datetime:
    """UTC expiry for a session created at ``created_at``."""
    return _as_utc(created_at) + timedelta(hours=_session_hours())


def _anonymous_email(owner_id: str) -> str:
    return f"{EMAIL_PREFIX}{owner_id}@{ANONYMOUS_EMAIL_DOMAIN}"


def _is_anonymous_session_account(user: User, owner_id: str | None = None) -> bool:
    """Whether ``user`` is exactly the anonymous session owner for ``owner_id``.

    Both halves are required: the derived ``anon-<owner_id>@anonymous.invalid``
    address and the never-matching password hash. A row with an anonymous-looking
    address but a real password hash, or an address for another owner, is not a
    session account and must never be reused.
    """
    expected_id = owner_id if owner_id is not None else getattr(user, "id", "")
    email = getattr(user, "email", "") or ""
    password_hash = getattr(user, "password_hash", None)
    return email == _anonymous_email(expected_id) and password_hash == PASSWORD_HASH


def _session_expiry_for_owner(owner_id: str) -> datetime | None:
    """The UTC expiry for an existing anonymous owner, or None if ineligible."""
    with session_scope() as session:
        user = session.get(User, owner_id)
        if user is None or not _is_anonymous_session_account(user, owner_id):
            return None
        created_at = user.created_at
    if created_at is None:
        return None
    return session_expires_at(created_at)


def remaining_seconds_until(expires_at: datetime | None, now: datetime | None = None) -> int:
    """Whole seconds until a UTC expiry, rounded up and clamped at zero."""
    if expires_at is None:
        return 0
    current = _as_utc(now) if now is not None else _now()
    return max(0, math.ceil((expires_at - current).total_seconds()))


def remaining_session_seconds(owner_id: str, now: datetime | None = None) -> int:
    """Whole seconds left in this session, rounded up, clamped at zero."""
    return remaining_seconds_until(_session_expiry_for_owner(owner_id), now)


def session_is_active(owner_id: str, now: datetime | None = None) -> bool:
    """Whether ``owner_id`` is an anonymous session that has not expired."""
    return remaining_session_seconds(owner_id, now=now) > 0


def active_session(token: str | None, now: datetime | None = None) -> tuple[str, int] | None:
    """``(owner_id, remaining_seconds)`` for an active token, else None.

    One database lookup answers both "is it active" and "how long is left",
    so a queued write computes its cookie lifetime from the same deadline it
    checked.
    """
    if not token:
        return None
    owner_id = owner_id_for_token(token)
    remaining = remaining_session_seconds(owner_id, now)
    if remaining <= 0:
        return None
    return owner_id, remaining


def token_from_request(request) -> str | None:
    """The valid session token in this request, or None.

    A malformed cookie, a missing one, or a cookie parser error all mean "no
    session". This never raises, so a bad header cannot become a 500.
    """
    try:
        raw = request.cookies.get(COOKIE_NAME)
    except Exception:  # noqa: BLE001 - a broken Cookie header is not a session
        return None
    if not isinstance(raw, str) or not _TOKEN_RE.fullmatch(raw):
        return None
    return raw


def owner_id_from_request(request) -> str | None:
    """The active session owner for this request, or None.

    Reads never mint or refresh an identity: a missing, unknown, non-anonymous
    or expired token all mean "no session".
    """
    session = active_session(token_from_request(request))
    return session[0] if session is not None else None


def _validated_owner_expiry(user: User, owner_id: str) -> datetime:
    """The expiry of an existing owner row, or fail closed if it is not ours."""
    if not _is_anonymous_session_account(user, owner_id):
        raise RuntimeError(
            f"owner {owner_id!r} exists but is not an anonymous session account"
        )
    return session_expires_at(user.created_at)


def ensure_owner_in_session(session, owner_id: str) -> bool:
    """Create the session's owner row inside the caller's transaction.

    Returns True when this call inserted the row, False when it already existed.
    The admission cap and the owner row commit together, so a refused request
    leaves no owner behind. An existing row must still be this exact anonymous
    session account; anything else fails closed.
    """
    user = session.get(User, owner_id)
    if user is None:
        user = User(
            id=owner_id,
            email=_anonymous_email(owner_id),
            password_hash=PASSWORD_HASH,
        )
        session.add(user)
        session.flush()
        return True
    _validated_owner_expiry(user, owner_id)
    return False


def new_session_max_age_seconds() -> int:
    """The cookie lifetime for a session about to be created."""
    return max(1, math.ceil(_session_hours() * 3600))


def ensure_owner(owner_id: str) -> datetime:
    """Create the session's owner row once and return its UTC expiry.

    An existing row is reused only when it is an anonymous session account for
    this exact ``owner_id``. Any other row with that id fails closed instead of
    being reused. Two first requests for one session can race. Both may insert;
    the unique email lets one win, and the loser re-reads and re-validates the
    row that won.
    """
    try:
        with session_scope() as session:
            user = session.get(User, owner_id)
            if user is None:
                user = User(
                    id=owner_id,
                    email=_anonymous_email(owner_id),
                    password_hash=PASSWORD_HASH,
                )
                session.add(user)
                session.flush()
            return _validated_owner_expiry(user, owner_id)
    except IntegrityError:
        # A concurrent first request inserted the row. If it is there and is a
        # valid anonymous session owner, that is the expected outcome; if not,
        # this is a real error and must surface.
        with session_scope() as session:
            user = session.get(User, owner_id)
            if user is None:
                raise
            return _validated_owner_expiry(user, owner_id)


def _request_is_https(request) -> bool:
    """Whether the browser reached us over HTTPS.

    ``auto`` reads ``X-Forwarded-Proto`` only when ``DATALENS_TRUSTED_PROXIES``
    declares trusted reverse proxies (the same setting ``app/rate_limit.py``
    uses for X-Forwarded-For; ``render.yaml`` sets it to 1). Each trusted proxy
    appends one value, so the value written by the outermost trusted proxy is
    at ``-TRUSTED_PROXIES`` from the right, the same end ``rate_limit`` reads;
    anything further left may be caller-supplied. The header is ignored when
    there are fewer values than declared proxies: a lone value could be the
    caller's, not a proxy's. Repeated header lines are read in order and treated
    the same way. With no trusted proxy declared, or a malformed header, the
    header is ignored and only the request URL scheme counts, so a caller cannot
    spoof HTTPS with a forwarding header.
    """
    if request is None:
        return False
    try:
        if request.url.scheme == "https":
            return True
        trusted = rate_limit.TRUSTED_PROXIES
        if trusted <= 0:
            return False
        values = []
        for header in request.headers.getlist("x-forwarded-proto"):
            values.extend(part.strip().lower() for part in header.split(",") if part.strip())
    except Exception:  # noqa: BLE001 - a malformed header or minimal test request
        return False
    if len(values) < trusted:
        return False
    return values[-trusted] == "https"


def cookie_secure(request, mode: str | None = None) -> bool:
    """Whether this response's cookie should carry ``Secure``."""
    choice = (mode if mode is not None else os.environ.get(SECURE_COOKIE_ENV, "auto")).strip().lower()
    if choice == "always":
        return True
    if choice == "never":
        return False
    return _request_is_https(request)


def set_cookie(response, token: str, request, max_age: int | None = None) -> None:
    """Attach the session cookie. ``token`` must come from ``new_token`` or an
    existing valid cookie; the caller owns that decision.

    ``Max-Age`` is the time left in the session, not a fresh full lifetime, so a
    write near expiry cannot extend the server-side deadline. A caller that
    already resolved the session passes the same ``max_age`` to avoid a second
    database lookup.
    """
    if max_age is None:
        max_age = remaining_session_seconds(owner_id_for_token(token))
    response.set_cookie(
        key=COOKIE_NAME,
        value=token,
        max_age=max_age,
        path="/",
        httponly=True,
        samesite="lax",
        secure=cookie_secure(request),
    )
