"""F-7 Stage 1: live PostgreSQL 16 migration integration tests.

These tests require ``DATALENS_TEST_POSTGRES_URL`` to point at a PostgreSQL
server with a role that can create and drop databases. Missing configuration
fails the tests; it never silently skips them.

Each test gets its own disposable database named ``datalens_test_<uuid>``.
Cleanup drops only that exact generated database.
"""

from __future__ import annotations

import configparser
import os
import shutil
import subprocess
import sys
import uuid
from pathlib import Path

import psycopg2
import pytest
from alembic import command as alembic_command
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from psycopg2 import sql
from sqlalchemy import inspect, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from app import migrate
from app.database import create_all, make_engine, reset_engine

PROJECT_ROOT = Path(__file__).resolve().parent.parent
EXPECTED_TABLES = {"users", "datasets", "analysis_jobs", "share_links", "secret_values"}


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
            "DATALENS_TEST_POSTGRES_URL is required for PostgreSQL migration "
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
        pytest.fail(f"Cannot connect to PostgreSQL for migration tests: {exc}")
    else:
        connection.close()
    return url


@pytest.fixture
def postgres_url(pg_admin_url, monkeypatch):
    admin_url = make_url(pg_admin_url)
    database_name = f"datalens_test_{uuid.uuid4().hex}"
    assert database_name.startswith("datalens_test_")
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
        reset_engine()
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


def _tables(engine) -> set[str]:
    return set(inspect(engine).get_table_names())


def _counts(engine, tables=EXPECTED_TABLES) -> dict[str, int]:
    with engine.connect() as connection:
        return {
            table: connection.execute(text(f"SELECT COUNT(*) FROM {table}")).scalar_one()
            for table in sorted(tables)
        }


def _seed(engine) -> None:
    with engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO users (id, email, password_hash, is_active) "
                "VALUES ('u1', 'user@example.com', 'hash', true)"
            )
        )
        connection.execute(
            text(
                "INSERT INTO datasets (id, owner_id, name, original_filename, "
                "file_format, storage_uri, row_count, column_count, metadata, "
                "size_bytes) VALUES ('d1', 'u1', 'data', 'data.csv', 'csv', "
                "'datalens://datasets/d1', 10, 2, "
                "'{\"source\": \"test\", \"tags\": [\"a\", \"b\"]}'::jsonb, 100)"
            )
        )
        connection.execute(
            text(
                "INSERT INTO analysis_jobs (id, owner_id, dataset_id, job_type, "
                "status, progress, config, retry_count) VALUES ('j1', 'u1', 'd1', "
                "'analyze', 'created', 0, "
                "'{\"threshold\": 0.5, \"nested\": {\"ok\": true}}'::jsonb, 0)"
            )
        )
        connection.execute(
            text(
                "INSERT INTO share_links (id, token, owner_id, dataset_id, "
                "result_reference, revoke_token_hash, creator_key_hash, "
                "size_bytes, expires_at, access) VALUES ('s1', 'tok-1', 'u1', "
                "'d1', '{\"rows\": 3}'::jsonb, 'revoke', 'creator', 100, "
                "'2030-01-01 00:00:00+00', 'public')"
            )
        )
        connection.execute(
            text(
                "INSERT INTO secret_values (name, ciphertext) "
                "VALUES ('provider-key', 'sealed')"
            )
        )


def _write_script_config(tmp_path, extra_modules: dict[str, str]) -> Path:
    script_dir = tmp_path / "migrations"
    versions = script_dir / "versions"
    versions.mkdir(parents=True, exist_ok=True)
    shutil.copy(
        PROJECT_ROOT / "migrations" / "versions" / "0001_baseline.py",
        versions / "0001_baseline.py",
    )
    shutil.copy(PROJECT_ROOT / "migrations" / "env.py", script_dir / "env.py")
    shutil.copy(
        PROJECT_ROOT / "migrations" / "script.py.mako",
        script_dir / "script.py.mako",
    )
    for filename, source in extra_modules.items():
        (versions / filename).write_text(source)
    config_path = tmp_path / "alembic.ini"
    parser = configparser.ConfigParser(interpolation=None)
    parser.read(PROJECT_ROOT / "alembic.ini")
    parser.set("alembic", "script_location", str(script_dir))
    parser.set("alembic", "prepend_sys_path", str(PROJECT_ROOT))
    with config_path.open("w") as handle:
        parser.write(handle)
    return config_path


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


