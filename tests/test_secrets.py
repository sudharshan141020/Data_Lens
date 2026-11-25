"""The encrypted secret store: master-key validation, sealing and persistence.

Runs against a throwaway SQLite file, like the other persistence tests: the
store only uses portable SQLAlchemy constructs.
"""

import base64

import pytest
from sqlalchemy import inspect

from app import secrets
from app.database import create_all, get_engine, reset_engine, session_scope
from app.models import SecretEntry

VALID_KEY = base64.urlsafe_b64encode(bytes(range(32))).decode("ascii")
OTHER_KEY = base64.urlsafe_b64encode(bytes(range(32, 64))).decode("ascii")


@pytest.fixture
def database(tmp_path, monkeypatch):
    monkeypatch.setenv("DATALENS_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("DATALENS_DB_URL", f"sqlite:///{tmp_path / 'secrets.db'}")
    monkeypatch.setenv(secrets.MASTER_KEY_ENV, VALID_KEY)
    reset_engine()
    create_all()
    yield tmp_path
    reset_engine()


def _row(name):
    with session_scope() as session:
        return session.get(SecretEntry, name)


def _retag(token, mutate):
    """Rebuild a sealed value after changing its packed bytes."""
    prefix, payload = token.split(".", 1)
    packed = bytearray(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    mutate(packed)
    return prefix + "." + base64.urlsafe_b64encode(bytes(packed)).decode("ascii").rstrip("=")


# ---------------------------------------------------------------------------
# master key validation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "value",
    ["change-me-in-production", "changeme", "please-change-me", "short-key", "        "],
)
def test_an_unusable_master_key_is_refused(monkeypatch, value):
    monkeypatch.setenv(secrets.MASTER_KEY_ENV, value)

    with pytest.raises(secrets.SecretKeyError):
        secrets.master_key()


def test_the_error_names_the_variable_and_how_to_generate_a_key(monkeypatch):
    monkeypatch.delenv(secrets.MASTER_KEY_ENV, raising=False)

    with pytest.raises(secrets.SecretKeyError) as caught:
        secrets.master_key()

    message = str(caught.value)
    assert secrets.MASTER_KEY_ENV in message
    assert "token_bytes" in message


def test_a_base64_key_is_accepted(monkeypatch):
    monkeypatch.setenv(secrets.MASTER_KEY_ENV, VALID_KEY)
    assert len(secrets.master_key()) == 32


def test_a_hex_key_is_accepted(monkeypatch):
    monkeypatch.setenv(secrets.MASTER_KEY_ENV, bytes(range(32)).hex())
    assert len(secrets.master_key()) == 32


def test_a_long_passphrase_is_accepted(monkeypatch):
    monkeypatch.setenv(secrets.MASTER_KEY_ENV, "a passphrase long enough to be useful")
    assert len(secrets.master_key()) == 32


def test_the_key_is_derived_deterministically(monkeypatch):
    monkeypatch.setenv(secrets.MASTER_KEY_ENV, VALID_KEY)
    assert secrets.master_key() == secrets.master_key()


def test_startup_is_quiet_when_no_key_is_configured(monkeypatch):
    monkeypatch.delenv(secrets.MASTER_KEY_ENV, raising=False)

    assert secrets.configured() is False
    secrets.validate_configured()          # no exception: the store is unused


def test_startup_refuses_a_placeholder(monkeypatch):
    monkeypatch.setenv(secrets.MASTER_KEY_ENV, "change-me-in-production")

    with pytest.raises(secrets.SecretKeyError):
        secrets.validate_configured()


# ---------------------------------------------------------------------------
# sealing
# ---------------------------------------------------------------------------


def test_a_sealed_value_round_trips_and_hides_the_plaintext(database):
    token = secrets.encrypt("sk-live-very-secret")

    assert token.startswith(secrets.PREFIX)
    assert "sk-live-very-secret" not in token
    assert secrets.decrypt(token) == "sk-live-very-secret"


def test_every_encryption_uses_a_fresh_nonce(database):
    assert secrets.encrypt("same value") != secrets.encrypt("same value")


def test_a_tampered_value_is_refused(database):
    token = secrets.encrypt("value")

    tampered = _retag(token, lambda packed: packed.__setitem__(-1, packed[-1] ^ 0x01))

    with pytest.raises(secrets.SecretDecryptionError):
        secrets.decrypt(tampered)


def test_another_master_key_cannot_open_a_value(database, monkeypatch):
    token = secrets.encrypt("value")
    monkeypatch.setenv(secrets.MASTER_KEY_ENV, OTHER_KEY)

    with pytest.raises(secrets.SecretDecryptionError):
        secrets.decrypt(token)


def test_a_value_is_bound_to_its_context(database):
    token = secrets.encrypt("value", context="alpha")

    with pytest.raises(secrets.SecretDecryptionError):
        secrets.decrypt(token, context="beta")


@pytest.mark.parametrize("token", ["plain", "v2.abc", "v1.", "v1.not-base64!!"])
def test_a_malformed_envelope_is_refused(token):
    with pytest.raises(secrets.SecretFormatError):
        secrets.decrypt(token)


def test_an_empty_value_is_refused(database):
    with pytest.raises(ValueError):
        secrets.set_secret("provider", "")


# ---------------------------------------------------------------------------
# store
# ---------------------------------------------------------------------------


def test_a_stored_secret_round_trips(database):
    secrets.set_secret("provider", "sk-live-very-secret", description="Example provider")

    assert secrets.get_secret("provider") == "sk-live-very-secret"
    assert _row("provider").description == "Example provider"


def test_only_the_ciphertext_is_persisted(database):
    secrets.set_secret("provider", "sk-live-very-secret")

    row = _row("provider")
    assert row is not None
    assert row.ciphertext.startswith(secrets.PREFIX)
    assert "sk-live-very-secret" not in row.ciphertext
    assert secrets.decrypt(row.ciphertext, context="provider") == "sk-live-very-secret"


def test_an_unknown_secret_is_none_not_an_error(database):
    assert secrets.get_secret("missing") is None


def test_setting_again_replaces_the_value(database):
    secrets.set_secret("provider", "first")
    secrets.set_secret("provider", "second")

    assert secrets.get_secret("provider") == "second"
    assert secrets.list_secret_names() == ["provider"]


def test_listing_is_sorted_and_returns_names_only(database):
    secrets.set_secret("z-provider", "z")
    secrets.set_secret("a-provider", "a")

    assert secrets.list_secret_names() == ["a-provider", "z-provider"]


def test_deleting_reports_whether_a_row_was_removed(database):
    secrets.set_secret("provider", "value")

    assert secrets.delete_secret("provider") is True
    assert secrets.get_secret("provider") is None
    assert secrets.delete_secret("provider") is False


def test_a_ciphertext_copied_to_another_name_does_not_open(database):
    secrets.set_secret("provider-a", "value")

    with session_scope() as session:
        session.add(SecretEntry(name="provider-b", ciphertext=_row("provider-a").ciphertext))

    with pytest.raises(secrets.SecretDecryptionError):
        secrets.get_secret("provider-b")


def test_a_row_sealed_with_another_key_fails_loudly(database, monkeypatch):
    secrets.set_secret("provider", "value")
    monkeypatch.setenv(secrets.MASTER_KEY_ENV, OTHER_KEY)

    with pytest.raises(secrets.SecretDecryptionError):
        secrets.get_secret("provider")


def test_the_store_refuses_to_write_without_a_key(database, monkeypatch):
    monkeypatch.delenv(secrets.MASTER_KEY_ENV, raising=False)

    with pytest.raises(secrets.SecretKeyError):
        secrets.set_secret("provider", "value")

    assert _row("provider") is None


@pytest.mark.parametrize("name", ["", "has space", "-leading", "slash/name", "a" * 129])
def test_secret_names_are_validated(database, name):
    with pytest.raises(ValueError):
        secrets.set_secret(name, "value")


def test_the_key_is_not_written_into_the_database(database):
    secrets.set_secret("provider", "value")

    assert VALID_KEY not in str(_row("provider").__dict__)


def test_the_migration_creates_the_secret_table(database):
    assert "secret_values" in inspect(get_engine()).get_table_names()
