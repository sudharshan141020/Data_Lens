"""
Encrypted secret store.

Operator-provided credentials (a provider API key, a token for an object store,
anything a deployment needs and a repository must not contain) are kept in the
database sealed, under one master key from the environment:

    DATALENS_SECRET_KEY

The master key is never stored with the ciphertext. It is accepted either as
base64 or hex that decodes to at least 32 bytes, or as a passphrase of at least
32 characters; HKDF-SHA256 turns either form into the 32-byte AES key. Values
are sealed with AES-256-GCM under a fresh 12-byte nonce, and the entry name is
authenticated as associated data, so a ciphertext copied onto another row does
not decrypt.

Fail closed: an unset, placeholder or too-short key raises ``SecretKeyError``
rather than writing something only weakly protected. This is deliberate -- a
"safe default" key committed to the repository would protect nothing, and a key
generated at import time would silently make every stored value unreadable on
the next restart.

``validate_configured`` is what API startup calls. It stays quiet when the key
is unset (a deployment that stores no secrets is fine) and refuses a key that
is set but unusable.

The envelope is ``v1.<base64url(nonce || ciphertext+tag)>``. The version prefix
lets a future scheme be introduced without guessing at the format of rows that
already exist. Changing the master key makes existing rows unreadable by design
(there is no rotation path yet): that is a loud decryption error, not a silent
empty secret.

Manage values with ``python -m app.secrets set NAME`` (the value is read from
stdin, never from argv, so it does not land in shell history), ``list`` and
``delete``. ``get_secret`` is for application code; no command prints a value.
"""

from __future__ import annotations

import argparse
import base64
import binascii
import getpass
import os
import re
import sys

from cryptography.exceptions import InvalidTag
from sqlalchemy import select
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from app.database import session_scope
from app.models import SecretEntry

MASTER_KEY_ENV = "DATALENS_SECRET_KEY"
MIN_KEY_BYTES = 32
PREFIX = "v1."

_NONCE_BYTES = 12
_TAG_BYTES = 16
_HKDF_SALT = b"datalens.secret-store.v1"
_HKDF_INFO = b"aes-256-gcm"
_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")

# Values a deployment copies from the example file and forgets to replace. They
# are not secrets, and sealing real credentials under one would be worse than
# refusing to start.
_PLACEHOLDERS = frozenset(
    {
        "change-me-in-production",
        "change-me",
        "changeme",
        "change_me",
        "please-change-me",
        "secret",
        "my-secret",
        "replace-me",
    }
)

_GENERATE = (
    'python -c "import base64,secrets;'
    'print(base64.urlsafe_b64encode(secrets.token_bytes(32)).decode())"'
)


class SecretError(RuntimeError):
    """Base class for a secret store failure safe to show an operator."""


class SecretKeyError(SecretError):
    """The master key is missing, a placeholder, or too weak to use."""


class SecretFormatError(SecretError):
    """A stored value is not a sealed value this module understands."""


class SecretDecryptionError(SecretError):
    """A stored value could not be opened with the configured master key."""


# ---------------------------------------------------------------------------
# master key
# ---------------------------------------------------------------------------


def _b64(value: str) -> bytes | None:
    padded = value + "=" * (-len(value) % 4)
    try:
        # urlsafe_b64decode is lenient about non-alphabet characters, which is
        # what makes a passphrase fall through to the raw-bytes branch below
        # instead of raising. A decoded result shorter than the minimum is
        # ignored for the same reason.
        return base64.urlsafe_b64decode(padded)
    except (binascii.Error, ValueError):
        return None


def _hex(value: str) -> bytes | None:
    try:
        return bytes.fromhex(value)
    except ValueError:
        return None


def _key_material(value: str) -> bytes:
    text = value.strip()
    if not text:
        raise SecretKeyError(
            f"{MASTER_KEY_ENV} is empty. Set it to a 32-byte base64 secret "
            f"({_GENERATE}) or a passphrase of at least {MIN_KEY_BYTES} characters."
        )
    if text.lower() in _PLACEHOLDERS:
        raise SecretKeyError(
            f"{MASTER_KEY_ENV} is still a placeholder. Generate a real secret: {_GENERATE}"
        )
    for decode in (_hex, _b64):
        material = decode(text)
        if material is not None and len(material) >= MIN_KEY_BYTES:
            return material
    raw = text.encode("utf-8")
    if len(raw) >= MIN_KEY_BYTES:
        return raw
    raise SecretKeyError(
        f"{MASTER_KEY_ENV} must provide at least {MIN_KEY_BYTES} bytes: base64, "
        f"hex, or a passphrase of at least {MIN_KEY_BYTES} characters. Generate "
        f"one with {_GENERATE}"
    )


def master_key() -> bytes:
    """The 32-byte AES key derived from ``DATALENS_SECRET_KEY``.

    Read on every call rather than cached: a test, or a process started with a
    corrected environment, must not keep using the previous key.
    """
    material = _key_material(os.environ.get(MASTER_KEY_ENV, ""))
    return HKDF(
        algorithm=hashes.SHA256(), length=32, salt=_HKDF_SALT, info=_HKDF_INFO
    ).derive(material)