FAIL_DDL_0002 = (
    "revision = '0002_fail_ddl'\n"
    "down_revision = '0001_baseline'\n"
    "branch_labels = None\n"
    "depends_on = None\n"
    "from alembic import op\n"
    "import sqlalchemy as sa\n"
    "def upgrade():\n"
    "    op.create_table('rollback_probe', "
    "sa.Column('id', sa.Integer(), primary_key=True))\n"
    "    op.add_column('users', "
    "sa.Column('should_rollback', sa.String(length=10), nullable=True))\n"
    "    raise RuntimeError('simulated migration failure after DDL')\n"
    "def downgrade():\n"
    "    pass\n"
)


def test_postgresql_fresh_upgrade_creates_exact_schema(postgres_url, capsys):
    assert migrate.main(["upgrade", "head"]) == 0
    captured = capsys.readouterr()
    password = make_url(postgres_url).password
    assert password and password not in captured.out + captured.err
    assert "***" in captured.err
    assert "0001_baseline" in captured.err

    engine = make_engine(postgres_url)
    try:
        assert _tables(engine) == EXPECTED_TABLES | {"alembic_version"}
        with engine.connect() as connection:
            assert (
                connection.execute(
                    text("SELECT version_num FROM alembic_version")
                ).scalar_one()
                == "0001_baseline"
            )
            server_version_num = int(
                connection.execute(text("SHOW server_version_num")).scalar_one()
            )
        assert server_version_num // 10000 == 16
        assert migrate.schema_differences(engine) == []
    finally:
        engine.dispose()


def test_postgresql_current_history_and_check(postgres_url, capsys):
    assert migrate.main(["current"]) == 0
    assert "No revision" in capsys.readouterr().out

    assert migrate.main(["history"]) == 0
    assert "0001_baseline" in capsys.readouterr().out

    assert migrate.main(["upgrade", "head"]) == 0
    capsys.readouterr()

    assert migrate.main(["current"]) == 0
    assert "0001_baseline (head)" in capsys.readouterr().out

    assert migrate.main(["check"]) == 0
    assert "Schema matches revision 0001_baseline" in capsys.readouterr().out


def test_postgresql_repeated_upgrade_is_idempotent_and_keeps_data(
    postgres_url, capsys
):
    assert migrate.main(["upgrade", "head"]) == 0

    engine = make_engine(postgres_url)
    try:
        _seed(engine)
        before = _counts(engine)
    finally:
        engine.dispose()

    assert migrate.main(["upgrade", "head"]) == 0

    engine = make_engine(postgres_url)
    try:
        assert _counts(engine) == before
        with engine.connect() as connection:
            assert (
                connection.execute(
                    text("SELECT version_num FROM alembic_version")
                ).scalar_one()
                == "0001_baseline"
            )
        assert migrate.schema_differences(engine) == []
    finally:
        engine.dispose()


def test_postgresql_jsonb_columns_and_operations(postgres_url):
    assert migrate.main(["upgrade", "head"]) == 0
    engine = make_engine(postgres_url)
    try:
        with engine.connect() as connection:
            jsonb_columns = [
                tuple(row)
                for row in connection.execute(
                    text(
                        "SELECT table_name, column_name "
                        "FROM information_schema.columns "
                        "WHERE table_schema = 'public' AND data_type = 'jsonb' "
                        "ORDER BY table_name, column_name"
                    )
                ).fetchall()
            ]
        assert jsonb_columns == [
            ("analysis_jobs", "config"),
            ("analysis_jobs", "error_info"),
            ("analysis_jobs", "result_reference"),
            ("datasets", "metadata"),
            ("share_links", "result_reference"),
        ]

        _seed(engine)
        with engine.begin() as connection:
            connection.execute(
                text(
                    "UPDATE datasets "
                    "SET metadata = jsonb_set(metadata, '{nested}', "
                    "'{\"ok\": true}'::jsonb) WHERE id = 'd1'"
                )
            )
            connection.execute(
                text(
                    "UPDATE analysis_jobs "
                    "SET config = jsonb_set(config, '{threshold}', '0.75'::jsonb) "
                    "WHERE id = 'j1'"
                )
            )
        with engine.connect() as connection:
            assert (
                connection.execute(
                    text("SELECT metadata->>'source' FROM datasets WHERE id = 'd1'")
                ).scalar_one()
                == "test"
            )
            assert (
                connection.execute(
                    text(
                        "SELECT metadata->'nested'->>'ok' "
                        "FROM datasets WHERE id = 'd1'"
                    )
                ).scalar_one()
                == "true"
            )
            assert (
                connection.execute(
                    text(
                        "SELECT jsonb_array_length(metadata->'tags') "
                        "FROM datasets WHERE id = 'd1'"
                    )
                ).scalar_one()
                == 2
            )
            assert (
                connection.execute(
                    text(
                        "SELECT config->>'threshold' "
                        "FROM analysis_jobs WHERE id = 'j1'"
                    )
                ).scalar_one()
                == "0.75"
            )
            assert (
                connection.execute(
                    text(
                        "SELECT result_reference->>'rows' "
                        "FROM share_links WHERE id = 's1'"
                    )
                ).scalar_one()
                == "3"
            )
    finally:
        engine.dispose()


