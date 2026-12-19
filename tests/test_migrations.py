"""F-7 Stage 1: Alembic baseline and migration CLI against throwaway SQLite files.

These tests exercise the real Alembic upgrade path (not ``create_all``) and
cover the protection rules for unversioned existing databases. The production
target is PostgreSQL; PostgreSQL is NOT verified by this suite.
"""

from __future__ import annotations

import configparser
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from alembic import command as alembic_command
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from sqlalchemy import Column, Index, MetaData, String, Table, event, inspect, text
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


def _fresh_engine(tmp_path, filename: str):
    url = f"sqlite:///{tmp_path / filename}"
    create_all(url)
    return make_engine(url)


def _append_table_constraint(create_sql: str, clause: str) -> str:
    close = create_sql.rfind(")")
    assert close > 0
    return create_sql[:close].rstrip() + ",\n\t" + clause + "\n" + create_sql[close:]


def _rebuild_sqlite_table(engine, table_name: str, transform) -> None:
    """Rebuild one table on a throwaway SQLite DB with transformed DDL."""
    with engine.begin() as connection:
        create_sql = connection.execute(
            text("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = :name"),
            {"name": table_name},
        ).scalar_one()
        index_sqls = [
            row[0]
            for row in connection.execute(
                text(
                    "SELECT sql FROM sqlite_master WHERE type = 'index' "
                    "AND tbl_name = :name AND sql IS NOT NULL"
                ),
                {"name": table_name},
            )
        ]
        new_sql = transform(create_sql)
        temp_name = f"{table_name}__new"
        prefix = f"CREATE TABLE {table_name} "
        assert prefix in new_sql
        new_sql = new_sql.replace(prefix, f"CREATE TABLE {temp_name} ", 1)
        connection.exec_driver_sql(new_sql)
        connection.exec_driver_sql(
            f'INSERT INTO "{temp_name}" SELECT * FROM "{table_name}"'
        )
        connection.exec_driver_sql(f'DROP TABLE "{table_name}"')
        connection.exec_driver_sql(
            f'ALTER TABLE "{temp_name}" RENAME TO "{table_name}"'
        )
        for sql in index_sqls:
            connection.exec_driver_sql(sql)


def _write_script_config(tmp_path, extra_modules: dict[str, str] | None = None) -> Path:
    script_dir = tmp_path / "migrations"
    versions = script_dir / "versions"
    versions.mkdir(parents=True, exist_ok=True)
    shutil.copy(
        PROJECT_ROOT / "migrations" / "versions" / "0001_baseline.py",
        versions / "0001_baseline.py",
    )
    shutil.copy(PROJECT_ROOT / "migrations" / "env.py", script_dir / "env.py")
    shutil.copy(
        PROJECT_ROOT / "migrations" / "script.py.mako", script_dir / "script.py.mako"
    )
    for filename, source in (extra_modules or {}).items():
        (versions / filename).write_text(source)
    config_path = tmp_path / "alembic.ini"
    parser = configparser.ConfigParser(interpolation=None)
    parser.read(PROJECT_ROOT / "alembic.ini")
    parser.set("alembic", "script_location", str(script_dir))
    parser.set("alembic", "prepend_sys_path", str(PROJECT_ROOT))
    with config_path.open("w") as handle:
        parser.write(handle)
    return config_path


NOOP_0002 = (
    "revision = '0002_noop'\n"
    "down_revision = '0001_baseline'\n"
    "branch_labels = None\n"
    "depends_on = None\n"
    "def upgrade():\n"
    "    pass\n"
    "def downgrade():\n"
    "    pass\n"
)


FAIL_0002 = (
    "revision = '0002_fail'\n"
    "down_revision = '0001_baseline'\n"
    "branch_labels = None\n"
    "depends_on = None\n"
    "def upgrade():\n"
    "    raise RuntimeError('simulated migration failure')\n"
    "def downgrade():\n"
    "    pass\n"
)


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
    """Exercise known legacy-style drift before stamping.

    This fixture removes secret_values, two share_links columns/indexes and
    users.is_active together. It is a drift scenario, not an exact
    pre-691d48f schema: users.is_active already existed before that commit.
    """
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


