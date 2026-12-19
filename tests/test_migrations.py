"""F-7 Stage 1: Alembic baseline and migration CLI against throwaway SQLite files.

These tests exercise the real Alembic upgrade path (not ``create_all``) and
cover the protection rules for unversioned existing databases. The production
target is PostgreSQL; PostgreSQL is NOT verified by this suite.
"""

from __future__ import annotations

import configparser
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from alembic import command as alembic_command
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from sqlalchemy import event, inspect, text
from sqlalchemy.exc import IntegrityError

from app import migrate
from app.database import Base, create_all, make_engine, reset_engine

PROJECT_ROOT = Path(__file__).resolve().parent.parent
EXPECTED_TABLES = {"users", "datasets", "analysis_jobs", "share_links", "secret_values"}


@pytest.fixture
def sqlite_url(tmp_path, monkeypatch):
    path = tmp_path / "migrations.db"
    url = f"sqlite:///{path}"
    monkeypatch.setenv("DATALENS_DB_URL", url)
    reset_engine()
    yield url, path
    reset_engine()


def _enable_foreign_keys(engine) -> None:
    @event.listens_for(engine, "connect")
    def _set_pragma(dbapi_connection, _connection_record):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()


def _seed(engine) -> None:
    """Insert one row into each model table using the schema as migrated."""
    with engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO users (id, email, password_hash, is_active) "
                "VALUES ('u1', 'user@example.com', 'hash', 1)"
            )
        )
        connection.execute(
            text(
                "INSERT INTO datasets (id, owner_id, name, original_filename, "
                "file_format, storage_uri, row_count, column_count, size_bytes) "
                "VALUES ('d1', 'u1', 'data', 'data.csv', 'csv', "
                "'datalens://datasets/d1', 10, 2, 100)"
            )
        )
        connection.execute(
            text(
                "INSERT INTO analysis_jobs (id, owner_id, dataset_id, job_type, "
                "status, progress, config, retry_count) "
                "VALUES ('j1', 'u1', 'd1', 'analyze', 'created', 0, '{}', 0)"
            )
        )
        connection.execute(
            text(
                "INSERT INTO share_links (id, token, owner_id, dataset_id, "
                "result_reference, revoke_token_hash, creator_key_hash, "
                "size_bytes, expires_at, access) "
                "VALUES ('s1', 'tok-1', 'u1', 'd1', '{}', 'revoke', 'creator', "
                "100, '2030-01-01 00:00:00', 'public')"
            )
        )
        connection.execute(
            text(
                "INSERT INTO secret_values (name, ciphertext) "
                "VALUES ('provider-key', 'sealed')"
            )
        )


def _counts(engine, tables=EXPECTED_TABLES) -> dict[str, int]:
    with engine.connect() as connection:
        return {
            table: connection.execute(text(f"SELECT COUNT(*) FROM {table}")).scalar_one()
            for table in sorted(tables)
        }


def _tables(engine) -> set[str]:
    return set(inspect(engine).get_table_names())


# ---------------------------------------------------------------------------
# fresh database upgrade
# ---------------------------------------------------------------------------


def test_fresh_upgrade_creates_exactly_the_five_tables_and_version(sqlite_url, capsys):
    url, _path = sqlite_url
    assert migrate.main(["upgrade", "head"]) == 0

    engine = make_engine(url)
    try:
        assert _tables(engine) == EXPECTED_TABLES | {"alembic_version"}
        with engine.connect() as connection:
            assert (
                connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
                == "0001_baseline"
            )
    finally:
        engine.dispose()

    captured = capsys.readouterr()
    assert "sqlite:///" in captured.err
    assert "0001_baseline" in captured.err


