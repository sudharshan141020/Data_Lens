"""Versioned database migration entry point.

``python -m app.migrate`` is the stable CLI. It runs Alembic with the root
``alembic.ini`` and the scripts under ``migrations/``. The database URL comes
from ``app.database.db_url()``; no credential is stored in ``alembic.ini`` and
only the redacted URL and redacted error text are printed.

Commands::

    python -m app.migrate upgrade [revision]   apply migrations (default: head)
    python -m app.migrate current              show the current revision
    python -m app.migrate history              list revisions
    python -m app.migrate check                verify revision and schema at head
    python -m app.migrate stamp <revision>     mark a verified existing schema

Safety rules:

- A fresh empty database can run ``upgrade head``.
- An existing database with no ``alembic_version`` table is never upgraded or
  stamped automatically.
- ``stamp`` first compares the live schema with the SQLAlchemy models and
  refuses any mismatch: missing or extra tables, columns, type, nullability,
  default, primary key, index, unique rule or foreign key (including its
  delete action). Nothing is created, dropped or rewritten by ``stamp``.
- ``stamp`` accepts only the current head revision, because the live schema is
  compared with the models that describe that revision.
- Migrations are never run automatically from API or Celery startup.
- ``create_all`` in ``app.database`` is kept for existing test fixtures.
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

from alembic import command as alembic_command
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import UniqueConstraint, inspect
from sqlalchemy.engine import Engine, make_url
from sqlalchemy.schema import DefaultClause

import app.models  # noqa: F401 - register the five tables on Base.metadata
from app.database import Base, db_url, make_engine, redacted_db_url

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
_MANAGED_TABLE = "alembic_version"
_IGNORED_TABLES = {_MANAGED_TABLE, "sqlite_sequence"}


def _alembic_config() -> Config:
    """The root Alembic config. Its script_location is next to the ini file."""
    # Pass the current sys.stdout so command output follows normal CLI redirection
    # (and test capture). Config's default binds stdout at import time.
    return Config(str(_PROJECT_ROOT / "alembic.ini"), stdout=sys.stdout)


def _redact_message(message: str) -> str:
    """Remove the database URL password from an error message before printing."""
    try:
        url = db_url()
        message = message.replace(url, redacted_db_url())
        password = make_url(url).password
        if password:
            message = message.replace(password, "***")
    except Exception:  # noqa: BLE001 - redaction must not raise on a bad URL
        pass
    return message


def _head_revision(config: Config) -> str | None:
    return ScriptDirectory.from_config(config).get_current_head()


def _user_tables(table_names: set[str]) -> set[str]:
    return table_names - _IGNORED_TABLES


def _type_name(type_, dialect) -> str:
    try:
        compiled = type_.compile(dialect=dialect)
    except Exception:  # noqa: BLE001 - fall back to string form of odd types
        compiled = str(type_)
    return re.sub(r"\s+", "", compiled.lower())


def _default_to_text(default, dialect) -> str | None:
    if default is None:
        return None
    arg = default.arg if isinstance(default, DefaultClause) else default
    if isinstance(arg, str):
        # A plain string server default is rendered as a quoted SQL literal,
        # e.g. DefaultClause('created') -> 'created'.
        return "'" + arg.replace("'", "''") + "'"
    if hasattr(arg, "compile"):
        try:
            return str(arg.compile(dialect=dialect, compile_kwargs={"literal_binds": True}))
        except Exception:  # noqa: BLE001 - reflected defaults are plain strings
            pass
    return str(arg)


def _canonical_default(value) -> str | None:
    """Reduce a server default to a form comparable across dialects.

    SQLite reports ``CURRENT_TIMESTAMP`` and ``1``; PostgreSQL reports
    ``now()`` and ``true`` and may append a type cast to text defaults.
    """
    if value is None:
        return None
    text = str(value).strip().lower()
    if not text or text == "none":
        return None
    # Drop a PostgreSQL cast such as 'created'::character varying.
    text = re.sub(r"::[a-z0-9_ ]+", "", text).strip()
    text = re.sub(r"\s+", " ", text)
    if text.startswith("(") and text.endswith(")"):
        text = text[1:-1].strip()
    if text.endswith("()"):
        text = text[:-2]
    if text in {"current_timestamp", "now"}:
        return "now"
    if text in {"true", "1", "'t'"}:
        return "true"
    if text in {"false", "0", "'f'"}:
        return "false"
    return text


def schema_differences(engine: Engine) -> list[str]:
    """Compare the live database schema with ``Base.metadata``.

    Returns a sorted list of human-readable differences; an empty list means
    the schema matches the five model tables exactly. The Alembic version table
    is ignored. Constraint and index names are compared for indexes; foreign
    keys and unique rules are compared by shape so SQLite's reflection (which
    may omit constraint names) is reliable.
    """
    dialect = engine.dialect
    differences: list[str] = []

    with engine.connect() as connection:
        inspector = inspect(connection)
        actual_tables = set(inspector.get_table_names()) - _IGNORED_TABLES
        expected_tables = dict(Base.metadata.tables)

        for name in sorted(set(expected_tables) - actual_tables):
            differences.append(f"missing table: {name}")
        for name in sorted(actual_tables - set(expected_tables)):
            differences.append(f"unexpected table: {name}")

        for table_name in sorted(set(expected_tables) & actual_tables):
            table = expected_tables[table_name]

            expected_columns = {column.name: column for column in table.columns}
            actual_columns = {
                column["name"]: column
                for column in inspector.get_columns(table_name)
            }
            for name in sorted(set(expected_columns) - set(actual_columns)):
                differences.append(f"{table_name}: missing column {name}")
            for name in sorted(set(actual_columns) - set(expected_columns)):
                differences.append(f"{table_name}: unexpected column {name}")

            for name in sorted(set(expected_columns) & set(actual_columns)):
                expected = expected_columns[name]
                actual = actual_columns[name]
                if bool(expected.nullable) != bool(actual.get("nullable", True)):
                    differences.append(
                        f"{table_name}.{name}: nullable is {bool(actual.get('nullable', True))}, "
                        f"expected {bool(expected.nullable)}"
                    )
                expected_type = _type_name(expected.type, dialect)
                actual_type = _type_name(actual["type"], dialect)
                if expected_type != actual_type:
                    differences.append(
                        f"{table_name}.{name}: type is {actual_type}, expected {expected_type}"
                    )
                expected_default = _canonical_default(
                    _default_to_text(expected.server_default, dialect)
                )
                actual_default = _canonical_default(actual.get("default"))
                if expected_default != actual_default:
                    differences.append(
                        f"{table_name}.{name}: default is {actual_default!r}, "
                        f"expected {expected_default!r}"
                    )

            expected_pk = sorted(column.name for column in table.primary_key.columns)
            pk_info = inspector.get_pk_constraint(table_name) or {}
            actual_pk = sorted(pk_info.get("constrained_columns") or [])
            if expected_pk != actual_pk:
                differences.append(
                    f"{table_name}: primary key is {actual_pk}, expected {expected_pk}"
                )

            expected_indexes = {
                (
                    index.name,
                    tuple(column.name for column in index.columns),
                    bool(index.unique),
                )
                for index in table.indexes
            }
            actual_indexes = set()
            for index in inspector.get_indexes(table_name):
                column_names = tuple(index.get("column_names") or ())
                if any(column is None for column in column_names):
                    continue
                actual_indexes.add(
                    (index.get("name"), column_names, bool(index.get("unique")))
                )
            for name, columns, unique in sorted(expected_indexes - actual_indexes):
                differences.append(
                    f"{table_name}: missing index {name} on {list(columns)} "
                    f"(unique={unique})"
                )
            for name, columns, unique in sorted(actual_indexes - expected_indexes):
                differences.append(
                    f"{table_name}: unexpected index {name} on {list(columns)} "
                    f"(unique={unique})"
                )

            expected_unique = {
                tuple(sorted(column.name for column in constraint.columns))
                for constraint in table.constraints
                if isinstance(constraint, UniqueConstraint)
            }
            actual_unique = {
                tuple(sorted(constraint.get("column_names") or []))
                for constraint in inspector.get_unique_constraints(table_name)
            }
            for columns in sorted(expected_unique - actual_unique):
                differences.append(
                    f"{table_name}: missing unique constraint on {list(columns)}"
                )
            for columns in sorted(actual_unique - expected_unique):
                differences.append(
                    f"{table_name}: unexpected unique constraint on {list(columns)}"
                )

            def foreign_key_shape(columns, referred_table, referred_columns, ondelete):
                return (
                    tuple(columns),
                    referred_table,
                    tuple(referred_columns),
                    (ondelete or "").lower(),
                )

            expected_foreign_keys = {
                foreign_key_shape(
                    [fk.parent.name],
                    fk.column.table.name,
                    [fk.column.name],
                    fk.ondelete,
                )
                for fk in table.foreign_keys
            }
            actual_foreign_keys = set()
            for fk in inspector.get_foreign_keys(table_name):
                actual_foreign_keys.add(
                    foreign_key_shape(
                        fk.get("constrained_columns") or [],
                        fk.get("referred_table"),
                        fk.get("referred_columns") or [],
                        (fk.get("options") or {}).get("ondelete"),
                    )
                )
            for columns, referred_table, referred_columns, ondelete in sorted(
                expected_foreign_keys - actual_foreign_keys
            ):
                differences.append(
                    f"{table_name}: missing foreign key {list(columns)} -> "
                    f"{referred_table}{list(referred_columns)} "
                    f"(ondelete={ondelete or 'none'})"
                )
            for columns, referred_table, referred_columns, ondelete in sorted(
                actual_foreign_keys - expected_foreign_keys
            ):
                differences.append(
                    f"{table_name}: unexpected foreign key {list(columns)} -> "
                    f"{referred_table}{list(referred_columns)} "
                    f"(ondelete={ondelete or 'none'})"
                )

    return sorted(differences)


def upgrade(revision: str = "head") -> int:
    """Apply migrations to an empty or already versioned database."""
    print(f"Database: {redacted_db_url()}", file=sys.stderr)
    config = _alembic_config()
    engine = make_engine(db_url())
    try:
        with engine.connect() as connection:
            tables = set(inspect(connection).get_table_names())
        if _MANAGED_TABLE not in tables and _user_tables(tables):
            print(
                "Refusing to upgrade an existing database that has no Alembic "
                "version table. Verify its schema first, then run "
                "`python -m app.migrate stamp 0001_baseline` explicitly.",
                file=sys.stderr,
            )
            return 1
        alembic_command.upgrade(config, revision)
        with engine.connect() as connection:
            current = MigrationContext.configure(connection).get_current_revision()
        print(f"Database upgraded to {current}.", file=sys.stderr)
        return 0
    except Exception as exc:  # noqa: BLE001 - CLI must print and return non-zero
        print(f"Migration failed: {_redact_message(str(exc))}", file=sys.stderr)
        return 1
    finally:
        engine.dispose()


def current() -> int:
    """Print the database's current revision (read-only)."""
    print(f"Database: {redacted_db_url()}", file=sys.stderr)
    config = _alembic_config()
    engine = make_engine(db_url())
    try:
        with engine.connect() as connection:
            tables = set(inspect(connection).get_table_names())
            if _MANAGED_TABLE not in tables:
                print("No revision (database is not versioned).")
                return 0
            revision = MigrationContext.configure(connection).get_current_revision()
        if revision is None:
            print("No revision (empty alembic_version table).")
            return 0
        head = _head_revision(config)
        print(f"{revision} (head)" if revision == head else revision)
        return 0
    except Exception as exc:  # noqa: BLE001
        print(f"Could not read current revision: {_redact_message(str(exc))}", file=sys.stderr)
        return 1
    finally:
        engine.dispose()