def configured() -> bool:
    """Whether a master key is set at all."""
    return bool(os.environ.get(MASTER_KEY_ENV, "").strip())


def validate_configured() -> None:
    """Refuse an unusable key at startup; allow no key when nothing is stored."""
    if configured():
        master_key()


# ---------------------------------------------------------------------------
# sealing
# ---------------------------------------------------------------------------


def _aad(context: str) -> bytes:
    return f"datalens-secret:{context}".encode("utf-8")


def encrypt(value: str, *, context: str = "") -> str:
    """Seal ``value`` into the versioned envelope.

    ``context`` is authenticated but not stored: the entry name is passed here,
    so a ciphertext moved to a differently named row fails to open.
    """
    if not isinstance(value, str) or not value:
        raise ValueError("a secret value must be a non-empty string")
    nonce = os.urandom(_NONCE_BYTES)
    sealed = AESGCM(master_key()).encrypt(nonce, value.encode("utf-8"), _aad(context))
    return PREFIX + base64.urlsafe_b64encode(nonce + sealed).decode("ascii").rstrip("=")


def decrypt(token: str, *, context: str = "") -> str:
    """Open a sealed value, raising instead of guessing when it cannot."""
    if not isinstance(token, str) or not token.startswith(PREFIX):
        raise SecretFormatError("not a DataLens sealed value")
    payload = token[len(PREFIX) :]
    try:
        packed = base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4))
    except (binascii.Error, ValueError) as exc:
        raise SecretFormatError("sealed value is not valid base64") from exc
    if len(packed) < _NONCE_BYTES + _TAG_BYTES:
        raise SecretFormatError("sealed value is truncated")
    nonce, sealed = packed[:_NONCE_BYTES], packed[_NONCE_BYTES:]
    try:
        plain = AESGCM(master_key()).decrypt(nonce, sealed, _aad(context))
    except InvalidTag as exc:
        raise SecretDecryptionError(
            f"could not decrypt this secret: {MASTER_KEY_ENV} is not the key it "
            "was sealed with, or the stored value was modified"
        ) from exc
    try:
        return plain.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise SecretDecryptionError("decrypted bytes are not UTF-8 text") from exc


def is_sealed(value: object) -> bool:
    """Whether ``value`` already looks like this module's envelope."""
    return isinstance(value, str) and value.startswith(PREFIX)


# ---------------------------------------------------------------------------
# store
# ---------------------------------------------------------------------------


def _check_name(name: str) -> str:
    if not isinstance(name, str) or not _NAME.fullmatch(name):
        raise ValueError(
            "secret names are 1-128 characters: letters, digits, '_', '.' or '-' "
            "and must start with a letter or digit"
        )
    return name


def set_secret(name: str, value: str, *, description: str | None = None) -> None:
    """Create or replace a secret. The value is sealed before the row is touched."""
    name = _check_name(name)
    ciphertext = encrypt(value, context=name)
    with session_scope() as session:
        row = session.get(SecretEntry, name)
        if row is None:
            session.add(SecretEntry(name=name, ciphertext=ciphertext, description=description))
        else:
            row.ciphertext = ciphertext
            if description is not None:
                row.description = description


def get_secret(name: str) -> str | None:
    """The plaintext secret, or None when no row has that name.

    A row that exists and cannot be opened raises ``SecretDecryptionError``: an
    expired key must not look like a secret that was never set.
    """
    name = _check_name(name)
    with session_scope() as session:
        row = session.get(SecretEntry, name)
        if row is None:
            return None
        ciphertext = row.ciphertext
    return decrypt(ciphertext, context=name)


def delete_secret(name: str) -> bool:
    """Remove a secret. True when a row was deleted."""
    name = _check_name(name)
    with session_scope() as session:
        row = session.get(SecretEntry, name)
        if row is None:
            return False
        session.delete(row)
        return True


def list_secret_names() -> list[str]:
    """Every stored name, sorted. Values are never returned in bulk."""
    with session_scope() as session:
        return list(session.scalars(select(SecretEntry.name).order_by(SecretEntry.name)))


# ---------------------------------------------------------------------------
# command line
# ---------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m app.secrets",
        description="Manage DataLens secrets stored encrypted at rest.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_set = sub.add_parser("set", help="Create or replace a secret; the value is read from stdin.")
    p_set.add_argument("name")
    p_set.add_argument("--description", default=None)

    sub.add_parser("list", help="List stored names. Values are never printed.")

    p_delete = sub.add_parser("delete", help="Remove a secret.")
    p_delete.add_argument("name")

    args = parser.parse_args(argv)
    try:
        if args.command == "set":
            # Prompts without echo on a terminal; accepts a piped value for
            # automation. Either way the value is not an argument.
            if sys.stdin.isatty():
                value = getpass.getpass("Secret value: ")
            else:
                value = sys.stdin.readline().rstrip("\n")
            set_secret(args.name, value, description=args.description)
            print(f"Stored {args.name} encrypted.", file=sys.stderr)
        elif args.command == "list":
            for name in list_secret_names():
                print(name)
        else:
            if delete_secret(args.name):
                print(f"Deleted {args.name}.", file=sys.stderr)
            else:
                print(f"No secret named {args.name}.", file=sys.stderr)
                return 1
    except SecretError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