def test_schema_has_expected_indexes_unique_rules_and_foreign_keys(sqlite_url):
    url, _path = sqlite_url
    assert migrate.main(["upgrade", "head"]) == 0

    expected_indexes = {
        "users": {("ix_users_email", ("email",), True)},
        "datasets": {("ix_datasets_owner_id", ("owner_id",), False)},
        "analysis_jobs": {
            ("ix_analysis_jobs_owner_id", ("owner_id",), False),
            ("ix_analysis_jobs_dataset_id", ("dataset_id",), False),
        },
        "share_links": {
            ("ix_share_links_token", ("token",), True),
            ("ix_share_links_owner_id", ("owner_id",), False),
            ("ix_share_links_dataset_id", ("dataset_id",), False),
            ("ix_share_links_creator_key_hash", ("creator_key_hash",), False),
            ("ix_share_links_expires_at", ("expires_at",), False),
        },
        "secret_values": set(),
    }
    expected_foreign_keys = {
        ("datasets", ("owner_id",), "users", ("id",), "cascade"),
        ("analysis_jobs", ("owner_id",), "users", ("id",), "cascade"),
        ("analysis_jobs", ("dataset_id",), "datasets", ("id",), "set null"),
        ("share_links", ("owner_id",), "users", ("id",), "set null"),
        ("share_links", ("dataset_id",), "datasets", ("id",), "set null"),
    }

    engine = make_engine(url)
    try:
        inspector = inspect(engine)
        for table, expected in expected_indexes.items():
            actual = {
                (index["name"], tuple(index["column_names"]), bool(index["unique"]))
                for index in inspector.get_indexes(table)
            }
            assert actual == expected, table
        actual_foreign_keys = {
            (
                table,
                tuple(fk["constrained_columns"]),
                fk["referred_table"],
                tuple(fk["referred_columns"]),
                ((fk.get("options") or {}).get("ondelete") or "").lower(),
            )
            for table in EXPECTED_TABLES
            for fk in inspector.get_foreign_keys(table)
        }
        assert actual_foreign_keys == expected_foreign_keys
    finally:
        engine.dispose()


def test_sqlite_foreign_keys_enforce_expected_delete_actions(sqlite_url):
    url, _path = sqlite_url
    assert migrate.main(["upgrade", "head"]) == 0

    engine = make_engine(url)
    _enable_foreign_keys(engine)
    try:
        with engine.connect() as connection:
            assert connection.execute(text("PRAGMA foreign_keys")).scalar_one() == 1

        _seed(engine)

        # A child row with an unknown owner is rejected when enforcement is on.
        with pytest.raises(IntegrityError):
            with engine.begin() as connection:
                connection.execute(
                    text(
                        "INSERT INTO datasets (id, owner_id, name, original_filename, "
                        "file_format, storage_uri, row_count, column_count, size_bytes) "
                        "VALUES ('d-bad', 'missing', 'n', 'f', 'csv', 'u', 0, 0, 0)"
                    )
                )

        # Deleting the dataset sets dataset_id to NULL on jobs and shares.
        with engine.begin() as connection:
            connection.execute(text("DELETE FROM datasets WHERE id = 'd1'"))
        with engine.connect() as connection:
            assert (
                connection.execute(
                    text("SELECT dataset_id FROM analysis_jobs WHERE id = 'j1'")
                ).scalar_one()
                is None
            )
            assert (
                connection.execute(
                    text("SELECT dataset_id FROM share_links WHERE id = 's1'")
                ).scalar_one()
                is None
            )

        # Deleting the user cascades datasets/jobs and nulls share_links.owner_id.
        with engine.begin() as connection:
            connection.execute(text("DELETE FROM users WHERE id = 'u1'"))
        with engine.connect() as connection:
            assert connection.execute(text("SELECT COUNT(*) FROM datasets")).scalar_one() == 0
            assert connection.execute(text("SELECT COUNT(*) FROM analysis_jobs")).scalar_one() == 0
            assert (
                connection.execute(
                    text("SELECT owner_id FROM share_links WHERE id = 's1'")
                ).scalar_one()
                is None
            )
            # The secret store is not owned by a user, so its row remains.
            assert (
                connection.execute(text("SELECT COUNT(*) FROM secret_values")).scalar_one() == 1
            )
    finally:
        engine.dispose()