def history() -> int:
    """List migration revisions."""
    print(f"Database: {redacted_db_url()}", file=sys.stderr)
    try:
        alembic_command.history(_alembic_config())
        return 0
    except Exception as exc:  # noqa: BLE001
        print(f"Could not read migration history: {_redact_message(str(exc))}", file=sys.stderr)
        return 1


def check() -> int:
    """Fail unless the database is at head and its schema matches the models."""
    print(f"Database: {redacted_db_url()}", file=sys.stderr)
    config = _alembic_config()
    engine = make_engine(db_url())
    try:
        with engine.connect() as connection:
            tables = set(inspect(connection).get_table_names())
            if _MANAGED_TABLE not in tables:
                print(
                    "Check failed: database is not versioned. A fresh database can "
                    "run `python -m app.migrate upgrade head`. An existing schema "
                    "must be verified and stamped explicitly.",
                    file=sys.stderr,
                )
                return 1
            revision = MigrationContext.configure(connection).get_current_revision()
        head = _head_revision(config)
        if revision != head:
            print(
                f"Check failed: current revision {revision!r} is not head {head!r}.",
                file=sys.stderr,
            )
            return 1
        differences = schema_differences(engine)
        if differences:
            print(
                "Check failed: database schema differs from the SQLAlchemy models:",
                file=sys.stderr,
            )
            for difference in differences:
                print(f"  - {difference}", file=sys.stderr)
            return 1
        print(f"Schema matches revision {head}.")
        return 0
    except Exception as exc:  # noqa: BLE001
        print(f"Check failed: {_redact_message(str(exc))}", file=sys.stderr)
        return 1
    finally:
        engine.dispose()


