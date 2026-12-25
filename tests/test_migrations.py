"""F-7 Stage 1: Alembic baseline and migration CLI against throwaway SQLite files.

These tests exercise the real Alembic upgrade path (not ``create_all``) and
cover the protection rules for unversioned existing databases. The production
target is PostgreSQL; PostgreSQL is NOT verified by this suite. The focused
PostgreSQL-shaped reflection tests at the bottom check reflection behavior
without a live PostgreSQL server.
"""

from __future__ import annotations

import configparser
import os
import re
import shutil
import subprocess
import sys
import warnings
from pathlib import Path

import pytest
from alembic import command as alembic_command
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from sqlalchemy import (
    Column,
    ForeignKey,
    Index,
    MetaData,
    String,
    Table,
    UniqueConstraint,
    event,
    inspect,
    text,
)
from sqlalchemy.dialects.postgresql.base import PGDialect
from sqlalchemy.exc import IntegrityError, OperationalError, SAWarning

from app import migrate
from app.database import Base, create_all, make_engine, reset_engine

PROJECT_ROOT = Path(__file__).resolve().parent.parent
EXPECTED_TABLES = {"users", "datasets", "analysis_jobs", "share_links", "secret_values"}


@pytest.fixture(autouse=True)
def _clear_adoption_env(monkeypatch):
    monkeypatch.delenv(migrate.ADOPT_REVISION_ENV, raising=False)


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


ADD_COLUMN_0002 = (
    "revision = '0002_add_column'\n"
    "down_revision = '0001_baseline'\n"
    "branch_labels = None\n"
    "depends_on = None\n"
    "from alembic import op\n"
    "import sqlalchemy as sa\n"
    "def upgrade():\n"
    "    op.add_column('users', "
    "sa.Column('nickname', sa.String(length=50), nullable=True))\n"
    "def downgrade():\n"
    "    pass\n"
)


UNSUPPORTED_0002 = (
    "revision = '0002_execute'\n"
    "down_revision = '0001_baseline'\n"
    "branch_labels = None\n"
    "depends_on = None\n"
    "from alembic import op\n"
    "def upgrade():\n"
    "    op.execute('UPDATE users SET is_active = true')\n"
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


def test_schema_replayed_for_named_revision_matches_migrated_schema(sqlite_url):
    url, _path = sqlite_url
    assert migrate.main(["upgrade", "head"]) == 0
    expected = migrate._expected_metadata_for_revision(
        migrate._alembic_config(), "0001_baseline"
    )
    engine = make_engine(url)
    try:
        assert set(expected.tables) == EXPECTED_TABLES
        assert migrate.schema_differences(engine, expected) == []
    finally:
        engine.dispose()


def test_fresh_compose_style_upgrade_head_works_without_adoption_setting(sqlite_url, capsys):
    url, _path = sqlite_url
    assert migrate.main(["upgrade", "head"]) == 0
    captured = capsys.readouterr()
    assert "0001_baseline" in captured.err
    assert "adopt" not in captured.err.lower()

    engine = make_engine(url)
    try:
        with engine.connect() as connection:
            assert (
                connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
                == "0001_baseline"
            )
    finally:
        engine.dispose()


def test_existing_unversioned_database_refused_without_explicit_adoption(sqlite_url, capsys):
    url, _path = sqlite_url
    create_all(url)
    engine = make_engine(url)
    try:
        _seed(engine)
        before = _counts(engine)
    finally:
        engine.dispose()

    assert migrate.main(["upgrade", "head"]) == 1
    error = capsys.readouterr().err
    assert "Refusing to upgrade an existing database" in error
    assert "adopt 0001_baseline" in error
    assert migrate.ADOPT_REVISION_ENV in error

    engine = make_engine(url)
    try:
        assert "alembic_version" not in _tables(engine)
        assert _counts(engine) == before
    finally:
        engine.dispose()


def test_explicit_adoption_verifies_and_preserves_rows(sqlite_url, capsys):
    url, _path = sqlite_url
    create_all(url)
    engine = make_engine(url)
    try:
        _seed(engine)
        before = _counts(engine)
    finally:
        engine.dispose()

    assert migrate.main(["adopt", "0001_baseline"]) == 0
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
                connection.execute(text("SELECT email FROM users WHERE id = 'u1'")).scalar_one()
                == "user@example.com"
            )
    finally:
        engine.dispose()
    assert migrate.main(["check"]) == 0
    capsys.readouterr()

    # A repeated adoption refuses because the database is already versioned.
    assert migrate.main(["adopt", "0001_baseline"]) == 1
    assert "Refusing to adopt" in capsys.readouterr().err
    # Repeated upgrade stays safe and keeps every row.
    assert migrate.main(["upgrade", "head"]) == 0
    engine = make_engine(url)
    try:
        assert _counts(engine) == before
    finally:
        engine.dispose()


def test_explicit_adoption_refuses_drifted_schema(sqlite_url, capsys):
    url, _path = sqlite_url
    create_all(url)
    engine = make_engine(url)
    try:
        _seed(engine)
        before = _counts(engine)
        with engine.begin() as connection:
            connection.execute(text("DROP TABLE secret_values"))
    finally:
        engine.dispose()

    assert migrate.main(["adopt", "0001_baseline"]) == 1
    error = capsys.readouterr().err
    assert "Refusing to adopt" in error
    assert "missing table: secret_values" in error
    assert "0001_baseline" in error
    engine = make_engine(url)
    try:
        assert "alembic_version" not in _tables(engine)
        assert _counts(engine, EXPECTED_TABLES - {"secret_values"}) == {
            key: value for key, value in before.items() if key != "secret_values"
        }
    finally:
        engine.dispose()


def test_opt_in_upgrade_adopts_matching_existing_database_then_upgrades(
    sqlite_url, monkeypatch, capsys
):
    url, _path = sqlite_url
    create_all(url)
    engine = make_engine(url)
    try:
        _seed(engine)
        before = _counts(engine)
    finally:
        engine.dispose()

    monkeypatch.setenv(migrate.ADOPT_REVISION_ENV, "0001_baseline")
    assert migrate.main(["upgrade", "head"]) == 0
    captured = capsys.readouterr()
    assert "verifying adoption at 0001_baseline" in captured.err
    assert "Verified existing schema" in captured.out
    assert "Database upgraded to 0001_baseline." in captured.err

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

    # A second start with the same setting is a no-op for the versioned database.
    assert migrate.main(["upgrade", "head"]) == 0
    engine = make_engine(url)
    try:
        assert _counts(engine) == before
    finally:
        engine.dispose()