def test_repeated_upgrade_head_is_idempotent_and_keeps_data(sqlite_url):
    url, _path = sqlite_url
    assert migrate.main(["upgrade", "head"]) == 0

    engine = make_engine(url)
    try:
        _seed(engine)
        before = _counts(engine)
    finally:
        engine.dispose()

    assert migrate.main(["upgrade", "head"]) == 0

    engine = make_engine(url)
    try:
        assert _counts(engine) == before
        with engine.connect() as connection:
            assert (
                connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
                == "0001_baseline"
            )
    finally:
        engine.dispose()


def test_current_and_history_report_baseline(sqlite_url, capsys):
    assert migrate.main(["current"]) == 0
    assert "No revision" in capsys.readouterr().out

    assert migrate.main(["history"]) == 0
    assert "0001_baseline" in capsys.readouterr().out

    assert migrate.main(["upgrade", "head"]) == 0
    capsys.readouterr()

    assert migrate.main(["current"]) == 0
    assert "0001_baseline (head)" in capsys.readouterr().out


def test_migrated_schema_matches_sqlalchemy_metadata(sqlite_url, capsys):
    url, _path = sqlite_url

    # An unversioned database fails check before upgrade.
    assert migrate.main(["check"]) == 1
    capsys.readouterr()

    assert migrate.main(["upgrade", "head"]) == 0
    capsys.readouterr()

    engine = make_engine(url)
    try:
        assert migrate.schema_differences(engine) == []

        inspector = inspect(engine)
        assert set(inspector.get_table_names()) - {"alembic_version"} == set(
            Base.metadata.tables
        )
        for table_name, table in Base.metadata.tables.items():
            actual = {column["name"]: column for column in inspector.get_columns(table_name)}
            assert set(actual) == {column.name for column in table.columns}
            for column in table.columns:
                assert bool(actual[column.name]["nullable"]) == bool(column.nullable)
    finally:
        engine.dispose()

    assert migrate.main(["check"]) == 0
    assert "Schema matches revision 0001_baseline" in capsys.readouterr().out


def test_check_detects_schema_drift_at_head(sqlite_url, capsys):
    url, _path = sqlite_url
    assert migrate.main(["upgrade", "head"]) == 0
    capsys.readouterr()

    engine = make_engine(url)
    try:
        with engine.begin() as connection:
            connection.execute(text("ALTER TABLE users DROP COLUMN is_active"))
    finally:
        engine.dispose()

    assert migrate.main(["check"]) == 1
    output = capsys.readouterr()
    assert "users: missing column is_active" in output.err


# ---------------------------------------------------------------------------
# existing database protection and verified stamping
# ---------------------------------------------------------------------------


def test_upgrade_refuses_existing_unversioned_database(sqlite_url, capsys):
    url, _path = sqlite_url
    create_all(url)

    engine = make_engine(url)
    try:
        _seed(engine)
        before = _counts(engine)
    finally:
        engine.dispose()

    assert migrate.main(["upgrade", "head"]) == 1
    assert "Refusing to upgrade an existing database" in capsys.readouterr().err

    engine = make_engine(url)
    try:
        assert "alembic_version" not in _tables(engine)
        assert _counts(engine) == before
    finally:
        engine.dispose()


def test_verified_stamp_accepts_matching_schema_and_preserves_data(sqlite_url, capsys):
    url, _path = sqlite_url
    create_all(url)

    engine = make_engine(url)
    try:
        _seed(engine)
        before = _counts(engine)
    finally:
        engine.dispose()

    assert migrate.main(["stamp", "0001_baseline"]) == 0
    assert "Verified existing schema" in capsys.readouterr().out

    engine = make_engine(url)
    try:
        assert _counts(engine) == before
        with engine.connect() as connection:
            assert (
                connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
                == "0001_baseline"
            )
            assert (
                connection.execute(
                    text("SELECT email FROM users WHERE id = 'u1'")
                ).scalar_one()
                == "user@example.com"
            )
    finally:
        engine.dispose()

    assert migrate.main(["check"]) == 0