def test_a_failing_migration_stops_and_preserves_revision_schema_and_data(
    sqlite_url, tmp_path, monkeypatch, capsys
):
    url, _path = sqlite_url
    assert migrate.main(["upgrade", "head"]) == 0
    capsys.readouterr()

    engine = make_engine(url)
    try:
        _seed(engine)
        before_counts = _counts(engine)
        tables_before = _tables(engine)
        assert migrate.schema_differences(engine) == []
    finally:
        engine.dispose()

    config_path = _write_script_config(tmp_path, {"0002_fail.py": FAIL_0002})
    monkeypatch.setattr(migrate, "_alembic_config", lambda: Config(str(config_path)))

    assert migrate.main(["upgrade", "head"]) == 1
    error = capsys.readouterr().err
    assert "simulated migration failure" in error

    engine = make_engine(url)
    try:
        with engine.connect() as connection:
            revision = MigrationContext.configure(connection).get_current_revision()
            email = connection.execute(
                text("SELECT email FROM users WHERE id = 'u1'")
            ).scalar_one()
        assert revision == "0001_baseline"
        assert _tables(engine) == tables_before
        assert _counts(engine) == before_counts
        assert email == "user@example.com"
        assert migrate.schema_differences(engine) == []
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


def test_stamp_head_alias_verifies_and_preserves_data(sqlite_url, capsys):
    url, _path = sqlite_url
    create_all(url)

    engine = make_engine(url)
    try:
        _seed(engine)
        before = _counts(engine)
    finally:
        engine.dispose()

    assert migrate.main(["stamp", "head"]) == 0
    assert "Verified existing schema" in capsys.readouterr().out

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


def test_upgrade_without_explicit_revision_uses_head(sqlite_url):
    url, _path = sqlite_url
    assert migrate.main(["upgrade"]) == 0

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


def test_current_reports_empty_alembic_version_table(sqlite_url, capsys):
    url, _path = sqlite_url
    assert migrate.main(["upgrade", "head"]) == 0
    capsys.readouterr()

    engine = make_engine(url)
    try:
        with engine.begin() as connection:
            connection.execute(text("DELETE FROM alembic_version"))
    finally:
        engine.dispose()

    assert migrate.main(["current"]) == 0
    assert "No revision (empty alembic_version table)." in capsys.readouterr().out
    assert migrate.main(["check"]) == 1
    assert "is not head '0001_baseline'" in capsys.readouterr().err


def test_check_rejects_non_head_revision(sqlite_url, tmp_path, monkeypatch, capsys):
    url, _path = sqlite_url
    assert migrate.main(["upgrade", "head"]) == 0
    capsys.readouterr()

    config_path = _write_script_config(tmp_path, {"0002_noop.py": NOOP_0002})
    monkeypatch.setattr(migrate, "_alembic_config", lambda: Config(str(config_path)))

    assert migrate.main(["check"]) == 1
    assert (
        "current revision '0001_baseline' is not head '0002_noop'"
        in capsys.readouterr().err
    )
    assert migrate.main(["current"]) == 0
    output = capsys.readouterr().out
    assert "0001_baseline" in output
    assert "(head)" not in output


def test_cli_subprocess_failures_with_password_urls_are_redacted():
    password = "review-super-secret-password"
    urls = {
        "malformed": (
            f"postgresql+psycopg2://datalens:{password}@db.example:notaport/datalens"
        ),
        "unreachable": (
            f"postgresql+psycopg2://datalens:{password}@127.0.0.1:1/"
            "datalens?connect_timeout=1"
        ),
    }
    commands = [
        (["upgrade", "head"], "Migration failed:"),
        (["current"], "Could not read current revision:"),
        (["check"], "Check failed:"),
        (["stamp", "head"], "Stamp failed:"),
    ]
    for kind, url in urls.items():
        env = {**os.environ, "DATALENS_DB_URL": url}
        for args, expected_prefix in commands:
            result = subprocess.run(
                [sys.executable, "-m", "app.migrate", *args],
                cwd=PROJECT_ROOT,
                env=env,
                capture_output=True,
                text=True,
            )
            combined = result.stdout + result.stderr
            assert result.returncode != 0, (kind, args, combined)
            assert password not in combined, (kind, args, combined)
            assert "Traceback (most recent call last)" not in combined, (
                kind,
                args,
                combined,
            )
            assert expected_prefix in combined, (kind, args, combined)
            assert "Database:" in combined, (kind, args, combined)