def test_postgresql_index_reflection_semantics(postgres_url):
    assert migrate.main(["upgrade", "head"]) == 0
    engine = make_engine(postgres_url)
    try:
        with engine.begin() as connection:
            connection.exec_driver_sql(
                'CREATE INDEX ix_pg_desc_last ON users '
                '(email COLLATE "C" DESC NULLS LAST) '
                "INCLUDE (is_active) WITH (fillfactor = 70) WHERE is_active"
            )
            connection.exec_driver_sql(
                "CREATE INDEX ix_pg_opclass ON users (email text_pattern_ops)"
            )
            connection.exec_driver_sql(
                "CREATE INDEX ix_pg_asc_first ON users (email ASC NULLS FIRST)"
            )

        with engine.connect() as connection:
            inspector = inspect(connection)
            column_collations, index_collations = (
                migrate._postgresql_catalog_collations(connection, "users")
            )
            signatures, uninspectable = migrate._reflected_indexes(
                connection,
                inspector,
                "users",
                "postgresql",
                index_collations=index_collations,
            )
        assert uninspectable == []
        by_name = {signature[0]: signature for signature in signatures}

        desc_signature = by_name["ix_pg_desc_last"]
        assert desc_signature[1] == (("email", "desc", "nulls_last", "c"),)
        assert desc_signature[3] is False
        desc_options = dict(desc_signature[4])
        assert "postgresql_where" in desc_options
        assert "is_active" in desc_options["postgresql_where"]
        assert desc_options["postgresql_include"] == ("is_active",)
        assert desc_options["postgresql_with"] == (("fillfactor", "70"),)

        opclass_signature = by_name["ix_pg_opclass"]
        assert opclass_signature[1] == (
            ("email", "asc", "nulls_last", column_collations["email"]),
        )
        assert dict(opclass_signature[4])["postgresql_ops"] == (
            ("email", "text_pattern_ops"),
        )

        asc_signature = by_name["ix_pg_asc_first"]
        assert asc_signature[1] == (
            ("email", "asc", "nulls_first", column_collations["email"]),
        )

        differences = migrate.schema_differences(engine)
        assert any(
            "users: unexpected index ix_pg_desc_last" in difference
            for difference in differences
        )

        with engine.begin() as connection:
            connection.exec_driver_sql("DROP INDEX ix_pg_desc_last")
            connection.exec_driver_sql("DROP INDEX ix_pg_opclass")
            connection.exec_driver_sql("DROP INDEX ix_pg_asc_first")
        assert migrate.schema_differences(engine) == []
    finally:
        engine.dispose()


def test_postgresql_foreign_keys_and_delete_actions(postgres_url):
    assert migrate.main(["upgrade", "head"]) == 0
    engine = make_engine(postgres_url)
    try:
        _seed(engine)

        with pytest.raises(IntegrityError):
            with engine.begin() as connection:
                connection.execute(
                    text(
                        "INSERT INTO datasets (id, owner_id, name, "
                        "original_filename, file_format, storage_uri, "
                        "row_count, column_count, size_bytes) VALUES "
                        "('d-bad', 'missing', 'n', 'f', 'csv', 'u', 0, 0, 0)"
                    )
                )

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

        with engine.begin() as connection:
            connection.execute(text("DELETE FROM users WHERE id = 'u1'"))
        with engine.connect() as connection:
            assert (
                connection.execute(text("SELECT COUNT(*) FROM datasets")).scalar_one()
                == 0
            )
            assert (
                connection.execute(
                    text("SELECT COUNT(*) FROM analysis_jobs")
                ).scalar_one()
                == 0
            )
            assert (
                connection.execute(
                    text("SELECT owner_id FROM share_links WHERE id = 's1'")
                ).scalar_one()
                is None
            )
            assert (
                connection.execute(
                    text("SELECT COUNT(*) FROM secret_values")
                ).scalar_one()
                == 1
            )
    finally:
        engine.dispose()