def test_opt_in_upgrade_refuses_drifted_existing_database(sqlite_url, monkeypatch, capsys):
    url, _path = sqlite_url
    create_all(url)
    engine = make_engine(url)
    try:
        with engine.begin() as connection:
            connection.execute(text("ALTER TABLE users DROP COLUMN is_active"))
    finally:
        engine.dispose()

    monkeypatch.setenv(migrate.ADOPT_REVISION_ENV, "0001_baseline")
    assert migrate.main(["upgrade", "head"]) == 1
    error = capsys.readouterr().err
    assert "Refusing to adopt" in error
    assert "users: missing column is_active" in error
    engine = make_engine(url)
    try:
        assert "alembic_version" not in _tables(engine)
    finally:
        engine.dispose()


def test_legacy_79ecdf3_schema_is_refused_with_exact_differences(sqlite_url, capsys):
    """Schema shape from the first persistence commit (79ecdf3).

    It has users.is_active, but lacks secret_values and the share_links
    columns/indexes added by 691d48f and 803e2e8.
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
        before = _counts(engine, EXPECTED_TABLES - {"secret_values"})
    finally:
        engine.dispose()

    assert migrate.main(["adopt", "0001_baseline"]) == 1
    error = capsys.readouterr().err
    assert "Refusing to adopt" in error
    assert "missing table: secret_values" in error
    assert "share_links: missing column creator_key_hash" in error
    assert "share_links: missing column size_bytes" in error
    assert "missing index ix_share_links_expires_at" in error
    assert "missing index ix_share_links_creator_key_hash" in error
    assert "users: missing column is_active" not in error

    engine = make_engine(url)
    try:
        assert "alembic_version" not in _tables(engine)
        assert _counts(engine, EXPECTED_TABLES - {"secret_values"}) == before
    finally:
        engine.dispose()


def test_legacy_691d48f_schema_missing_secret_values_is_refused(sqlite_url, capsys):
    url, _path = sqlite_url
    create_all(url)
    engine = make_engine(url)
    try:
        _seed(engine)
        with engine.begin() as connection:
            connection.execute(text("DROP TABLE secret_values"))
        before = _counts(engine, EXPECTED_TABLES - {"secret_values"})
    finally:
        engine.dispose()

    assert migrate.main(["adopt", "0001_baseline"]) == 1
    error = capsys.readouterr().err
    assert "Refusing to adopt" in error
    assert "missing table: secret_values" in error
    engine = make_engine(url)
    try:
        assert "alembic_version" not in _tables(engine)
        assert _counts(engine, EXPECTED_TABLES - {"secret_values"}) == before
    finally:
        engine.dispose()


def test_adoption_fails_closed_when_revision_cannot_be_replayed(
    sqlite_url, tmp_path, monkeypatch, capsys
):
    url, _path = sqlite_url
    create_all(url)
    config_path = _write_script_config(
        tmp_path, {"0002_execute.py": UNSUPPORTED_0002}
    )
    monkeypatch.setattr(migrate, "_alembic_config", lambda: Config(str(config_path)))

    assert migrate.main(["adopt", "head"]) == 1
    error = capsys.readouterr().err
    assert "Adoption failed" in error
    assert "cannot be replayed" in error
    engine = make_engine(url)
    try:
        assert "alembic_version" not in _tables(engine)
    finally:
        engine.dispose()


@pytest.mark.parametrize("command", ["adopt", "stamp"])
def test_adoption_at_named_baseline_works_when_later_revision_exists(
    sqlite_url, tmp_path, monkeypatch, capsys, command
):
    url, _path = sqlite_url
    create_all(url)
    engine = make_engine(url)
    try:
        _seed(engine)
        before = _counts(engine)
    finally:
        engine.dispose()

    config_path = _write_script_config(tmp_path, {"0002_noop.py": NOOP_0002})
    monkeypatch.setattr(migrate, "_alembic_config", lambda: Config(str(config_path)))

    assert migrate.main([command, "0001_baseline"]) == 0
    assert "Verified existing schema and stamped it at 0001_baseline." in capsys.readouterr().out
    engine = make_engine(url)
    try:
        with engine.connect() as connection:
            assert (
                connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
                == "0001_baseline"
            )
    finally:
        engine.dispose()

    assert migrate.main(["upgrade", "head"]) == 0
    engine = make_engine(url)
    try:
        assert _counts(engine) == before
        with engine.connect() as connection:
            assert (
                connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
                == "0002_noop"
            )
    finally:
        engine.dispose()
    assert migrate.main(["upgrade", "head"]) == 0
    assert migrate.main(["check"]) == 0


def test_adoption_targets_the_named_revision_not_later_models(
    sqlite_url, tmp_path, monkeypatch, capsys
):
    url, _path = sqlite_url
    create_all(url)
    engine = make_engine(url)
    try:
        _seed(engine)
        before = _counts(engine)
    finally:
        engine.dispose()

    config_path = _write_script_config(
        tmp_path, {"0002_add_column.py": ADD_COLUMN_0002}
    )
    monkeypatch.setattr(migrate, "_alembic_config", lambda: Config(str(config_path)))

    assert migrate.main(["adopt", "head"]) == 1
    error = capsys.readouterr().err
    assert "Refusing to adopt" in error
    assert "users: missing column nickname" in error
    engine = make_engine(url)
    try:
        assert "alembic_version" not in _tables(engine)
    finally:
        engine.dispose()

    assert migrate.main(["adopt", "0001_baseline"]) == 0
    capsys.readouterr()
    assert migrate.main(["upgrade", "head"]) == 0
    engine = make_engine(url)
    try:
        assert _counts(engine) == before
        columns = {column["name"] for column in inspect(engine).get_columns("users")}
        assert "nickname" in columns
        with engine.connect() as connection:
            assert (
                connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
                == "0002_add_column"
            )
    finally:
        engine.dispose()


def test_compose_migrate_configuration_keeps_adoption_opt_in():
    compose = (PROJECT_ROOT / "docker-compose.yml").read_text()
    env_example = (PROJECT_ROOT / ".env.example").read_text()
    assert 'command: ["python", "-m", "app.migrate", "upgrade", "head"]' in compose
    assert 'DATALENS_MIGRATE_ADOPT_REVISION: ${DATALENS_MIGRATE_ADOPT_REVISION:-}' in compose
    assert "DATALENS_MIGRATE_ADOPT_REVISION=" in env_example
    assert compose.count("condition: service_completed_successfully") >= 3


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
    assert migrate.main(["adopt", "does_not_exist"]) == 1
    assert migrate.main(["stamp", "does_not_exist"]) == 1
    assert migrate.main(["upgrade", "does_not_exist"]) == 1


def test_adopt_refuses_empty_and_already_versioned_database(sqlite_url):
    assert migrate.main(["adopt", "0001_baseline"]) == 1
    assert migrate.main(["upgrade", "head"]) == 0
    assert migrate.main(["adopt", "0001_baseline"]) == 1
    assert migrate.main(["adopt", "head"]) == 1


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
        (["verify", "head"], "Verification failed:"),
        (["adopt", "head"], "Adoption failed:"),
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

    signature = migrate._expected_index_signature(
        index, "postgresql", {"id": "none", "email": "default"}
    )
    options = dict(signature[4])
    assert options["postgresql_where"] == "id is not null"
    assert "postgresql_using" not in options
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


# ---------------------------------------------------------------------------
# PostgreSQL-shaped reflection hardening (no live PostgreSQL server needed)
# ---------------------------------------------------------------------------


def test_postgresql_index_direction_and_null_ordering_use_reflection():
    metadata = MetaData()
    table = Table("items", metadata, Column("email", String(254)))
    asc_index = Index("ix_asc", table.c.email)
    desc_index = Index("ix_desc", table.c.email.desc())
    desc_last_index = Index("ix_desc_last", table.c.email.desc().nulls_last())
    asc_first_index = Index("ix_asc_first", table.c.email.asc().nulls_first())
    column_collations = {"email": "default"}

    expected_asc = migrate._expected_index_signature(
        asc_index, "postgresql", column_collations
    )
    expected_desc = migrate._expected_index_signature(
        desc_index, "postgresql", column_collations
    )
    expected_desc_last = migrate._expected_index_signature(
        desc_last_index, "postgresql", column_collations
    )
    expected_asc_first = migrate._expected_index_signature(
        asc_first_index, "postgresql", column_collations
    )
    assert expected_asc[1][0] == ("email", "asc", "nulls_last", "default")
    assert expected_desc[1][0] == ("email", "desc", "nulls_first", "default")
    assert expected_desc_last[1][0] == ("email", "desc", "nulls_last", "default")
    assert expected_asc_first[1][0] == ("email", "asc", "nulls_first", "default")

    def reflected(name, sorting=None):
        data = {
            "name": name,
            "column_names": ["email"],
            "unique": False,
            "dialect_options": {"postgresql_include": []},
        }
        if sorting is not None:
            data["column_sorting"] = sorting
        signature, reason = migrate._index_signature_from_reflection(
            data,
            "postgresql",
            index_collations={name: ("default",)},
        )
        assert reason is None
        return signature

    asc_reflected = reflected("ix_asc")
    desc_reflected = reflected("ix_desc", {"email": ("desc",)})
    desc_last_reflected = reflected(
        "ix_desc_last", {"email": ("desc", "nulls_last")}
    )
    asc_first_reflected = reflected("ix_asc_first", {"email": ("nulls_first",)})

    assert asc_reflected == expected_asc
    assert desc_reflected == expected_desc
    assert desc_last_reflected == expected_desc_last
    assert asc_first_reflected == expected_asc_first
    assert desc_reflected != expected_asc
    assert desc_last_reflected != expected_desc
    assert asc_first_reflected != expected_asc

    bad_data = {
        "name": "ix_asc",
        "column_names": ["email"],
        "column_sorting": {"email": ("desc", "asc")},
        "unique": False,
    }
    signature, reason = migrate._index_signature_from_reflection(
        bad_data,
        "postgresql",
        index_collations={"ix_asc": ("default",)},
    )
    assert signature is None
    assert "conflicting sort directions" in reason


def test_postgresql_index_collation_compares_with_column_collation():
    metadata = MetaData()
    table = Table(
        "items",
        metadata,
        Column("default_col", String(10)),
        Column("declared_col", String(10, collation="C")),
    )
    default_index = Index("ix_default", table.c.default_col)
    declared_index = Index("ix_declared", table.c.declared_col)
    column_collations = {"default_col": "default", "declared_col": "c"}

    expected_default = migrate._expected_index_signature(
        default_index, "postgresql", column_collations
    )
    expected_declared = migrate._expected_index_signature(
        declared_index, "postgresql", column_collations
    )
    assert expected_default[1][0] == ("default_col", "asc", "nulls_last", "default")
    assert expected_declared[1][0] == ("declared_col", "asc", "nulls_last", "c")

    def reflected(name, column, collation):
        signature, reason = migrate._index_signature_from_reflection(
            {
                "name": name,
                "column_names": [column],
                "unique": False,
                "dialect_options": {"postgresql_include": []},
            },
            "postgresql",
            index_collations={name: (collation,)},
        )
        assert reason is None
        return signature

    assert reflected("ix_default", "default_col", "default") == expected_default
    assert reflected("ix_default", "default_col", "c") != expected_default
    assert reflected("ix_declared", "declared_col", "c") == expected_declared
    assert reflected("ix_declared", "declared_col", "default") != expected_declared

    class _CatalogConnection:
        def __init__(self, column_rows, index_rows):
            self.column_rows = column_rows
            self.index_rows = index_rows
            self.statements = []

        def execute(self, statement, params):
            sql = str(statement)
            self.statements.append(sql)
            if "indcollation" in sql:
                return _FakeResult(self.index_rows)
            return _FakeResult(self.column_rows)

    connection = _CatalogConnection(
        [
            ("email", 100, "default", "pg_catalog"),
            ("expires_at", 0, None, None),
        ],
        [
            ("ix_items_email", 1, 100, "default", "pg_catalog"),
            ("ix_items_expires_at", 1, 0, None, None),
        ],
    )
    column_labels, index_labels = migrate._postgresql_catalog_collations(
        connection, "items"
    )
    assert any("indcollation" in sql for sql in connection.statements)
    assert column_labels == {"email": "default", "expires_at": "none"}
    assert index_labels == {
        "ix_items_email": ("default",),
        "ix_items_expires_at": ("none",),
    }
    assert migrate._collation_label(950, "C", "my_schema") == "my_schema.c"

    broken = _CatalogConnection(
        [("email", 100, "default", "pg_catalog")],
        [("ix_items_email", 1, 999, None, None)],
    )
    with pytest.raises(ValueError, match="could not be resolved"):
        migrate._postgresql_catalog_collations(broken, "items")


def test_postgresql_expression_index_reflection_fails_closed():
    signature, reason = migrate._index_signature_from_reflection(
        {
            "name": "ix_items_lower_email",
            "column_names": [None],
            "expressions": ["lower(email)"],
            "unique": False,
        },
        "postgresql",
        index_collations={"ix_items_lower_email": ("default",)},
    )
    assert signature is None
    assert "expressions cannot be verified" in reason

    signature, reason = migrate._index_signature_from_reflection(
        {
            "name": "ix_items_email",
            "column_names": ["email"],
            "unique": False,
        },
        "postgresql",
        index_collations={},
    )
    assert signature is None
    assert "collation could not be inspected" in reason


def test_dialect_option_normalization_is_recursive_and_normalizes_pg_defaults():
    left = migrate._option_map(
        {
            "postgresql_with": {
                "fillfactor": "70",
                "autovacuum_enabled": "false",
            },
            "postgresql_ops": {"email": "text_pattern_ops"},
        }
    )
    right = migrate._option_map(
        {
            "postgresql_ops": {"email": "TEXT_PATTERN_OPS"},
            "postgresql_with": {
                "autovacuum_enabled": "false",
                "fillfactor": 70,
            },
        }
    )
    assert left == right
    assert dict(left)["postgresql_with"] == (
        ("autovacuum_enabled", "false"),
        ("fillfactor", "70"),
    )
    assert dict(left)["postgresql_ops"] == (("email", "text_pattern_ops"),)

    nested_left = migrate._canonical_option(
        {"b": {"y": 2, "x": "1"}, "a": [{"q": 1, "p": 2}]}
    )
    nested_right = migrate._canonical_option(
        {"a": [{"p": "2", "q": "1"}], "b": {"x": 1, "y": "2"}}
    )
    assert nested_left == nested_right

    defaults = migrate._option_map(
        {
            "postgresql_using": "BTREE",
            "postgresql_include": [],
            "postgresql_nulls_not_distinct": False,
            "postgresql_with": {},
        }
    )
    assert defaults == ()

    meaningful = dict(
        migrate._option_map(
            {
                "postgresql_using": "gin",
                "postgresql_include": ["id"],
                "postgresql_nulls_not_distinct": True,
                "postgresql_where": text("email IS NOT NULL"),
                "postgresql_ops": {"email": "text_pattern_ops"},
                "postgresql_with": {"fillfactor": "70"},
                "postgresql_tablespace": "fastspace",
                "postgresql_invalid": True,
            }
        )
    )
    assert meaningful["postgresql_using"] == "gin"
    assert meaningful["postgresql_include"] == ("id",)
    assert meaningful["postgresql_nulls_not_distinct"] is True
    assert meaningful["postgresql_where"] == "email is not null"
    assert meaningful["postgresql_ops"] == (("email", "text_pattern_ops"),)
    assert meaningful["postgresql_with"] == (("fillfactor", "70"),)
    assert meaningful["postgresql_tablespace"] == "fastspace"
    assert meaningful["postgresql_invalid"] is True


def test_postgresql_unique_constraint_options_and_backing_index():
    metadata = MetaData()
    table = Table(
        "items",
        metadata,
        Column("id", String(36), primary_key=True),
        Column("email", String(254)),
        Column("extra", String(36)),
    )
    constraint = UniqueConstraint(
        table.c.email,
        name="uq_items_email",
        postgresql_include=["extra"],
        postgresql_nulls_not_distinct=True,
    )
    expected = migrate._expected_unique_signature(constraint)
    reflected = {
        "name": "uq_items_email",
        "column_names": ["email"],
        "dialect_options": {
            "postgresql_include": ["extra"],
            "postgresql_nulls_not_distinct": True,
        },
    }
    assert migrate._actual_unique_signature(reflected) == expected

    changed_nulls = {
        **reflected,
        "dialect_options": {
            "postgresql_include": ["extra"],
            "postgresql_nulls_not_distinct": False,
        },
    }
    changed_include = {
        **reflected,
        "dialect_options": {
            "postgresql_include": ["id"],
            "postgresql_nulls_not_distinct": True,
        },
    }
    assert migrate._actual_unique_signature(changed_nulls) != expected
    assert migrate._actual_unique_signature(changed_include) != expected

    simple_metadata = MetaData()
    simple_table = Table(
        "simple_items",
        simple_metadata,
        Column("id", String(36), primary_key=True),
        Column("email", String(254)),
    )
    simple = UniqueConstraint(simple_table.c.email, name="uq_simple_email")
    expected_simple = migrate._expected_unique_signature(simple)
    actual_simple = migrate._actual_unique_signature(
        {
            "name": "uq_simple_email",
            "column_names": ["email"],
            "dialect_options": {
                "postgresql_include": [],
                "postgresql_nulls_not_distinct": False,
            },
        }
    )
    assert actual_simple == expected_simple
    assert expected_simple[1] == ()

    class _BackingIndexInspector:
        def get_indexes(self, table_name):
            return [
                {
                    "name": "uq_items_email",
                    "column_names": ["email"],
                    "unique": True,
                    "duplicates_constraint": "uq_items_email",
                    "dialect_options": {
                        "postgresql_include": ["extra"],
                        "postgresql_nulls_not_distinct": True,
                    },
                },
                {
                    "name": "ix_items_extra",
                    "column_names": ["extra"],
                    "unique": False,
                    "dialect_options": {"postgresql_include": []},
                },
            ]

    signatures, uninspectable = migrate._reflected_indexes(
        None,
        _BackingIndexInspector(),
        "items",
        "postgresql",
        index_collations={"ix_items_extra": ("default",)},
    )
    assert [signature[0] for signature in signatures] == ["ix_items_extra"]
    assert uninspectable == []


def test_foreign_key_options_schema_normalization_and_reflection_warnings():
    metadata = MetaData()
    Table("parent", metadata, Column("id", String(36), primary_key=True))
    child = Table(
        "child",
        metadata,
        Column("id", String(36), primary_key=True),
        Column(
            "parent_id",
            String(36),
            ForeignKey(
                "parent.id",
                ondelete="cascade",
                onupdate="restrict",
                match="FULL",
                deferrable=True,
                initially="DEFERRED",
            ),
        ),
    )
    fk = next(iter(child.foreign_keys))
    expected = migrate._expected_foreign_key_shape(fk, "public")
    base_reflected = {
        "constrained_columns": ["parent_id"],
        "referred_schema": "public",
        "referred_table": "parent",
        "referred_columns": ["id"],
        "options": {
            "ondelete": "CASCADE",
            "onupdate": "RESTRICT",
            "match": "FULL",
            "deferrable": True,
            "initially": "DEFERRED",
        },
    }
    assert migrate._actual_foreign_key_shape(base_reflected, "public") == expected
    assert (
        migrate._actual_foreign_key_shape(
            {**base_reflected, "referred_schema": None}, "public"
        )
        == expected
    )
    assert (
        migrate._actual_foreign_key_shape(
            {**base_reflected, "referred_schema": "other"}, "public"
        )
        != expected
    )
    for field, value in [
        ("ondelete", "SET NULL"),
        ("onupdate", "CASCADE"),
        ("match", "SIMPLE"),
        ("deferrable", False),
        ("initially", "IMMEDIATE"),
    ]:
        options = dict(base_reflected["options"])
        options[field] = value
        assert (
            migrate._actual_foreign_key_shape(
                {**base_reflected, "options": options}, "public"
            )
            != expected
        ), field

    with pytest.raises(ValueError, match="not inspected"):
        migrate._actual_foreign_key_shape(
            {
                **base_reflected,
                "options": {"ondelete": "cascade", "unexpected_option": "x"},
            },
            "public",
        )
    with pytest.raises(ValueError, match="not reflected"):
        migrate._actual_foreign_key_shape({"referred_table": "parent"}, "public")

    class _WarningInspector:
        def get_foreign_keys(self, table_name):
            warnings.warn("foreign key reflection incomplete", SAWarning)
            return []

    differences = []
    assert (
        migrate._inspect_fail_closed(
            lambda: _WarningInspector().get_foreign_keys("child"),
            "child",
            differences,
        )
        == []
    )
    assert any(
        "child: cannot verify schema reliably: foreign key reflection incomplete"
        in difference
        for difference in differences
    )

    schema_metadata = MetaData()
    schemed_parent = Table(
        "parent",
        schema_metadata,
        Column("id", String(36), primary_key=True),
        schema="public",
    )
    schemed_child = Table(
        "schemed_child",
        schema_metadata,
        Column("id", String(36), primary_key=True),
        Column("parent_id", String(36), ForeignKey("public.parent.id")),
    )
    schemed_fk = next(iter(schemed_child.foreign_keys))
    assert migrate._expected_foreign_key_shape(schemed_fk, "public")[3] is None
    assert schemed_parent.name == "parent"


class _FakeResult:
    def __init__(self, rows):
        self._rows = rows

    def fetchall(self):
        return list(self._rows)


class _FakePGConnection:
    def __init__(self, inspector):
        self.inspector = inspector
        self.statements = []

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return False

    def execute(self, statement, params=None):
        sql = str(statement)
        self.statements.append(sql)
        table = (params or {}).get("table_name")
        if "indcollation" in sql:
            return _FakeResult(self.inspector.catalog_index_rows.get(table, []))
        return _FakeResult(self.inspector.catalog_column_rows.get(table, []))


class _FakePGEngine:
    def __init__(self, inspector):
        self.inspector = inspector
        self.dialect = PGDialect()

    def connect(self):
        return _FakePGConnection(self.inspector)


class _FakePGInspector:
    default_schema_name = "public"

    def __init__(self):
        self.dialect = PGDialect()
        self.tables = set(Base.metadata.tables)
        self.columns = {}
        self.pk = {}
        self.indexes = {}
        self.unique = {}
        self.checks = {}
        self.foreign_keys = {}
        self.catalog_column_rows = {}
        self.catalog_index_rows = {}
        self.fk_warning = False
        for table_name, table in Base.metadata.tables.items():
            self._build_table(table_name, table)

    def _collation_for(self, column):
        if isinstance(column.type, String):
            return (100, "default", "pg_catalog")
        return (0, None, None)

    def _build_table(self, table_name, table):
        columns = []
        column_rows = []
        columns_by_name = {column.name: column for column in table.columns}
        for column in table.columns:
            default = (
                migrate._default_to_text(column.server_default, self.dialect)
                if column.server_default is not None
                else None
            )
            if (
                isinstance(default, str)
                and default.startswith("'")
                and default.endswith("'")
            ):
                default = default + "::character varying"
            columns.append(
                {
                    "name": column.name,
                    "type": column.type,
                    "nullable": bool(column.nullable),
                    "default": default,
                }
            )
            oid, collname, namespace = self._collation_for(column)
            column_rows.append((column.name, oid, collname, namespace))
        self.columns[table_name] = columns
        self.catalog_column_rows[table_name] = column_rows
        self.pk[table_name] = {
            "constrained_columns": [
                column.name for column in table.primary_key.columns
            ]
        }

        indexes = []
        index_rows = []
        for index in table.indexes:
            names = []
            sorting = {}
            for expression in index.expressions:
                (
                    element,
                    direction,
                    nulls,
                    is_column,
                ) = migrate._expected_expression_parts(expression, "postgresql")
                assert is_column
                names.append(element.name)
                if direction == "desc":
                    tokens = ["desc"]
                    if nulls != "nulls_first":
                        tokens.append(nulls)
                    sorting[element.name] = tuple(tokens)
                elif nulls != "nulls_last":
                    sorting[element.name] = (nulls,)
            entry = {
                "name": index.name,
                "column_names": names,
                "unique": bool(index.unique),
                "dialect_options": {"postgresql_include": []},
            }
            if sorting:
                entry["column_sorting"] = sorting
            indexes.append(entry)
            for ordinal, name in enumerate(names, 1):
                oid, collname, namespace = self._collation_for(columns_by_name[name])
                index_rows.append((index.name, ordinal, oid, collname, namespace))
        self.indexes[table_name] = indexes
        self.catalog_index_rows[table_name] = index_rows

        uniques = []
        for constraint in table.constraints:
            if isinstance(constraint, UniqueConstraint):
                options = {
                    "postgresql_include": [],
                    "postgresql_nulls_not_distinct": False,
                }
                options.update(dict(getattr(constraint, "dialect_kwargs", {}) or {}))
                uniques.append(
                    {
                        "name": constraint.name,
                        "column_names": [
                            column.name for column in constraint.columns
                        ],
                        "dialect_options": options,
                    }
                )
        self.unique[table_name] = uniques
        self.checks[table_name] = []

        fks = []
        for fk in table.foreign_keys:
            options = {}
            if fk.ondelete:
                options["ondelete"] = fk.ondelete
            if fk.onupdate:
                options["onupdate"] = fk.onupdate
            if fk.match:
                options["match"] = fk.match
            if fk.deferrable:
                options["deferrable"] = True
            if fk.initially:
                options["initially"] = fk.initially
            fks.append(
                {
                    "name": fk.constraint.name,
                    "constrained_columns": [fk.parent.name],
                    "referred_schema": "public",
                    "referred_table": fk.column.table.name,
                    "referred_columns": [fk.column.name],
                    "options": options,
                }
            )
        self.foreign_keys[table_name] = fks

    def get_table_names(self, *args, **kwargs):
        return sorted(self.tables)

    def get_columns(self, table_name, *args, **kwargs):
        return list(self.columns[table_name])

    def get_pk_constraint(self, table_name, *args, **kwargs):
        return dict(self.pk[table_name])

    def get_indexes(self, table_name, *args, **kwargs):
        return [dict(item) for item in self.indexes[table_name]]

    def get_unique_constraints(self, table_name, *args, **kwargs):
        return [dict(item) for item in self.unique[table_name]]

    def get_check_constraints(self, table_name, *args, **kwargs):
        return list(self.checks[table_name])

    def get_foreign_keys(self, table_name, *args, **kwargs):
        if self.fk_warning:
            warnings.warn("foreign key reflection incomplete", SAWarning)
        return [dict(item) for item in self.foreign_keys[table_name]]


def test_postgresql_schema_reflection_baseline_matches(monkeypatch):
    inspector = _FakePGInspector()
    monkeypatch.setattr(migrate, "inspect", lambda connection: inspector)
    assert migrate.schema_differences(_FakePGEngine(inspector)) == []

    inspector = _FakePGInspector()
    inspector.unique["users"].append(
        {
            "name": "uq_users_email_temp",
            "column_names": ["email"],
            "dialect_options": {
                "postgresql_include": [],
                "postgresql_nulls_not_distinct": True,
            },
        }
    )
    inspector.indexes["users"].append(
        {
            "name": "uq_users_email_temp",
            "column_names": ["email"],
            "unique": True,
            "duplicates_constraint": "uq_users_email_temp",
            "dialect_options": {
                "postgresql_include": [],
                "postgresql_nulls_not_distinct": True,
            },
        }
    )
    differences = migrate.schema_differences(_FakePGEngine(inspector))
    assert (
        "users: unexpected unique constraint on ['email'] "
        "with options={'postgresql_nulls_not_distinct': True}"
    ) in differences
    assert not any(
        "unexpected index uq_users_email_temp" in difference
        for difference in differences
    )


def test_postgresql_changed_index_direction_and_collation_are_rejected(monkeypatch):
    inspector = _FakePGInspector()
    monkeypatch.setattr(migrate, "inspect", lambda connection: inspector)
    engine = _FakePGEngine(inspector)
    index = next(
        item for item in inspector.indexes["users"] if item["name"] == "ix_users_email"
    )
    index["column_sorting"] = {"email": ("desc",)}
    differences = migrate.schema_differences(engine)
    assert (
        "users: missing index ix_users_email on "
        "[email asc nulls_last collate default] (unique=True)"
    ) in differences
    assert (
        "users: unexpected index ix_users_email on "
        "[email desc nulls_first collate default] (unique=True)"
    ) in differences

    inspector = _FakePGInspector()
    inspector.catalog_index_rows["users"] = [
        (name, ordinal, 950, "C", "pg_catalog")
        for name, ordinal, *_rest in inspector.catalog_index_rows["users"]
    ]
    differences = migrate.schema_differences(_FakePGEngine(inspector))
    assert any(
        "users: unexpected index ix_users_email" in difference
        and "collate c" in difference
        for difference in differences
    )

    inspector = _FakePGInspector()
    inspector.catalog_index_rows["users"] = [
        ("ix_users_email", 1, 999, None, None)
    ]
    differences = migrate.schema_differences(_FakePGEngine(inspector))
    assert any(
        "users: cannot verify indexes reliably: "
        "PostgreSQL index catalog metadata could not be read:" in difference
        for difference in differences
    )


def test_postgresql_changed_foreign_key_and_reflection_warning_are_rejected(
    monkeypatch,
):
    inspector = _FakePGInspector()
    monkeypatch.setattr(migrate, "inspect", lambda connection: inspector)
    engine = _FakePGEngine(inspector)
    inspector.foreign_keys["datasets"][0]["options"]["onupdate"] = "cascade"
    differences = migrate.schema_differences(engine)
    assert (
        "datasets: missing foreign key ['owner_id'] -> users['id'] "
        "(ondelete=cascade)"
    ) in differences
    assert (
        "datasets: unexpected foreign key ['owner_id'] -> users['id'] "
        "(ondelete=cascade, onupdate=cascade)"
    ) in differences

    inspector = _FakePGInspector()
    inspector.foreign_keys["datasets"][0]["referred_schema"] = "other"
    differences = migrate.schema_differences(_FakePGEngine(inspector))
    assert any(
        "datasets: unexpected foreign key ['owner_id'] -> other.users['id']"
        in difference
        for difference in differences
    )

    inspector = _FakePGInspector()
    inspector.fk_warning = True
    differences = migrate.schema_differences(_FakePGEngine(inspector))
    assert any(
        "cannot verify schema reliably: foreign key reflection incomplete"
        in difference
        for difference in differences
    )


# ---------------------------------------------------------------------------
# F-7 Stage 2A: read-only verify command
# ---------------------------------------------------------------------------


def test_verify_matches_versioned_baseline_without_changing_data_or_revision(
    sqlite_url, capsys
):
    url, _path = sqlite_url
    assert migrate.main(["upgrade", "head"]) == 0
    capsys.readouterr()

    engine = make_engine(url)
    try:
        _seed(engine)
        before = _counts(engine)
    finally:
        engine.dispose()

    assert migrate.main(["verify", "0001_baseline"]) == 0
    captured = capsys.readouterr()
    assert "Schema matches revision 0001_baseline." in captured.out
    assert "sqlite:///" in captured.err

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

    assert migrate.main(["verify", "head"]) == 0
    captured = capsys.readouterr()
    assert "Schema matches revision 0001_baseline." in captured.out


def test_verify_matches_unversioned_database_without_stamping_or_creating_version(
    sqlite_url, capsys
):
    url, _path = sqlite_url
    create_all(url)
    engine = make_engine(url)
    try:
        _seed(engine)
        before = _counts(engine)
    finally:
        engine.dispose()

    assert migrate.main(["verify", "0001_baseline"]) == 0
    assert "Schema matches revision 0001_baseline." in capsys.readouterr().out

    engine = make_engine(url)
    try:
        assert "alembic_version" not in _tables(engine)
        assert _counts(engine) == before
    finally:
        engine.dispose()


def test_verify_reports_missing_table_and_column_without_changes(sqlite_url, capsys):
    url, _path = sqlite_url
    create_all(url)
    engine = make_engine(url)
    try:
        _seed(engine)
        with engine.begin() as connection:
            connection.execute(text("DROP TABLE secret_values"))
            connection.execute(text("ALTER TABLE users DROP COLUMN is_active"))
        before = _counts(engine, EXPECTED_TABLES - {"secret_values"})
    finally:
        engine.dispose()

    assert migrate.main(["verify", "0001_baseline"]) == 1
    error = capsys.readouterr().err
    assert "Schema does not match revision 0001_baseline:" in error
    assert "missing table: secret_values" in error
    assert "users: missing column is_active" in error

    engine = make_engine(url)
    try:
        assert "alembic_version" not in _tables(engine)
        assert _counts(engine, EXPECTED_TABLES - {"secret_values"}) == before
    finally:
        engine.dispose()


def test_verify_reports_unexpected_table_and_column_and_keeps_revision_row(
    sqlite_url, capsys
):
    url, _path = sqlite_url
    assert migrate.main(["upgrade", "head"]) == 0
    capsys.readouterr()

    engine = make_engine(url)
    try:
        _seed(engine)
        before = _counts(engine)
        with engine.begin() as connection:
            connection.execute(text("CREATE TABLE stray (id INTEGER PRIMARY KEY)"))
            connection.execute(text("ALTER TABLE users ADD COLUMN extra TEXT"))
    finally:
        engine.dispose()

    assert migrate.main(["verify", "0001_baseline"]) == 1
    error = capsys.readouterr().err
    assert "Schema does not match revision 0001_baseline:" in error
    assert "unexpected table: stray" in error
    assert "users: unexpected column extra" in error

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


def test_verify_reports_index_and_constraint_drift_without_changes(sqlite_url, capsys):
    url, _path = sqlite_url
    create_all(url)
    engine = make_engine(url)
    try:
        _seed(engine)
        with engine.begin() as connection:
            connection.exec_driver_sql("DROP INDEX ix_share_links_expires_at")
            connection.exec_driver_sql(
                "CREATE INDEX ix_share_links_expires_at "
                "ON share_links (expires_at DESC)"
            )
        _rebuild_sqlite_table(
            engine,
            "users",
            lambda sql: _append_table_constraint(
                _append_table_constraint(
                    sql, "CONSTRAINT ck_users_active CHECK (is_active IN (0, 1))"
                ),
                "CONSTRAINT uq_users_password_hash UNIQUE (password_hash)",
            ),
        )
        _rebuild_sqlite_table(
            engine,
            "datasets",
            lambda sql: sql.replace("ON DELETE cascade", "ON DELETE restrict"),
        )
        before = _counts(engine)
    finally:
        engine.dispose()

    assert migrate.main(["verify", "0001_baseline"]) == 1
    error = capsys.readouterr().err
    assert "Schema does not match revision 0001_baseline:" in error
    assert "users: unexpected check constraint ck_users_active" in error
    assert "users: unexpected unique constraint on ['password_hash']" in error
    assert "share_links: missing index ix_share_links_expires_at" in error
    assert "share_links: unexpected index ix_share_links_expires_at" in error
    assert "desc" in error
    assert (
        "datasets: missing foreign key ['owner_id'] -> users['id'] (ondelete=cascade)"
        in error
    )
    assert (
        "datasets: unexpected foreign key ['owner_id'] -> users['id'] "
        "(ondelete=restrict)" in error
    )

    engine = make_engine(url)
    try:
        assert "alembic_version" not in _tables(engine)
        assert _counts(engine) == before
    finally:
        engine.dispose()


def test_verify_rejects_invalid_revision_without_changes(sqlite_url, capsys):
    url, _path = sqlite_url
    create_all(url)
    engine = make_engine(url)
    try:
        _seed(engine)
        before = _counts(engine)
    finally:
        engine.dispose()

    assert migrate.main(["verify", "does_not_exist"]) == 1
    error = capsys.readouterr().err
    assert "Verification failed: unknown revision 'does_not_exist'." in error

    engine = make_engine(url)
    try:
        assert "alembic_version" not in _tables(engine)
        assert _counts(engine) == before
    finally:
        engine.dispose()


def test_verify_redacts_password_and_never_prints_traceback(monkeypatch, capsys):
    secret = "verify-super-secret-password"
    secret_url = f"postgresql+psycopg2://datalens:{secret}@db.example:notaport/datalens"
    monkeypatch.setenv("DATALENS_DB_URL", secret_url)

    assert migrate.main(["verify", "0001_baseline"]) == 1
    captured = capsys.readouterr()
    combined = captured.out + captured.err
    assert secret not in combined
    assert "Traceback (most recent call last)" not in combined
    assert "Verification failed:" in captured.err
    assert "Database:" in captured.err


def test_verify_read_only_connection_rejects_writes_and_uses_no_writable_path(
    sqlite_url, monkeypatch
):
    url, _path = sqlite_url
    assert migrate.main(["upgrade", "head"]) == 0

    engine = make_engine(url)
    try:
        _seed(engine)
        before = _counts(engine)
    finally:
        engine.dispose()

    read_only_engine = migrate._make_read_only_engine(url)
    try:
        with read_only_engine.connect() as connection:
            assert connection.exec_driver_sql("PRAGMA query_only").scalar() == 1
            with pytest.raises(OperationalError):
                connection.exec_driver_sql(
                    "INSERT INTO secret_values (name, ciphertext) "
                    "VALUES ('ro-probe', 'sealed')"
                )
        with pytest.raises(OperationalError):
            with read_only_engine.begin() as connection:
                connection.exec_driver_sql("CREATE TABLE ro_probe (id INTEGER)")
    finally:
        read_only_engine.dispose()

    def _forbid(*args, **kwargs):
        raise AssertionError("verify used a writable path")

    original_make_engine = migrate.make_engine
    monkeypatch.setattr(migrate, "make_engine", _forbid)
    monkeypatch.setattr(migrate.alembic_command, "stamp", _forbid)
    monkeypatch.setattr(migrate.alembic_command, "upgrade", _forbid)
    monkeypatch.setattr(migrate.alembic_command, "downgrade", _forbid)
    assert migrate.main(["verify", "0001_baseline"]) == 0
    monkeypatch.setattr(migrate, "make_engine", original_make_engine)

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


def test_verify_fails_closed_when_read_only_cannot_be_confirmed(
    sqlite_url, monkeypatch, capsys
):
    url, _path = sqlite_url
    assert migrate.main(["upgrade", "head"]) == 0
    capsys.readouterr()

    engine = make_engine(url)
    try:
        with engine.connect() as connection:
            with pytest.raises(
                RuntimeError,
                match="read-only SQLite connection could not be confirmed",
            ):
                migrate._assert_read_only_connection(connection)
    finally:
        engine.dispose()

    def _reject_read_only(connection):
        raise RuntimeError("read-only SQLite connection could not be confirmed")

    monkeypatch.setattr(migrate, "_assert_read_only_connection", _reject_read_only)
    assert migrate.main(["verify", "0001_baseline"]) == 1
    assert (
        "Verification failed: read-only SQLite connection could not be confirmed"
        in capsys.readouterr().err
    )


def test_verify_fails_closed_when_schema_inspection_raises(
    sqlite_url, monkeypatch, capsys
):
    url, _path = sqlite_url
    assert migrate.main(["upgrade", "head"]) == 0
    capsys.readouterr()

    def _fail_inspection(*args, **kwargs):
        raise RuntimeError("schema inspection failed")

    monkeypatch.setattr(migrate, "schema_differences", _fail_inspection)
    assert migrate.main(["verify", "0001_baseline"]) == 1
    assert "Verification failed: schema inspection failed" in capsys.readouterr().err


def test_verify_compares_named_revision_not_head_and_keeps_revision_row(
    sqlite_url, tmp_path, monkeypatch, capsys
):
    url, _path = sqlite_url
    assert migrate.main(["upgrade", "head"]) == 0
    capsys.readouterr()

    engine = make_engine(url)
    try:
        _seed(engine)
        before = _counts(engine)
    finally:
        engine.dispose()

    config_path = _write_script_config(
        tmp_path, {"0002_add_column.py": ADD_COLUMN_0002}
    )
    monkeypatch.setattr(migrate, "_alembic_config", lambda: Config(str(config_path)))

    assert migrate.main(["verify", "head"]) == 1
    error = capsys.readouterr().err
    assert "Schema does not match revision 0002_add_column:" in error
    assert "users: missing column nickname" in error

    assert migrate.main(["verify", "0001_baseline"]) == 0
    assert "Schema matches revision 0001_baseline." in capsys.readouterr().out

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


def test_verify_fails_closed_when_named_revision_cannot_be_replayed(
    sqlite_url, tmp_path, monkeypatch, capsys
):
    url, _path = sqlite_url
    assert migrate.main(["upgrade", "head"]) == 0
    capsys.readouterr()

    engine = make_engine(url)
    try:
        _seed(engine)
        before = _counts(engine)
    finally:
        engine.dispose()

    config_path = _write_script_config(
        tmp_path, {"0002_execute.py": UNSUPPORTED_0002}
    )
    monkeypatch.setattr(migrate, "_alembic_config", lambda: Config(str(config_path)))

    assert migrate.main(["verify", "head"]) == 1
    error = capsys.readouterr().err
    assert "Verification failed:" in error
    assert "cannot be replayed" in error

    assert migrate.main(["verify", "0001_baseline"]) == 0
    assert "Schema matches revision 0001_baseline." in capsys.readouterr().out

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