def test_unexpected_check_constraint_is_rejected(sqlite_url, capsys):
    url, _path = sqlite_url
    create_all(url)

    engine = make_engine(url)
    try:
        _rebuild_sqlite_table(
            engine,
            "users",
            lambda sql: _append_table_constraint(
                sql, "CONSTRAINT ck_users_active CHECK (is_active IN (0, 1))"
            ),
        )
        differences = migrate.schema_differences(engine)
    finally:
        engine.dispose()

    assert any(
        "users: unexpected check constraint ck_users_active" in difference
        for difference in differences
    )
    assert any("is_active in (0, 1)" in difference for difference in differences)

    assert migrate.main(["stamp", "head"]) == 1
    error = capsys.readouterr().err
    assert "Refusing to stamp" in error
    assert "unexpected check constraint ck_users_active" in error
    engine = make_engine(url)
    try:
        assert "alembic_version" not in _tables(engine)
    finally:
        engine.dispose()


def test_partial_unique_index_is_detected(sqlite_url, capsys):
    url, _path = sqlite_url
    assert migrate.main(["upgrade", "head"]) == 0
    capsys.readouterr()

    engine = make_engine(url)
    try:
        with engine.begin() as connection:
            connection.exec_driver_sql("DROP INDEX ix_users_email")
            connection.exec_driver_sql(
                "CREATE UNIQUE INDEX ix_users_email ON users (email) "
                "WHERE id IS NOT NULL"
            )
        differences = migrate.schema_differences(engine)
    finally:
        engine.dispose()

    assert any(
        "users: missing index ix_users_email" in difference
        for difference in differences
    )
    assert any(
        "users: unexpected index ix_users_email" in difference
        and "sqlite_where" in difference
        and "id is not null" in difference
        for difference in differences
    )
    assert migrate.main(["check"]) == 1
    assert "unexpected index ix_users_email" in capsys.readouterr().err


def test_expression_index_is_detected_and_uninspectable_index_refused(sqlite_url, capsys):
    url, _path = sqlite_url
    create_all(url)
    engine = make_engine(url)
    try:
        _seed(engine)
        before = _counts(engine)
        with engine.begin() as connection:
            connection.exec_driver_sql(
                "CREATE INDEX ix_users_lower_email ON users (lower(email))"
            )
        differences = migrate.schema_differences(engine)
    finally:
        engine.dispose()

    assert any(
        "users: cannot verify index 'ix_users_lower_email'" in difference
        for difference in differences
    )
    assert any(
        "skipped by reflection" in difference and "lower(email)" in difference
        for difference in differences
    )

    assert migrate.main(["stamp", "head"]) == 1
    error = capsys.readouterr().err
    assert "Refusing to stamp" in error
    assert "cannot verify index 'ix_users_lower_email'" in error
    engine = make_engine(url)
    try:
        assert "alembic_version" not in _tables(engine)
        assert _counts(engine) == before
    finally:
        engine.dispose()


def test_changed_index_semantics_are_rejected(tmp_path):
    cases = [
        (
            "unique.db",
            ["DROP INDEX ix_users_email", "CREATE INDEX ix_users_email ON users (email)"],
            "users: missing index ix_users_email on [email asc collate binary] "
            "(unique=True)",
            "users: unexpected index ix_users_email on [email asc collate binary] "
            "(unique=False)",
        ),
        (
            "direction.db",
            [
                "DROP INDEX ix_share_links_expires_at",
                "CREATE INDEX ix_share_links_expires_at ON share_links (expires_at DESC)",
            ],
            "share_links: missing index ix_share_links_expires_at on "
            "[expires_at asc collate binary] (unique=False)",
            "share_links: unexpected index ix_share_links_expires_at on "
            "[expires_at desc collate binary] (unique=False)",
        ),
        (
            "columns.db",
            [
                "DROP INDEX ix_share_links_token",
                "CREATE UNIQUE INDEX ix_share_links_token ON share_links (owner_id, token)",
            ],
            "share_links: missing index ix_share_links_token on "
            "[token asc collate binary] (unique=True)",
            "share_links: unexpected index ix_share_links_token on "
            "[owner_id asc collate binary, token asc collate binary] (unique=True)",
        ),
    ]
    for filename, statements, missing_text, unexpected_text in cases:
        engine = _fresh_engine(tmp_path, filename)
        try:
            with engine.begin() as connection:
                for statement in statements:
                    connection.exec_driver_sql(statement)
            differences = migrate.schema_differences(engine)
        finally:
            engine.dispose()
        assert missing_text in differences, (filename, differences)
        assert unexpected_text in differences, (filename, differences)