def test_stamp_refuses_a_drifted_legacy_schema(sqlite_url, capsys):
    """Simulate a database created before commit 691d48f."""
    url, _path = sqlite_url
    create_all(url)

    engine = make_engine(url)
    try:
        _seed(engine)
        with engine.begin() as connection:
            connection.execute(text("DROP TABLE secret_values"))
            connection.execute(text("DROP INDEX ix_share_links_creator_key_hash"))
            connection.execute(text("DROP INDEX ix_share_links_expires_at"))
            connection.execute(text("ALTER TABLE share_links DROP COLUMN creator_key_hash"))
            connection.execute(text("ALTER TABLE share_links DROP COLUMN size_bytes"))
            connection.execute(text("ALTER TABLE users DROP COLUMN is_active"))
        before = _counts(engine, EXPECTED_TABLES - {"secret_values"})
    finally:
        engine.dispose()

    assert migrate.main(["stamp", "0001_baseline"]) == 1
    error = capsys.readouterr().err
    assert "Refusing to stamp" in error
    assert "missing table: secret_values" in error
    assert "share_links: missing column creator_key_hash" in error
    assert "share_links: missing column size_bytes" in error
    assert "users: missing column is_active" in error
    assert "missing index ix_share_links_expires_at" in error
    assert "missing index ix_share_links_creator_key_hash" in error

    engine = make_engine(url)
    try:
        assert "alembic_version" not in _tables(engine)
        assert _counts(engine, EXPECTED_TABLES - {"secret_values"}) == before
    finally:
        engine.dispose()


def test_stamp_refuses_unexpected_table_or_column(sqlite_url, capsys):
    url, _path = sqlite_url
    create_all(url)

    engine = make_engine(url)
    try:
        with engine.begin() as connection:
            connection.execute(text("CREATE TABLE stray (id INTEGER PRIMARY KEY)"))
    finally:
        engine.dispose()

    assert migrate.main(["stamp", "0001_baseline"]) == 1
    error = capsys.readouterr().err
    assert "unexpected table: stray" in error

    engine = make_engine(url)
    try:
        with engine.begin() as connection:
            connection.execute(text("DROP TABLE stray"))
            connection.execute(text("ALTER TABLE users ADD COLUMN extra TEXT"))
    finally:
        engine.dispose()

    assert migrate.main(["stamp", "0001_baseline"]) == 1
    error = capsys.readouterr().err
    assert "users: unexpected column extra" in error

    engine = make_engine(url)
    try:
        assert "alembic_version" not in _tables(engine)
    finally:
        engine.dispose()


def test_stamp_refuses_empty_or_already_versioned_database(sqlite_url):
    assert migrate.main(["stamp", "0001_baseline"]) == 1

    assert migrate.main(["upgrade", "head"]) == 0
    assert migrate.main(["stamp", "0001_baseline"]) == 1
    assert migrate.main(["stamp", "head"]) == 1


def test_cli_failures_return_nonzero_exit_codes(sqlite_url):
    assert migrate.main([]) == 2
    assert migrate.main(["stamp", "does_not_exist"]) == 1
    assert migrate.main(["upgrade", "does_not_exist"]) == 1