def stamp(revision: str) -> int:
    """Verify an existing unversioned schema and stamp it at head.

    The live schema must match the SQLAlchemy models exactly. Any mismatch is
    refused. The database is not changed until verification passes, and stamp
    only writes the version table; existing rows are left untouched.
    """
    print(f"Database: {redacted_db_url()}", file=sys.stderr)
    config = _alembic_config()
    try:
        script = ScriptDirectory.from_config(config)
        head = script.get_current_head()
        if revision == "head":
            resolved = head
        else:
            try:
                found = script.get_revision(revision)
            except Exception:  # noqa: BLE001 - unknown revision
                found = None
            resolved = found.revision if found is not None else None
        if resolved is None:
            print(f"Refusing to stamp: unknown revision {revision!r}.", file=sys.stderr)
            return 1
        if resolved != head:
            print(
                "Refusing to stamp: verification compares the live schema with the "
                f"current models, so only head ({head}) can be stamped.",
                file=sys.stderr,
            )
            return 1

        engine = make_engine(db_url())
        try:
            with engine.connect() as connection:
                tables = set(inspect(connection).get_table_names())
                if _MANAGED_TABLE in tables:
                    print(
                        "Refusing to stamp: database already has an "
                        f"{_MANAGED_TABLE} table. Use `upgrade` for a versioned database.",
                        file=sys.stderr,
                    )
                    return 1
                if not _user_tables(tables):
                    print(
                        "Refusing to stamp: database has no tables. "
                        "Use `python -m app.migrate upgrade head` for a fresh database.",
                        file=sys.stderr,
                    )
                    return 1

            differences = schema_differences(engine)
            if differences:
                print(
                    "Refusing to stamp: existing schema does not match the "
                    "expected baseline:",
                    file=sys.stderr,
                )
                for difference in differences:
                    print(f"  - {difference}", file=sys.stderr)
                return 1

            alembic_command.stamp(config, resolved)
            print(f"Verified existing schema and stamped it at {resolved}.")
            return 0
        finally:
            engine.dispose()
    except Exception as exc:  # noqa: BLE001
        print(f"Stamp failed: {_redact_message(str(exc))}", file=sys.stderr)
        return 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.migrate")
    sub = parser.add_subparsers(dest="command")

    p_upgrade = sub.add_parser("upgrade", help="Apply migrations (default: head).")
    p_upgrade.add_argument("revision", nargs="?", default="head")

    sub.add_parser("current", help="Show the current database revision.")
    sub.add_parser("history", help="List migration revisions.")
    sub.add_parser("check", help="Verify the database is at head and matches the models.")

    p_stamp = sub.add_parser(
        "stamp", help="Verify an existing unversioned schema, then mark it at a revision."
    )
    p_stamp.add_argument("revision")

    args = parser.parse_args(argv)
    if args.command == "upgrade":
        return upgrade(args.revision)
    if args.command == "current":
        return current()
    if args.command == "history":
        return history()
    if args.command == "check":
        return check()
    if args.command == "stamp":
        return stamp(args.revision)
    parser.print_help()
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