def test_postgresql_index_options_are_part_of_the_index_signature():
    metadata = MetaData()
    table = Table(
        "items",
        metadata,
        Column("id", String(36), primary_key=True),
        Column("email", String(254)),
    )
    index = Index(
        "ix_items_email",
        table.c.email,
        unique=True,
        postgresql_where=text("id IS NOT NULL"),
        postgresql_using="btree",
        postgresql_include=["id"],
    )

    signature = migrate._expected_index_signature(index)
    options = dict(signature[4])
    assert options["postgresql_where"] == "id is not null"
    assert options["postgresql_using"] == "btree"
    assert options["postgresql_include"] == ("id",)

    changed = migrate._option_map(
        {
            "postgresql_where": text("id IS NULL"),
            "postgresql_using": "btree",
            "postgresql_include": ["id"],
        }
    )
    assert changed != signature[4]


def test_extra_unique_constraint_is_rejected(sqlite_url, capsys):
    url, _path = sqlite_url
    create_all(url)

    engine = make_engine(url)
    try:
        _rebuild_sqlite_table(
            engine,
            "users",
            lambda sql: _append_table_constraint(
                sql, "CONSTRAINT uq_users_password_hash UNIQUE (password_hash)"
            ),
        )
        differences = migrate.schema_differences(engine)
    finally:
        engine.dispose()

    assert "users: unexpected unique constraint on ['password_hash']" in differences
    assert migrate.main(["stamp", "head"]) == 1
    error = capsys.readouterr().err
    assert "unexpected unique constraint on ['password_hash']" in error
    engine = make_engine(url)
    try:
        assert "alembic_version" not in _tables(engine)
    finally:
        engine.dispose()


def test_missing_extra_and_changed_foreign_keys_are_detected(tmp_path):
    engine = _fresh_engine(tmp_path, "missing_fk.db")
    try:
        _rebuild_sqlite_table(
            engine,
            "analysis_jobs",
            lambda sql: re.sub(
                r",\s*FOREIGN KEY\(dataset_id\) REFERENCES datasets \(id\) "
                r"ON DELETE set null",
                "",
                sql,
            ),
        )
        missing = migrate.schema_differences(engine)
    finally:
        engine.dispose()
    assert (
        "analysis_jobs: missing foreign key ['dataset_id'] -> datasets['id'] "
        "(ondelete=set null)"
    ) in missing

    engine = _fresh_engine(tmp_path, "extra_fk.db")
    try:
        _rebuild_sqlite_table(
            engine,
            "share_links",
            lambda sql: _append_table_constraint(
                sql,
                "CONSTRAINT fk_share_links_extra FOREIGN KEY(creator_key_hash) "
                "REFERENCES secret_values (name)",
            ),
        )
        extra = migrate.schema_differences(engine)
    finally:
        engine.dispose()
    assert any(
        "share_links: unexpected foreign key ['creator_key_hash'] -> "
        "secret_values['name'] (ondelete=none)" in difference
        for difference in extra
    )

    engine = _fresh_engine(tmp_path, "changed_fk.db")
    try:
        _rebuild_sqlite_table(
            engine,
            "datasets",
            lambda sql: sql.replace("ON DELETE cascade", "ON DELETE restrict"),
        )
        changed = migrate.schema_differences(engine)
    finally:
        engine.dispose()
    assert (
        "datasets: missing foreign key ['owner_id'] -> users['id'] "
        "(ondelete=cascade)"
    ) in changed
    assert (
        "datasets: unexpected foreign key ['owner_id'] -> users['id'] "
        "(ondelete=restrict)"
    ) in changed


def test_type_nullability_and_server_default_drift_are_detected(tmp_path):
    cases = [
        (
            "type.db",
            lambda sql: sql.replace("email VARCHAR(254)", "email VARCHAR(255)"),
            "users.email: type is varchar(255), expected varchar(254)",
        ),
        (
            "nullable.db",
            lambda sql: sql.replace("password_hash TEXT NOT NULL", "password_hash TEXT"),
            "users.password_hash: nullable is True, expected False",
        ),
        (
            "default.db",
            lambda sql: sql.replace(
                "is_active BOOLEAN DEFAULT 1 NOT NULL",
                "is_active BOOLEAN DEFAULT 0 NOT NULL",
            ),
            "users.is_active: default is 'false', expected 'true'",
        ),
    ]
    for filename, transform, expected in cases:
        engine = _fresh_engine(tmp_path, filename)
        try:
            _rebuild_sqlite_table(engine, "users", transform)
            differences = migrate.schema_differences(engine)
        finally:
            engine.dispose()
        assert expected in differences, (filename, differences)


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