def test_a_failing_migration_stops_and_returns_nonzero(
    sqlite_url, tmp_path, monkeypatch, capsys
):
    url, _path = sqlite_url
    script_dir = tmp_path / "migrations"
    versions = script_dir / "versions"
    versions.mkdir(parents=True)
    shutil.copy(
        PROJECT_ROOT / "migrations" / "versions" / "0001_baseline.py",
        versions / "0001_baseline.py",
    )
    shutil.copy(PROJECT_ROOT / "migrations" / "env.py", script_dir / "env.py")
    shutil.copy(
        PROJECT_ROOT / "migrations" / "script.py.mako", script_dir / "script.py.mako"
    )
    (versions / "0002_fail.py").write_text(
        "from alembic import op\n"
        "revision = '0002_fail'\n"
        "down_revision = '0001_baseline'\n"
        "branch_labels = None\n"
        "depends_on = None\n"
        "def upgrade():\n"
        "    raise RuntimeError('simulated migration failure')\n"
        "def downgrade():\n"
        "    pass\n"
    )
    config_path = tmp_path / "alembic.ini"
    parser = configparser.ConfigParser(interpolation=None)
    parser.read(PROJECT_ROOT / "alembic.ini")
    parser.set("alembic", "script_location", str(script_dir))
    parser.set("alembic", "prepend_sys_path", str(PROJECT_ROOT))
    with config_path.open("w") as handle:
        parser.write(handle)

    def fake_config() -> Config:
        return Config(str(config_path))

    monkeypatch.setattr(migrate, "_alembic_config", fake_config)

    assert migrate.main(["upgrade", "head"]) == 1
    error = capsys.readouterr().err
    assert "simulated migration failure" in error

    engine = make_engine(url)
    try:
        with engine.connect() as connection:
            revision = MigrationContext.configure(connection).get_current_revision()
        assert revision != "0002_fail"
    finally:
        engine.dispose()


def test_cli_subprocess_exit_codes(sqlite_url):
    url, _path = sqlite_url
    env = {**os.environ, "DATALENS_DB_URL": url}

    ok = subprocess.run(
        [sys.executable, "-m", "app.migrate", "upgrade", "head"],
        cwd=PROJECT_ROOT,
        env=env,
        capture_output=True,
        text=True,
    )
    assert ok.returncode == 0, ok.stderr

    ok = subprocess.run(
        [sys.executable, "-m", "app.migrate", "check"],
        cwd=PROJECT_ROOT,
        env=env,
        capture_output=True,
        text=True,
    )
    assert ok.returncode == 0, ok.stderr

    bad = subprocess.run(
        [sys.executable, "-m", "app.migrate", "upgrade", "no_such_revision"],
        cwd=PROJECT_ROOT,
        env=env,
        capture_output=True,
        text=True,
    )
    assert bad.returncode != 0
    assert "supersecret" not in bad.stdout + bad.stderr

    unknown = subprocess.run(
        [sys.executable, "-m", "app.migrate", "not-a-command"],
        cwd=PROJECT_ROOT,
        env=env,
        capture_output=True,
        text=True,
    )
    assert unknown.returncode == 2


def test_cli_output_and_errors_hide_the_password(monkeypatch, capsys):
    secret_url = "postgresql+psycopg2://datalens:supersecret@db:5432/datalens"
    monkeypatch.setenv("DATALENS_DB_URL", secret_url)

    # history touches no database; the printed target URL must stay redacted.
    assert migrate.main(["history"]) == 0
    captured = capsys.readouterr()
    assert "supersecret" not in captured.out + captured.err
    assert "0001_baseline" in captured.out

    redacted = migrate._redact_message(f"connection to {secret_url} failed: supersecret")
    assert "supersecret" not in redacted
    assert "***" in redacted


def test_baseline_downgrade_drops_all_model_tables(sqlite_url):
    """Downgrade is for disposable databases only; the CLI never runs it."""
    url, _path = sqlite_url
    assert migrate.main(["upgrade", "head"]) == 0

    alembic_command.downgrade(migrate._alembic_config(), "base")

    engine = make_engine(url)
    try:
        assert _tables(engine) - {"sqlite_sequence"} == {"alembic_version"}
        with engine.connect() as connection:
            count = connection.execute(
                text("SELECT COUNT(*) FROM alembic_version")
            ).scalar_one()
        assert count == 0
    finally:
        engine.dispose()