def test_postgresql_verified_stamp_accepts_matching_schema_and_preserves_data(
    postgres_url, capsys
):
    create_all(postgres_url)
    engine = make_engine(postgres_url)
    try:
        _seed(engine)
        before = _counts(engine)
    finally:
        engine.dispose()

    assert migrate.main(["stamp", "0001_baseline"]) == 0
    assert "Verified existing schema" in capsys.readouterr().out

    engine = make_engine(postgres_url)
    try:
        assert _counts(engine) == before
        with engine.connect() as connection:
            assert (
                connection.execute(
                    text("SELECT version_num FROM alembic_version")
                ).scalar_one()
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


def test_postgresql_explicit_adoption_preserves_rows_and_is_repeatable(
    postgres_url, monkeypatch, capsys
):
    monkeypatch.delenv(migrate.ADOPT_REVISION_ENV, raising=False)
    create_all(postgres_url)
    engine = make_engine(postgres_url)
    try:
        _seed(engine)
        before = _counts(engine)
    finally:
        engine.dispose()

    assert migrate.main(["adopt", "0001_baseline"]) == 0
    output = capsys.readouterr().out
    assert "Verified existing schema" in output
    assert "0001_baseline" in output

    engine = make_engine(postgres_url)
    try:
        assert _counts(engine) == before
        with engine.connect() as connection:
            assert (
                connection.execute(
                    text("SELECT version_num FROM alembic_version")
                ).scalar_one()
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
    capsys.readouterr()

    assert migrate.main(["adopt", "0001_baseline"]) == 1
    assert "Refusing to adopt" in capsys.readouterr().err
    assert migrate.main(["upgrade", "head"]) == 0
    engine = make_engine(postgres_url)
    try:
        assert _counts(engine) == before
    finally:
        engine.dispose()


def test_postgresql_existing_unversioned_requires_explicit_adoption(
    postgres_url, monkeypatch, capsys
):
    monkeypatch.delenv(migrate.ADOPT_REVISION_ENV, raising=False)
    create_all(postgres_url)
    engine = make_engine(postgres_url)
    try:
        _seed(engine)
        before = _counts(engine)
    finally:
        engine.dispose()

    assert migrate.main(["upgrade", "head"]) == 1
    error = capsys.readouterr().err
    assert "Refusing to upgrade an existing database" in error
    assert migrate.ADOPT_REVISION_ENV in error
    engine = make_engine(postgres_url)
    try:
        assert "alembic_version" not in _tables(engine)
        assert _counts(engine) == before
    finally:
        engine.dispose()

    monkeypatch.setenv(migrate.ADOPT_REVISION_ENV, "0001_baseline")
    assert migrate.main(["upgrade", "head"]) == 0
    captured = capsys.readouterr()
    assert "Verified existing schema" in captured.out
    assert "Database upgraded to 0001_baseline." in captured.err
    engine = make_engine(postgres_url)
    try:
        assert _counts(engine) == before
        with engine.connect() as connection:
            assert (
                connection.execute(
                    text("SELECT version_num FROM alembic_version")
                ).scalar_one()
                == "0001_baseline"
            )
    finally:
        engine.dispose()
    assert migrate.main(["upgrade", "head"]) == 0


@pytest.mark.parametrize("legacy", ["691d48f", "79ecdf3"])
def test_postgresql_legacy_schema_is_refused_and_preserves_data(
    postgres_url, monkeypatch, capsys, legacy
):
    monkeypatch.delenv(migrate.ADOPT_REVISION_ENV, raising=False)
    create_all(postgres_url)
    engine = make_engine(postgres_url)
    try:
        _seed(engine)
        with engine.begin() as connection:
            connection.exec_driver_sql("DROP TABLE secret_values")
            if legacy == "79ecdf3":
                connection.exec_driver_sql("DROP INDEX ix_share_links_creator_key_hash")
                connection.exec_driver_sql("DROP INDEX ix_share_links_expires_at")
                connection.exec_driver_sql(
                    "ALTER TABLE share_links DROP COLUMN creator_key_hash"
                )
                connection.exec_driver_sql(
                    "ALTER TABLE share_links DROP COLUMN size_bytes"
                )
        before = _counts(engine, EXPECTED_TABLES - {"secret_values"})
    finally:
        engine.dispose()

    assert migrate.main(["adopt", "0001_baseline"]) == 1
    error = capsys.readouterr().err
    assert "Refusing to adopt" in error
    assert "missing table: secret_values" in error
    if legacy == "79ecdf3":
        assert "share_links: missing column creator_key_hash" in error
        assert "share_links: missing column size_bytes" in error
        assert "missing index ix_share_links_expires_at" in error
        assert "missing index ix_share_links_creator_key_hash" in error
        assert "users: missing column is_active" not in error

    engine = make_engine(postgres_url)
    try:
        assert "alembic_version" not in _tables(engine)
        assert _counts(engine, EXPECTED_TABLES - {"secret_values"}) == before
    finally:
        engine.dispose()


def test_postgresql_adoption_at_named_baseline_with_later_revision(
    postgres_url, tmp_path, monkeypatch, capsys
):
    monkeypatch.delenv(migrate.ADOPT_REVISION_ENV, raising=False)
    create_all(postgres_url)
    engine = make_engine(postgres_url)
    try:
        _seed(engine)
        before = _counts(engine)
    finally:
        engine.dispose()

    config_path = _write_script_config(
        tmp_path, {"0002_add_column.py": ADD_COLUMN_0002}
    )
    monkeypatch.setattr(
        migrate, "_alembic_config", lambda: Config(str(config_path))
    )

    assert migrate.main(["adopt", "head"]) == 1
    error = capsys.readouterr().err
    assert "Refusing to adopt" in error
    assert "users: missing column nickname" in error
    engine = make_engine(postgres_url)
    try:
        assert "alembic_version" not in _tables(engine)
    finally:
        engine.dispose()

    assert migrate.main(["adopt", "0001_baseline"]) == 0
    capsys.readouterr()
    assert migrate.main(["upgrade", "head"]) == 0
    engine = make_engine(postgres_url)
    try:
        assert _counts(engine) == before
        columns = {column["name"] for column in inspect(engine).get_columns("users")}
        assert "nickname" in columns
        with engine.connect() as connection:
            assert (
                connection.execute(
                    text("SELECT version_num FROM alembic_version")
                ).scalar_one()
                == "0002_add_column"
            )
    finally:
        engine.dispose()


def test_postgresql_stamp_refuses_drifted_schema_and_preserves_data(
    postgres_url, capsys
):
    create_all(postgres_url)
    engine = make_engine(postgres_url)
    try:
        _seed(engine)
        before = _counts(engine)
        with engine.begin() as connection:
            connection.exec_driver_sql("DROP INDEX ix_share_links_expires_at")
            connection.exec_driver_sql(
                "CREATE INDEX ix_share_links_expires_at "
                "ON share_links (expires_at DESC)"
            )
    finally:
        engine.dispose()

    assert migrate.main(["stamp", "0001_baseline"]) == 1
    error = capsys.readouterr().err
    assert "Refusing to stamp" in error
    assert "missing index ix_share_links_expires_at" in error
    assert "unexpected index ix_share_links_expires_at" in error
    assert "desc nulls_first collate none" in error

    engine = make_engine(postgres_url)
    try:
        assert "alembic_version" not in _tables(engine)
        assert _counts(engine) == before
    finally:
        engine.dispose()


def test_postgresql_failing_migration_rolls_back_ddl_and_preserves_data(
    postgres_url, tmp_path, monkeypatch, capsys
):
    assert migrate.main(["upgrade", "head"]) == 0
    capsys.readouterr()

    engine = make_engine(postgres_url)
    try:
        _seed(engine)
        before = _counts(engine)
        assert migrate.schema_differences(engine) == []
    finally:
        engine.dispose()

    config_path = _write_script_config(tmp_path, {"0002_fail_ddl.py": FAIL_DDL_0002})
    monkeypatch.setattr(
        migrate, "_alembic_config", lambda: Config(str(config_path))
    )

    assert migrate.main(["upgrade", "head"]) == 1
    error = capsys.readouterr().err
    assert "simulated migration failure after DDL" in error

    engine = make_engine(postgres_url)
    try:
        with engine.connect() as connection:
            revision = MigrationContext.configure(connection).get_current_revision()
        assert revision == "0001_baseline"
        assert "rollback_probe" not in _tables(engine)
        assert "should_rollback" not in {
            column["name"] for column in inspect(engine).get_columns("users")
        }
        assert _counts(engine) == before
        assert migrate.schema_differences(engine) == []
    finally:
        engine.dispose()


def test_postgresql_password_redaction(postgres_url):
    secret = f"pg-redaction-secret-{uuid.uuid4().hex}"
    bad_credentials_url = (
        make_url(postgres_url).set(password=secret).render_as_string(hide_password=False)
    )
    urls = {
        "malformed": (
            f"postgresql+psycopg2://datalens:{secret}@db.example:notaport/datalens"
        ),
        "unreachable": (
            f"postgresql+psycopg2://datalens:{secret}@127.0.0.1:1/"
            "datalens?connect_timeout=1"
        ),
        "bad_credentials": bad_credentials_url,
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
                timeout=60,
            )
            combined = result.stdout + result.stderr
            assert result.returncode != 0, (kind, args, combined)
            assert secret not in combined, (kind, args, combined)
            assert "Traceback (most recent call last)" not in combined, (
                kind,
                args,
                combined,
            )
            assert expected_prefix in combined, (kind, args, combined)
            assert "Database:" in combined, (kind, args, combined)


def test_postgresql_verify_matches_baseline_without_changing_data_or_revision(
    postgres_url, capsys
):
    assert migrate.main(["upgrade", "head"]) == 0
    capsys.readouterr()

    engine = make_engine(postgres_url)
    try:
        _seed(engine)
        before = _counts(engine)
    finally:
        engine.dispose()

    assert migrate.main(["verify", "0001_baseline"]) == 0
    captured = capsys.readouterr()
    password = make_url(postgres_url).password
    assert password and password not in captured.out + captured.err
    assert "Schema matches revision 0001_baseline." in captured.out
    assert "Database:" in captured.err

    engine = make_engine(postgres_url)
    try:
        assert _counts(engine) == before
        with engine.connect() as connection:
            assert (
                connection.execute(
                    text("SELECT version_num FROM alembic_version")
                ).scalar_one()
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


def test_postgresql_verify_matches_unversioned_database_without_stamping(
    postgres_url, capsys
):
    create_all(postgres_url)
    engine = make_engine(postgres_url)
    try:
        _seed(engine)
        before = _counts(engine)
    finally:
        engine.dispose()

    assert migrate.main(["verify", "0001_baseline"]) == 0
    assert "Schema matches revision 0001_baseline." in capsys.readouterr().out

    engine = make_engine(postgres_url)
    try:
        assert "alembic_version" not in _tables(engine)
        assert _counts(engine) == before
    finally:
        engine.dispose()


def test_postgresql_verify_detects_index_direction_collation_and_predicate_drift(
    postgres_url, capsys
):
    assert migrate.main(["upgrade", "head"]) == 0
    capsys.readouterr()

    engine = make_engine(postgres_url)
    try:
        _seed(engine)
        before = _counts(engine)
        with engine.begin() as connection:
            connection.exec_driver_sql("DROP INDEX ix_share_links_expires_at")
            connection.exec_driver_sql(
                "CREATE INDEX ix_share_links_expires_at "
                "ON share_links (expires_at DESC)"
            )
            connection.exec_driver_sql("DROP INDEX ix_users_email")
            connection.exec_driver_sql(
                'CREATE UNIQUE INDEX ix_users_email ON users '
                '(email COLLATE "C") WHERE id IS NOT NULL'
            )
    finally:
        engine.dispose()

    assert migrate.main(["verify", "0001_baseline"]) == 1
    error = capsys.readouterr().err
    assert "Schema does not match revision 0001_baseline:" in error
    assert "share_links: missing index ix_share_links_expires_at" in error
    assert "share_links: unexpected index ix_share_links_expires_at" in error
    assert "desc nulls_first" in error
    assert "users: missing index ix_users_email" in error
    assert "users: unexpected index ix_users_email" in error
    assert "collate c" in error
    assert "postgresql_where" in error

    engine = make_engine(postgres_url)
    try:
        assert _counts(engine) == before
        with engine.connect() as connection:
            assert (
                connection.execute(
                    text("SELECT version_num FROM alembic_version")
                ).scalar_one()
                == "0001_baseline"
            )
    finally:
        engine.dispose()


def test_postgresql_verify_detects_foreign_key_and_check_constraint_drift(
    postgres_url, capsys
):
    assert migrate.main(["upgrade", "head"]) == 0
    capsys.readouterr()

    engine = make_engine(postgres_url)
    try:
        _seed(engine)
        before = _counts(engine)
        with engine.begin() as connection:
            fk_name = connection.execute(
                text(
                    "SELECT conname FROM pg_constraint "
                    "WHERE conrelid = 'datasets'::regclass AND contype = 'f'"
                )
            ).scalar_one()
            quoted = fk_name.replace('"', '""')
            connection.exec_driver_sql(
                f'ALTER TABLE datasets DROP CONSTRAINT "{quoted}"'
            )
            connection.exec_driver_sql(
                "ALTER TABLE users ADD CONSTRAINT ck_users_active "
                "CHECK (is_active IN (true, false))"
            )
    finally:
        engine.dispose()

    assert migrate.main(["verify", "0001_baseline"]) == 1
    error = capsys.readouterr().err
    assert "Schema does not match revision 0001_baseline:" in error
    assert (
        "datasets: missing foreign key ['owner_id'] -> users['id'] "
        "(ondelete=cascade)" in error
    )
    assert "users: unexpected check constraint ck_users_active" in error

    engine = make_engine(postgres_url)
    try:
        assert _counts(engine) == before
        with engine.connect() as connection:
            assert (
                connection.execute(
                    text("SELECT version_num FROM alembic_version")
                ).scalar_one()
                == "0001_baseline"
            )
    finally:
        engine.dispose()


def test_postgresql_verify_rejects_missing_and_unexpected_objects_and_preserves_data(
    postgres_url, capsys
):
    assert migrate.main(["upgrade", "head"]) == 0
    capsys.readouterr()

    engine = make_engine(postgres_url)
    try:
        _seed(engine)
        with engine.begin() as connection:
            connection.exec_driver_sql("CREATE TABLE stray (id INTEGER PRIMARY KEY)")
            connection.exec_driver_sql("ALTER TABLE users ADD COLUMN extra TEXT")
    finally:
        engine.dispose()

    assert migrate.main(["verify", "0001_baseline"]) == 1
    error = capsys.readouterr().err
    assert "unexpected table: stray" in error
    assert "users: unexpected column extra" in error

    engine = make_engine(postgres_url)
    try:
        with engine.begin() as connection:
            connection.exec_driver_sql("DROP TABLE stray")
            connection.exec_driver_sql("ALTER TABLE users DROP COLUMN extra")
            connection.exec_driver_sql("DROP TABLE secret_values")
        before = _counts(engine, EXPECTED_TABLES - {"secret_values"})
    finally:
        engine.dispose()

    assert migrate.main(["verify", "0001_baseline"]) == 1
    error = capsys.readouterr().err
    assert "missing table: secret_values" in error

    engine = make_engine(postgres_url)
    try:
        assert _counts(engine, EXPECTED_TABLES - {"secret_values"}) == before
        with engine.connect() as connection:
            assert (
                connection.execute(
                    text("SELECT version_num FROM alembic_version")
                ).scalar_one()
                == "0001_baseline"
            )
    finally:
        engine.dispose()


def test_postgresql_verify_rejects_invalid_and_unreplayable_revisions(
    postgres_url, tmp_path, monkeypatch, capsys
):
    assert migrate.main(["upgrade", "head"]) == 0
    capsys.readouterr()

    engine = make_engine(postgres_url)
    try:
        _seed(engine)
        before = _counts(engine)
    finally:
        engine.dispose()

    assert migrate.main(["verify", "does_not_exist"]) == 1
    assert (
        "Verification failed: unknown revision 'does_not_exist'."
        in capsys.readouterr().err
    )

    config_path = _write_script_config(
        tmp_path, {"0002_execute.py": UNSUPPORTED_0002}
    )
    monkeypatch.setattr(
        migrate, "_alembic_config", lambda: Config(str(config_path))
    )
    assert migrate.main(["verify", "head"]) == 1
    error = capsys.readouterr().err
    assert "Verification failed:" in error
    assert "cannot be replayed" in error

    assert migrate.main(["verify", "0001_baseline"]) == 0
    capsys.readouterr()

    engine = make_engine(postgres_url)
    try:
        assert _counts(engine) == before
        with engine.connect() as connection:
            assert (
                connection.execute(
                    text("SELECT version_num FROM alembic_version")
                ).scalar_one()
                == "0001_baseline"
            )
    finally:
        engine.dispose()


def test_postgresql_verify_compares_named_revision_not_head(
    postgres_url, tmp_path, monkeypatch, capsys
):
    assert migrate.main(["upgrade", "head"]) == 0
    capsys.readouterr()

    engine = make_engine(postgres_url)
    try:
        _seed(engine)
        before = _counts(engine)
    finally:
        engine.dispose()

    config_path = _write_script_config(
        tmp_path, {"0002_add_column.py": ADD_COLUMN_0002}
    )
    monkeypatch.setattr(
        migrate, "_alembic_config", lambda: Config(str(config_path))
    )

    assert migrate.main(["verify", "head"]) == 1
    error = capsys.readouterr().err
    assert "Schema does not match revision 0002_add_column:" in error
    assert "users: missing column nickname" in error

    assert migrate.main(["verify", "0001_baseline"]) == 0
    assert "Schema matches revision 0001_baseline." in capsys.readouterr().out

    engine = make_engine(postgres_url)
    try:
        assert _counts(engine) == before
        with engine.connect() as connection:
            assert (
                connection.execute(
                    text("SELECT version_num FROM alembic_version")
                ).scalar_one()
                == "0001_baseline"
            )
    finally:
        engine.dispose()


def test_postgresql_verify_read_only_engine_rejects_writes(postgres_url):
    assert migrate.main(["upgrade", "head"]) == 0

    engine = make_engine(postgres_url)
    try:
        _seed(engine)
        before = _counts(engine)
    finally:
        engine.dispose()

    read_only_engine = migrate._make_read_only_engine(postgres_url)
    try:
        with read_only_engine.connect() as connection:
            assert connection.exec_driver_sql("SHOW transaction_read_only").scalar() == "on"
            assert (
                connection.exec_driver_sql("SHOW default_transaction_read_only").scalar()
                == "on"
            )
        for statement in [
            "INSERT INTO secret_values (name, ciphertext) VALUES ('ro-probe', 'x')",
            "UPDATE users SET is_active = false",
            "CREATE TABLE ro_probe (id INTEGER PRIMARY KEY)",
        ]:
            with read_only_engine.connect() as connection:
                with pytest.raises(SQLAlchemyError) as exc:
                    connection.exec_driver_sql(statement)
                assert "read-only transaction" in str(exc.value).lower()
    finally:
        read_only_engine.dispose()

    engine = make_engine(postgres_url)
    try:
        assert _counts(engine) == before
        with engine.connect() as connection:
            assert (
                connection.execute(
                    text("SELECT version_num FROM alembic_version")
                ).scalar_one()
                == "0001_baseline"
            )
    finally:
        engine.dispose()


def test_postgresql_verify_fails_closed_when_read_only_is_not_confirmed(
    postgres_url, monkeypatch, capsys
):
    assert migrate.main(["upgrade", "head"]) == 0
    capsys.readouterr()

    engine = make_engine(postgres_url)
    try:
        with engine.connect() as connection:
            assert (
                str(
                    connection.exec_driver_sql("SHOW transaction_read_only").scalar()
                ).lower()
                == "off"
            )
            with pytest.raises(
                RuntimeError,
                match="read-only PostgreSQL transaction could not be confirmed",
            ):
                migrate._assert_read_only_connection(connection)
    finally:
        engine.dispose()

    def _reject_read_only(connection):
        raise RuntimeError(
            "read-only PostgreSQL transaction could not be confirmed"
        )

    monkeypatch.setattr(migrate, "_assert_read_only_connection", _reject_read_only)
    assert migrate.main(["verify", "0001_baseline"]) == 1
    assert (
        "Verification failed: read-only PostgreSQL transaction could not be confirmed"
        in capsys.readouterr().err
    )


def test_postgresql_downgrade_drops_all_model_tables(postgres_url):
    assert migrate.main(["upgrade", "head"]) == 0
    alembic_command.downgrade(migrate._alembic_config(), "base")

    engine = make_engine(postgres_url)
    try:
        assert _tables(engine) == {"alembic_version"}
        with engine.connect() as connection:
            count = connection.execute(
                text("SELECT COUNT(*) FROM alembic_version")
            ).scalar_one()
        assert count == 0
    finally:
        engine.dispose()
