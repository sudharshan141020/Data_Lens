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
    python -m app.migrate verify <revision>    read-only schema comparison with a revision
    python -m app.migrate adopt <revision>     verify and stamp an existing schema
    python -m app.migrate stamp <revision>     alias for adopt (kept for compatibility)

Safety rules:

- A fresh empty database can run ``upgrade head``.
- An existing database with no ``alembic_version`` table is never upgraded or
  stamped automatically. ``upgrade`` refuses it unless the explicit
  ``DATALENS_MIGRATE_ADOPT_REVISION`` setting names a revision; that setting
  still runs the same complete verification before stamping.
- ``verify`` runs the same complete schema comparison against the named
  revision through a read-only connection: SQLite read-only mode, PostgreSQL
  read-only transactions. It never writes ``alembic_version``, never stamps,
  upgrades, downgrades or repairs, and never changes the schema or data.
- ``adopt`` and ``stamp`` compare the live schema with the expected schema for
  the named revision and refuse any mismatch: missing or extra tables, columns,
  type, nullability, default, primary key, index (columns, order, direction,
  NULL ordering, collation, uniqueness, predicates and dialect options), unique
  rule (including dialect options) or foreign key (columns, referenced schema,
  table and columns, delete/update actions, match, deferrability and initial
  ordering). Nothing is created, dropped or rewritten by adoption.
- A named revision can be verified or adopted even when later revisions exist.
  The expected schema is replayed from the migration scripts up to that
  revision, so adding a later revision does not silently change the
  verification target. A migration operation that cannot be replayed fails
  closed.
- Migrations are never run automatically from API or Celery startup.
- ``create_all`` in ``app.database`` is kept for existing test fixtures.
"""

from __future__ import annotations

import argparse
import importlib.util
import os
import re
import sys
import uuid
import warnings
from pathlib import Path
from urllib.parse import quote

from alembic import command as alembic_command
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import (
    CheckConstraint,
    Column,
    Index,
    MetaData,
    Table,
    UniqueConstraint,
    create_engine,
    event,
    inspect,
    text,
)
from sqlalchemy.engine import Engine, URL, make_url
from sqlalchemy.exc import SAWarning
from sqlalchemy.schema import DefaultClause
from sqlalchemy.sql import operators
from sqlalchemy.sql.elements import UnaryExpression

import app.models  # noqa: F401 - register the five tables on Base.metadata
from app import database, storage
from app.database import Base, db_url, make_engine, redacted_db_url

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
_MANAGED_TABLE = "alembic_version"
_IGNORED_TABLES = {_MANAGED_TABLE, "sqlite_sequence"}
ADOPT_REVISION_ENV = "DATALENS_MIGRATE_ADOPT_REVISION"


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
    # An unparseable URL can still contain a password in an error message.
    message = re.sub(
        r"([a-zA-Z][a-zA-Z0-9+.-]*://[^:/@\s]*:)[^@\s]*@",
        r"\1***@",
        message,
    )
    return message


def _head_revision(config: Config) -> str | None:
    return ScriptDirectory.from_config(config).get_current_head()


def _user_tables(table_names: set[str]) -> set[str]:
    return table_names - _IGNORED_TABLES


class _SchemaReplayError(ValueError):
    """A revision's expected schema cannot be replayed safely."""


class _SchemaRecorder:
    """Record migration operations into an expected SQLAlchemy MetaData.

    Verification and adoption check an existing database against the named
    revision, not against whatever models exist later. Replaying the revision
    chain gives that expected schema without a second hand-written copy.
    Unknown or destructive operations fail closed: the command refuses instead
    of accepting a schema it cannot verify.
    """

    def __init__(self) -> None:
        self.metadata = MetaData()

    def _table(self, name: str) -> Table:
        table = self.metadata.tables.get(name)
        if table is None:
            raise _SchemaReplayError(
                f"cannot replay operation for missing table {name!r}"
            )
        return table

    def create_table(self, name: str, *columns, **kwargs):
        if name in self.metadata.tables:
            raise _SchemaReplayError(f"cannot replay duplicate table {name!r}")
        return Table(name, self.metadata, *columns, **kwargs)

    def create_index(
        self,
        index_name: str,
        table_name: str,
        columns,
        unique: bool = False,
        **kwargs,
    ):
        table = self._table(table_name)
        terms = []
        for column in columns:
            if isinstance(column, str):
                if column not in table.c:
                    raise _SchemaReplayError(
                        f"cannot replay index {index_name!r} on missing column "
                        f"{table_name}.{column}"
                    )
                terms.append(table.c[column])
            else:
                terms.append(column)
        index = Index(index_name, *terms, unique=bool(unique), **kwargs)
        if index.table is None:
            table.append_constraint(index)
        return index

    def drop_table(self, name: str, **kwargs):
        table = self._table(name)
        self.metadata.remove(table)

    def drop_index(self, index_name: str, table_name: str | None = None, **kwargs):
        for table in list(self.metadata.tables.values()):
            if table_name is not None and table.name != table_name:
                continue
            for index in list(table.indexes):
                if index.name == index_name:
                    table.indexes.discard(index)
                    return
        raise _SchemaReplayError(f"cannot replay drop of missing index {index_name!r}")

    def add_column(self, table_name: str, column: Column, **kwargs):
        self._table(table_name).append_column(column)

    def __getattr__(self, name: str):
        raise _SchemaReplayError(
            f"operation op.{name}() cannot be replayed for schema verification"
        )


def _resolve_revision(script: ScriptDirectory, revision: str) -> str | None:
    if revision == "head":
        return script.get_current_head()
    try:
        found = script.get_revision(revision)
    except Exception:  # noqa: BLE001 - unknown revision
        found = None
    return found.revision if found is not None else None


def _revision_chain(script: ScriptDirectory, resolved: str):
    """Return the linear revision history from base through ``resolved``."""
    chain = []
    seen = set()
    current = resolved
    while current is not None:
        if current in seen:
            raise _SchemaReplayError(f"revision cycle at {current!r}")
        seen.add(current)
        revision = script.get_revision(current)
        if revision is None:
            raise _SchemaReplayError(f"missing revision {current!r}")
        if isinstance(revision.down_revision, tuple):
            raise _SchemaReplayError(
                f"merge revision {current!r} cannot be verified safely"
            )
        if getattr(revision, "dependencies", None):
            raise _SchemaReplayError(
                f"revision {current!r} has dependencies that cannot be verified safely"
            )
        chain.append(revision)
        current = revision.down_revision
    chain.reverse()
    return chain


def _load_revision_module(revision):
    path = Path(revision.path)
    if not path.is_file():
        raise _SchemaReplayError(
            f"revision {revision.revision!r} script is missing"
        )
    module_name = f"_datalens_migration_{revision.revision}_{uuid.uuid4().hex}"
    spec = importlib.util.spec_from_file_location(module_name, path)
    if spec is None or spec.loader is None:
        raise _SchemaReplayError(
            f"revision {revision.revision!r} script cannot be loaded"
        )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _expected_metadata_for_revision(config: Config, resolved: str) -> MetaData:
    """Build the expected schema at ``resolved`` by replaying its migrations."""
    script = ScriptDirectory.from_config(config)
    recorder = _SchemaRecorder()
    for revision in _revision_chain(script, resolved):
        module = _load_revision_module(revision)
        upgrade_callable = getattr(module, "upgrade", None)
        if not callable(upgrade_callable):
            raise _SchemaReplayError(
                f"revision {revision.revision!r} has no upgrade() function"
            )
        original_op = getattr(module, "op", None)
        had_op = hasattr(module, "op")
        module.op = recorder
        try:
            upgrade_callable()
        except _SchemaReplayError:
            raise
        except Exception as exc:  # noqa: BLE001 - fail closed with a clear cause
            raise _SchemaReplayError(
                f"replaying revision {revision.revision!r} failed: {exc}"
            ) from exc
        finally:
            if had_op:
                module.op = original_op
            else:
                try:
                    del module.op
                except AttributeError:
                    pass
    if not recorder.metadata.tables:
        raise _SchemaReplayError(
            f"revision {resolved!r} defines no tables to verify"
        )
    return recorder.metadata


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


def _canonical_sql(value) -> str | None:
    """Normalize SQL text so reflected and model expressions compare fairly."""
    if value is None:
        return None
    if hasattr(value, "compile"):
        try:
            value = str(value.compile(compile_kwargs={"literal_binds": True}))
        except Exception:  # noqa: BLE001 - fall back to text form
            value = str(value)
    normalized = re.sub(r"::[a-z0-9_ ]+", "", str(value).strip().lower())
    normalized = re.sub(r"\s+", " ", normalized).strip()
    while normalized.startswith("(") and normalized.endswith(")"):
        normalized = normalized[1:-1].strip()
    return normalized


_PG_INDEX_DEFAULT_OPTIONS = {
    "postgresql_using": "btree",
    "postgresql_nulls_not_distinct": False,
}
_INDEX_COLUMN_NULLS_DEFAULT = "nulls_default"


def _canonical_option(value):
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, dict):
        return tuple(
            sorted(
                (
                    (str(key).lower(), _canonical_option(item))
                    for key, item in value.items()
                ),
                key=lambda item: item[0],
            )
        )
    if isinstance(value, (list, tuple)):
        return tuple(_canonical_option(item) for item in value)
    if isinstance(value, set):
        return tuple(sorted(repr(_canonical_option(item)) for item in value))
    return _canonical_sql(value)


def _option_map(raw: dict | None) -> tuple:
    options = {}
    for key, value in (raw or {}).items():
        name = str(key).lower()
        canonical = _canonical_option(value)
        if canonical is None or canonical == ():
            continue
        if (
            name in _PG_INDEX_DEFAULT_OPTIONS
            and canonical == _canonical_option(_PG_INDEX_DEFAULT_OPTIONS[name])
        ):
            continue
        options[name] = canonical
    return tuple(sorted(options.items()))


def _expected_expression_parts(expression, dialect_name: str):
    """Return (element, direction, nulls, is_column) for a model index term."""
    direction = None
    nulls = None
    element = expression
    while isinstance(element, UnaryExpression):
        modifier = element.modifier
        if modifier is operators.desc_op:
            if direction is not None:
                return element, None, None, False
            direction = "desc"
        elif modifier is operators.asc_op:
            if direction is not None:
                return element, None, None, False
            direction = "asc"
        elif modifier is operators.nulls_first_op:
            if nulls is not None:
                return element, None, None, False
            nulls = "nulls_first"
        elif modifier is operators.nulls_last_op:
            if nulls is not None:
                return element, None, None, False
            nulls = "nulls_last"
        else:
            return element, None, None, False
        element = element.element
    direction = direction or "asc"
    if not isinstance(element, Column):
        return element, direction, nulls or _INDEX_COLUMN_NULLS_DEFAULT, False
    if nulls is None:
        if dialect_name == "postgresql":
            nulls = "nulls_first" if direction == "desc" else "nulls_last"
        else:
            nulls = _INDEX_COLUMN_NULLS_DEFAULT
    return element, direction, nulls, True


def _expected_index_signature(
    index, dialect_name: str = "sqlite", column_collations: dict | None = None
):
    columns = []
    expressions = []
    for expression in index.expressions:
        element, direction, nulls, is_column = _expected_expression_parts(
            expression, dialect_name
        )
        if not is_column:
            expressions.append((_canonical_sql(expression), direction, nulls))
            continue
        declared = getattr(element.type, "collation", None)
        if declared:
            collation_schema = getattr(element.type, "collation_schema", None)
            collation = (
                f"{collation_schema}.{declared}" if collation_schema else str(declared)
            ).strip().lower()
        elif dialect_name == "sqlite":
            collation = "binary"
        elif dialect_name == "postgresql" and column_collations is not None:
            collation = column_collations.get(element.name)
        else:
            collation = None
        columns.append((element.name, direction, nulls, collation))
    return (
        index.name,
        tuple(columns),
        tuple(expressions),
        bool(index.unique),
        _option_map(dict(index.dialect_kwargs)),
    )


def _sqlite_index_columns(connection, index_name: str):
    quoted = index_name.replace('"', '""')
    rows = connection.exec_driver_sql(f'PRAGMA index_xinfo("{quoted}")').fetchall()
    columns = []
    for row in rows:
        _seqno, cid, name, desc, collation, key = row[:6]
        if not key:
            continue
        if cid == -2 or name is None or collation is None:
            return None
        columns.append(
            (
                name,
                "desc" if desc else "asc",
                _INDEX_COLUMN_NULLS_DEFAULT,
                str(collation).lower(),
            )
        )
    return tuple(columns)


_POSTGRESQL_COLUMN_COLLATIONS_SQL = text(
    """
    SELECT a.attname, a.attcollation, co.collname, cn.nspname
    FROM pg_catalog.pg_attribute AS a
    JOIN pg_catalog.pg_class AS c ON c.oid = a.attrelid
    LEFT JOIN pg_catalog.pg_collation AS co ON co.oid = a.attcollation
    LEFT JOIN pg_catalog.pg_namespace AS cn ON cn.oid = co.collnamespace
    WHERE c.relname = :table_name
      AND c.relkind IN ('r', 'p')
      AND pg_catalog.pg_table_is_visible(c.oid)
      AND a.attnum > 0
      AND NOT a.attisdropped
    ORDER BY a.attnum
    """
)

_POSTGRESQL_INDEX_COLLATIONS_SQL = text(
    """
    SELECT idx.relname AS index_name,
           coll.ord,
           coll.collation_oid,
           co.collname,
           cn.nspname
    FROM pg_catalog.pg_class AS idx
    JOIN pg_catalog.pg_index AS i ON i.indexrelid = idx.oid
    JOIN pg_catalog.pg_class AS tbl ON tbl.oid = i.indrelid
    CROSS JOIN LATERAL unnest(i.indcollation) WITH ORDINALITY
        AS coll(collation_oid, ord)
    LEFT JOIN pg_catalog.pg_collation AS co ON co.oid = coll.collation_oid
    LEFT JOIN pg_catalog.pg_namespace AS cn ON cn.oid = co.collnamespace
    WHERE tbl.relname = :table_name
      AND pg_catalog.pg_table_is_visible(tbl.oid)
      AND NOT i.indisprimary
      AND coll.ord <= i.indnkeyatts
    ORDER BY idx.relname, coll.ord
    """
)


def _collation_label(collation_oid, collname, namespace):
    """Turn a PostgreSQL collation OID row into a stable comparison label."""
    if collation_oid is None:
        return None
    try:
        oid = int(collation_oid)
    except (TypeError, ValueError):
        return None
    if oid == 0:
        return "none"
    if not collname:
        return None
    name = str(collname).strip().lower()
    if namespace and str(namespace).strip().lower() != "pg_catalog":
        name = f"{str(namespace).strip().lower()}.{name}"
    return name


def _postgresql_catalog_collations(connection, table_name: str):
    """Read column collations and per-index indcollation labels from pg_catalog."""
    column_collations = {}
    rows = connection.execute(
        _POSTGRESQL_COLUMN_COLLATIONS_SQL, {"table_name": table_name}
    ).fetchall()
    for attname, collation_oid, collname, namespace in rows:
        label = _collation_label(collation_oid, collname, namespace)
        if label is None:
            raise ValueError(
                f"collation for column {attname!r} could not be resolved"
            )
        column_collations[attname] = label

    index_rows = connection.execute(
        _POSTGRESQL_INDEX_COLLATIONS_SQL, {"table_name": table_name}
    ).fetchall()
    entries = {}
    for index_name, ordinal, collation_oid, collname, namespace in index_rows:
        label = _collation_label(collation_oid, collname, namespace)
        if label is None:
            raise ValueError(
                f"collation for index {index_name!r} column {ordinal} "
                "could not be resolved"
            )
        entries.setdefault(index_name, []).append((int(ordinal), label))
    index_collations = {}
    for index_name, positions in entries.items():
        positions.sort()
        if [position for position, _label in positions] != list(
            range(1, len(positions) + 1)
        ):
            raise ValueError(
                f"collation positions for index {index_name!r} are incomplete"
            )
        index_collations[index_name] = tuple(label for _position, label in positions)
    return column_collations, index_collations


def _postgresql_index_sorting(column: str, column_sorting: dict):
    tokens = column_sorting.get(column, ())
    if tokens is None:
        tokens = ()
    if isinstance(tokens, str):
        tokens = (tokens,)
    if not isinstance(tokens, (list, tuple)):
        return None, f"sort details for column {column!r} are not a list"
    direction = None
    nulls = None
    for token in tokens:
        if not isinstance(token, str):
            return None, f"unrecognized sort detail {token!r} for column {column!r}"
        value = token.strip().lower()
        if value in {"asc", "desc"}:
            if direction is not None:
                return None, f"conflicting sort directions for column {column!r}"
            direction = value
        elif value in {"nulls_first", "nulls_last"}:
            if nulls is not None:
                return None, f"conflicting NULL ordering for column {column!r}"
            nulls = value
        else:
            return None, f"unrecognized sort detail {value!r} for column {column!r}"
    direction = direction or "asc"
    if nulls is None:
        nulls = "nulls_first" if direction == "desc" else "nulls_last"
    return (direction, nulls), None


def _index_signature_from_reflection(
    index: dict,
    dialect_name: str,
    sqlite_columns=None,
    index_collations: dict | None = None,
):
    """Return (signature, None) or (None, reason) from reflected index data."""
    name = index.get("name")
    if not isinstance(name, str) or not name:
        return None, "index name was not reflected"
    if index.get("expressions"):
        return None, "index expressions cannot be verified"
    raw_columns = index.get("column_names")
    if not raw_columns or not isinstance(raw_columns, (list, tuple)):
        return None, "columns or expressions were not reflected"
    if any(column is None for column in raw_columns):
        return None, "index columns or expressions were not reflected"

    if dialect_name == "sqlite":
        if sqlite_columns is None:
            return None, "index columns or expressions were not reflected"
        columns = tuple(sqlite_columns)
    elif dialect_name == "postgresql":
        if index_collations is None:
            return None, "index collation could not be inspected"
        collations = index_collations.get(name)
        if collations is None or len(collations) != len(raw_columns):
            return None, "index collation could not be inspected"
        sorting = index.get("column_sorting")
        if sorting is None:
            sorting = {}
        if not isinstance(sorting, dict):
            return None, "index direction details could not be inspected"
        if set(sorting) - set(raw_columns):
            return None, "index direction details could not be matched to columns"
        reflected_columns = []
        for column, collation in zip(raw_columns, collations):
            if collation is None:
                return None, "index collation could not be inspected"
            sort_details, reason = _postgresql_index_sorting(column, sorting)
            if reason:
                return None, reason
            direction, nulls = sort_details
            reflected_columns.append((column, direction, nulls, collation))
        columns = tuple(reflected_columns)
    else:
        return None, f"index reflection for dialect {dialect_name!r} is not supported"

    dialect_options = index.get("dialect_options") or {}
    if not isinstance(dialect_options, dict):
        return None, "index dialect options could not be inspected"
    return (
        name,
        columns,
        (),
        bool(index.get("unique")),
        _option_map(dialect_options),
    ), None


def _reflected_indexes(
    connection,
    inspector,
    table_name: str,
    dialect_name: str = "sqlite",
    index_collations: dict | None = None,
):
    """Return (inspectable signatures, uninspectable index reasons)."""
    signatures = []
    uninspectable = []
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always", SAWarning)
        reflected = inspector.get_indexes(table_name)
    for warning in caught:
        if issubclass(warning.category, SAWarning):
            message = _canonical_sql(str(warning.message)) or "reflection warning"
            uninspectable.append((None, f"reflection warning: {message}"))
    if dialect_name not in {"sqlite", "postgresql"}:
        uninspectable.append(
            (None, f"index reflection for dialect {dialect_name!r} is not supported")
        )
        return signatures, uninspectable
    seen_names = set()
    for index in reflected:
        name = index.get("name")
        seen_names.add(name)
        if dialect_name == "postgresql" and index.get("duplicates_constraint"):
            # PostgreSQL exposes a unique constraint's backing index too. The
            # constraint itself is compared through get_unique_constraints().
            continue
        sqlite_columns = None
        if dialect_name == "sqlite":
            if not isinstance(name, str) or not name:
                uninspectable.append((None, "index name was not reflected"))
                continue
            try:
                sqlite_columns = _sqlite_index_columns(connection, name)
            except Exception as exc:  # noqa: BLE001 - fail closed
                uninspectable.append((name, f"index details could not be read: {exc}"))
                continue
            if sqlite_columns is None:
                uninspectable.append((name, "index expressions cannot be verified"))
                continue
        signature, reason = _index_signature_from_reflection(
            index,
            dialect_name,
            sqlite_columns=sqlite_columns,
            index_collations=index_collations,
        )
        if reason:
            uninspectable.append((name, reason))
            continue
        signatures.append(signature)
    if dialect_name == "sqlite":
        rows = connection.execute(
            text(
                "SELECT name, sql FROM sqlite_master "
                "WHERE type = 'index' AND tbl_name = :table AND sql IS NOT NULL"
            ),
            {"table": table_name},
        ).fetchall()
        for name, sql in rows:
            if name not in seen_names:
                detail = _canonical_sql(sql) or "no SQL text"
                uninspectable.append((name, f"skipped by reflection: {detail}"))
    return signatures, uninspectable


def _inspect_fail_closed(call, table_name: str, differences: list[str]):
    """Run a reflection call and turn SAWarning into a schema difference."""
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always", SAWarning)
        result = call()
    for warning in caught:
        if issubclass(warning.category, SAWarning):
            message = _canonical_sql(str(warning.message)) or "reflection warning"
            differences.append(
                f"{table_name}: cannot verify schema reliably: {message}"
            )
    return result


def _describe_index(signature) -> str:
    name, columns, expressions, unique, options = signature
    parts = []
    for column, direction, nulls, collation in columns:
        null_text = "" if nulls == _INDEX_COLUMN_NULLS_DEFAULT else f" {nulls}"
        parts.append(
            f"{column} {direction}{null_text} collate {collation or '<uninspected>'}"
        )
    for expression, direction, nulls in expressions:
        null_text = "" if nulls == _INDEX_COLUMN_NULLS_DEFAULT else f" {nulls}"
        parts.append(f"expression {expression} {direction}{null_text}")
    option_text = f", options={dict(options)}" if options else ""
    return f"{name} on [{', '.join(parts)}] (unique={unique}{option_text})"


def _normalize_fk_text(value):
    if value is None:
        return None
    text = str(value).strip().lower()
    if not text or text == "no action":
        return None
    return text


def _normalize_fk_match(value):
    normalized = _normalize_fk_text(value)
    return None if normalized == "simple" else normalized


def _normalize_fk_deferrable(value):
    if value is None:
        return False
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in {"deferrable", "true", "t", "1"}:
        return True
    if text in {"not deferrable", "false", "f", "0"}:
        return False
    return text


def _normalize_schema_name(schema, default_schema):
    if schema is None:
        return None
    text = str(schema).strip()
    if not text:
        return None
    if default_schema and text.lower() == str(default_schema).strip().lower():
        return None
    return text


def _expected_foreign_key_shape(fk, default_schema):
    return (
        (fk.parent.name,),
        fk.column.table.name,
        (fk.column.name,),
        _normalize_schema_name(fk.column.table.schema, default_schema),
        _normalize_fk_text(fk.ondelete),
        _normalize_fk_text(fk.onupdate),
        _normalize_fk_match(fk.match),
        _normalize_fk_deferrable(fk.deferrable),
        _normalize_fk_text(fk.initially),
    )


def _actual_foreign_key_shape(fk, default_schema):
    if not isinstance(fk, dict):
        raise ValueError("foreign key details were not reflected")
    constrained = fk.get("constrained_columns")
    referred_table = fk.get("referred_table")
    referred_columns = fk.get("referred_columns")
    if not constrained or not referred_table or not referred_columns:
        raise ValueError("foreign key columns or referenced table were not reflected")
    options = fk.get("options") or {}
    if not isinstance(options, dict):
        raise ValueError("foreign key options could not be inspected")
    unknown = set(options) - {
        "ondelete",
        "onupdate",
        "match",
        "deferrable",
        "initially",
    }
    if unknown:
        raise ValueError(
            f"foreign key options were not inspected: {sorted(unknown)}"
        )
    return (
        tuple(constrained),
        referred_table,
        tuple(referred_columns),
        _normalize_schema_name(fk.get("referred_schema"), default_schema),
        _normalize_fk_text(options.get("ondelete")),
        _normalize_fk_text(options.get("onupdate")),
        _normalize_fk_match(options.get("match")),
        _normalize_fk_deferrable(options.get("deferrable")),
        _normalize_fk_text(options.get("initially")),
    )


def _describe_foreign_key(shape) -> str:
    (
        columns,
        referred_table,
        referred_columns,
        referred_schema,
        ondelete,
        onupdate,
        match,
        deferrable,
        initially,
    ) = shape
    target = f"{referred_schema}.{referred_table}" if referred_schema else referred_table
    details = [f"ondelete={ondelete or 'none'}"]
    if onupdate:
        details.append(f"onupdate={onupdate}")
    if match:
        details.append(f"match={match}")
    if deferrable:
        details.append("deferrable=True")
    if initially:
        details.append(f"initially={initially}")
    return (
        f"{list(columns)} -> {target}{list(referred_columns)} "
        f"({', '.join(details)})"
    )


def _expected_unique_signature(constraint):
    return (
        tuple(column.name for column in constraint.columns),
        _option_map(dict(getattr(constraint, "dialect_kwargs", {}) or {})),
    )


def _actual_unique_signature(constraint):
    if not isinstance(constraint, dict):
        raise ValueError("unique constraint details were not reflected")
    columns = constraint.get("column_names")
    if columns is None:
        raise ValueError("unique constraint columns were not reflected")
    options = constraint.get("dialect_options") or {}
    if not isinstance(options, dict):
        raise ValueError("unique constraint options could not be inspected")
    return tuple(columns), _option_map(options)


def _describe_unique_constraint(signature) -> str:
    columns, options = signature
    text = f"on {list(columns)}"
    if options:
        text += f" with options={dict(options)}"
    return text


def schema_differences(engine: Engine, metadata: MetaData | None = None) -> list[str]:
    """Compare the live database schema with expected SQLAlchemy metadata.

    ``metadata`` defaults to ``Base.metadata``. Adoption passes the metadata
    replayed for a named revision instead. Returns a sorted list of
    human-readable differences; an empty list means the schema matches the
    expected tables exactly. The Alembic version table is ignored. CHECK
    constraints, index columns, ordering, uniqueness, direction, NULL
    ordering, collation, predicates and dialect options are compared.
    PostgreSQL index collations are read from `pg_catalog` (`indcollation`) and
    compared with each column's declared/default collation. Foreign keys are
    compared by columns, referenced schema, table and columns, delete/update
    actions, match, deferrability and initially. Unique constraints include
    their dialect options. Indexes or constraints that cannot be inspected
    reliably are reported as differences (fail closed).
    """
    dialect = engine.dialect
    differences: list[str] = []
    expected_metadata = metadata if metadata is not None else Base.metadata

    with engine.connect() as connection:
        inspector = inspect(connection)
        default_schema = getattr(inspector, "default_schema_name", None)
        actual_tables = set(inspector.get_table_names()) - _IGNORED_TABLES
        expected_tables = dict(expected_metadata.tables)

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

            column_collations = None
            index_collations = None
            index_catalog_error = None
            if dialect.name == "postgresql":
                try:
                    column_collations, index_collations = (
                        _postgresql_catalog_collations(connection, table_name)
                    )
                except Exception as exc:  # noqa: BLE001 - fail closed
                    index_catalog_error = (
                        "PostgreSQL index catalog metadata could not be read: "
                        f"{exc}"
                    )
            if index_catalog_error is not None:
                differences.append(
                    f"{table_name}: cannot verify indexes reliably: "
                    f"{index_catalog_error}"
                )
            else:
                expected_indexes = {
                    _expected_index_signature(
                        index, dialect.name, column_collations
                    )
                    for index in table.indexes
                }
                actual_index_list, uninspectable_indexes = _reflected_indexes(
                    connection,
                    inspector,
                    table_name,
                    dialect.name,
                    index_collations=index_collations,
                )
                actual_indexes = set(actual_index_list)
                for name, reason in sorted(
                    uninspectable_indexes, key=lambda item: (item[0] or "", item[1])
                ):
                    label = f"index {name!r}" if name else "indexes"
                    differences.append(
                        f"{table_name}: cannot verify {label}: {reason}"
                    )
                for signature in sorted(expected_indexes - actual_indexes, key=repr):
                    differences.append(
                        f"{table_name}: missing index {_describe_index(signature)}"
                    )
                for signature in sorted(actual_indexes - expected_indexes, key=repr):
                    differences.append(
                        f"{table_name}: unexpected index {_describe_index(signature)}"
                    )

            expected_unique = {
                _expected_unique_signature(constraint)
                for constraint in table.constraints
                if isinstance(constraint, UniqueConstraint)
            }
            actual_unique = set()
            for constraint in _inspect_fail_closed(
                lambda: inspector.get_unique_constraints(table_name),
                table_name,
                differences,
            ):
                try:
                    actual_unique.add(_actual_unique_signature(constraint))
                except ValueError as exc:
                    differences.append(
                        f"{table_name}: cannot verify unique constraint: {exc}"
                    )
            for signature in sorted(expected_unique - actual_unique, key=repr):
                differences.append(
                    f"{table_name}: missing unique constraint "
                    f"{_describe_unique_constraint(signature)}"
                )
            for signature in sorted(actual_unique - expected_unique, key=repr):
                differences.append(
                    f"{table_name}: unexpected unique constraint "
                    f"{_describe_unique_constraint(signature)}"
                )

            expected_checks = {
                (constraint.name, _canonical_sql(constraint.sqltext))
                for constraint in table.constraints
                if isinstance(constraint, CheckConstraint)
            }
            actual_checks = {
                (
                    constraint.get("name"),
                    _canonical_sql(constraint.get("sqltext")),
                )
                for constraint in _inspect_fail_closed(
                    lambda: inspector.get_check_constraints(table_name),
                    table_name,
                    differences,
                )
            }
            for name, expression in sorted(
                expected_checks - actual_checks, key=lambda item: (item[0] or "", item[1] or "")
            ):
                differences.append(
                    f"{table_name}: missing check constraint {name or '<unnamed>'} "
                    f"({expression})"
                )
            for name, expression in sorted(
                actual_checks - expected_checks, key=lambda item: (item[0] or "", item[1] or "")
            ):
                differences.append(
                    f"{table_name}: unexpected check constraint {name or '<unnamed>'} "
                    f"({expression})"
                )

            expected_foreign_keys = {
                _expected_foreign_key_shape(fk, default_schema)
                for fk in table.foreign_keys
            }
            actual_foreign_keys = set()
            reflected_foreign_keys = _inspect_fail_closed(
                lambda: inspector.get_foreign_keys(table_name),
                table_name,
                differences,
            )
            for fk in reflected_foreign_keys:
                try:
                    actual_foreign_keys.add(
                        _actual_foreign_key_shape(fk, default_schema)
                    )
                except ValueError as exc:
                    differences.append(
                        f"{table_name}: cannot verify foreign key: {exc}"
                    )
            for shape in sorted(expected_foreign_keys - actual_foreign_keys, key=repr):
                differences.append(
                    f"{table_name}: missing foreign key {_describe_foreign_key(shape)}"
                )
            for shape in sorted(actual_foreign_keys - expected_foreign_keys, key=repr):
                differences.append(
                    f"{table_name}: unexpected foreign key {_describe_foreign_key(shape)}"
                )

    return sorted(differences)


def _sqlite_read_only_url(parsed: URL) -> URL:
    """Turn a SQLite file URL into a read-only URI filename URL."""
    database = parsed.database
    if not database or database == ":memory:":
        raise ValueError(
            "verify does not support in-memory SQLite databases; use a file"
        )
    path = quote(Path(database).as_posix(), safe="/:")
    return parsed.set(database=f"file:{path}?mode=ro", query={"uri": "true"})


def _make_read_only_engine(url: str) -> Engine:
    """Create an engine that cannot write to the database.

    SQLite is opened with URI mode=ro plus PRAGMA query_only on every
    connection. PostgreSQL connections set default_transaction_read_only=on,
    so every transaction the engine starts is read-only at the server.
    Other dialects fail closed instead of using a writable connection.
    """
    parsed = make_url(url)
    backend = parsed.get_backend_name()
    if backend == "sqlite":
        engine = create_engine(
            _sqlite_read_only_url(parsed),
            connect_args={"check_same_thread": False},
            pool_pre_ping=True,
            echo=False,
        )

        @event.listens_for(engine, "connect")
        def _enforce_query_only(dbapi_connection, _connection_record):
            cursor = dbapi_connection.cursor()
            try:
                cursor.execute("PRAGMA query_only=ON")
            finally:
                cursor.close()

        return engine
    if backend == "postgresql":
        return create_engine(
            parsed,
            connect_args={"options": "-c default_transaction_read_only=on"},
            pool_pre_ping=True,
            echo=False,
        )
    raise ValueError(
        f"verify does not support read-only connections for dialect {backend!r}"
    )


def _assert_read_only_connection(connection) -> None:
    """Fail closed unless the connection is provably read-only."""
    dialect_name = connection.dialect.name
    if dialect_name == "sqlite":
        value = connection.exec_driver_sql("PRAGMA query_only").scalar()
        if int(value or 0) != 1:
            raise RuntimeError(
                "read-only SQLite connection could not be confirmed"
            )
        return
    if dialect_name == "postgresql":
        value = connection.exec_driver_sql("SHOW transaction_read_only").scalar()
        if str(value).strip().lower() != "on":
            raise RuntimeError(
                "read-only PostgreSQL transaction could not be confirmed"
            )
        return
    raise RuntimeError(
        f"read-only verification is not supported for dialect {dialect_name!r}"
    )


def _verified_adopt(config: Config, revision: str, action: str, engine: Engine) -> int:
    """Verify an existing unversioned schema against ``revision``, then stamp."""
    script = ScriptDirectory.from_config(config)
    resolved = _resolve_revision(script, revision)
    if resolved is None:
        print(f"Refusing to {action}: unknown revision {revision!r}.", file=sys.stderr)
        return 1

    with engine.connect() as connection:
        tables = set(inspect(connection).get_table_names())
    if _MANAGED_TABLE in tables:
        print(
            f"Refusing to {action}: database already has an "
            f"{_MANAGED_TABLE} table. Use `upgrade` for a versioned database.",
            file=sys.stderr,
        )
        return 1
    if not _user_tables(tables):
        print(
            f"Refusing to {action}: database has no tables. "
            "Use `python -m app.migrate upgrade head` for a fresh database.",
            file=sys.stderr,
        )
        return 1

    expected_metadata = _expected_metadata_for_revision(config, resolved)
    differences = schema_differences(engine, expected_metadata)
    if differences:
        print(
            f"Refusing to {action}: existing schema does not match "
            f"revision {resolved}:",
            file=sys.stderr,
        )
        for difference in differences:
            print(f"  - {difference}", file=sys.stderr)
        return 1

    alembic_command.stamp(config, resolved)
    print(f"Verified existing schema and stamped it at {resolved}.")
    return 0


def _adopt_command(revision: str, action: str) -> int:
    engine: Engine | None = None
    label = "Adoption" if action == "adopt" else "Stamp"
    try:
        print(f"Database: {redacted_db_url()}", file=sys.stderr)
        config = _alembic_config()
        engine = make_engine(db_url())
        return _verified_adopt(config, revision, action, engine)
    except Exception as exc:  # noqa: BLE001 - CLI must print and return non-zero
        print(f"{label} failed: {_redact_message(str(exc))}", file=sys.stderr)
        return 1
    finally:
        if engine is not None:
            engine.dispose()


def upgrade(revision: str = "head") -> int:
    """Apply migrations to an empty or already versioned database.

    An existing database without ``alembic_version`` is refused unless
    ``DATALENS_MIGRATE_ADOPT_REVISION`` names a revision. That opt-in setting
    still verifies the complete schema against the named revision before any
    stamp is written.
    """
    engine: Engine | None = None
    try:
        print(f"Database: {redacted_db_url()}", file=sys.stderr)
        config = _alembic_config()
        engine = make_engine(db_url())
        with engine.connect() as connection:
            tables = set(inspect(connection).get_table_names())
        if _MANAGED_TABLE not in tables and _user_tables(tables):
            adopt_revision = os.environ.get(ADOPT_REVISION_ENV, "").strip()
            if not adopt_revision:
                print(
                    "Refusing to upgrade an existing database that has no Alembic "
                    "version table. Back it up, verify its schema, then either run "
                    "`python -m app.migrate adopt 0001_baseline` explicitly, or set "
                    f"{ADOPT_REVISION_ENV}=0001_baseline for this start only. "
                    "Adoption verifies the complete schema first and refuses drift.",
                    file=sys.stderr,
                )
                return 1
            print(
                "Existing unversioned database: verifying adoption at "
                f"{adopt_revision} before upgrade.",
                file=sys.stderr,
            )
            status = _verified_adopt(config, adopt_revision, "adopt", engine)
            if status != 0:
                return status
        alembic_command.upgrade(config, revision)
        with engine.connect() as connection:
            current = MigrationContext.configure(connection).get_current_revision()
        print(f"Database upgraded to {current}.", file=sys.stderr)
        return 0
    except Exception as exc:  # noqa: BLE001 - CLI must print and return non-zero
        print(f"Migration failed: {_redact_message(str(exc))}", file=sys.stderr)
        return 1
    finally:
        if engine is not None:
            engine.dispose()


def current() -> int:
    """Print the database's current revision (read-only)."""
    engine: Engine | None = None
    try:
        print(f"Database: {redacted_db_url()}", file=sys.stderr)
        config = _alembic_config()
        engine = make_engine(db_url())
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
        if engine is not None:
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
    engine: Engine | None = None
    try:
        print(f"Database: {redacted_db_url()}", file=sys.stderr)
        config = _alembic_config()
        engine = make_engine(db_url())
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
        if engine is not None:
            engine.dispose()


def _verify_database(config: Config, revision: str, engine: Engine) -> int:
    """Compare the live schema with ``revision`` on a read-only engine."""
    script = ScriptDirectory.from_config(config)
    resolved = _resolve_revision(script, revision)
    if resolved is None:
        print(
            f"Verification failed: unknown revision {revision!r}.",
            file=sys.stderr,
        )
        return 1

    expected_metadata = _expected_metadata_for_revision(config, resolved)
    with engine.connect() as connection:
        _assert_read_only_connection(connection)
    differences = schema_differences(engine, expected_metadata)
    if differences:
        print(
            f"Schema does not match revision {resolved}:",
            file=sys.stderr,
        )
        for difference in differences:
            print(f"  - {difference}", file=sys.stderr)
        return 1
    print(f"Schema matches revision {resolved}.")
    return 0


def verify(revision: str) -> int:
    """Compare the live schema with ``revision`` without changing anything.

    Uses a read-only database connection and the same strict comparison as
    adoption. It never stamps, upgrades, downgrades, repairs or writes data,
    and it leaves ``alembic_version`` unchanged (or absent).
    """
    engine: Engine | None = None
    try:
        print(f"Database: {redacted_db_url()}", file=sys.stderr)
        config = _alembic_config()
        engine = _make_read_only_engine(db_url())
        return _verify_database(config, revision, engine)
    except Exception as exc:  # noqa: BLE001 - CLI must print and return non-zero
        print(f"Verification failed: {_redact_message(str(exc))}", file=sys.stderr)
        return 1
    finally:
        if engine is not None:
            engine.dispose()


def adopt(revision: str) -> int:
    """Verify an existing unversioned schema against ``revision`` and stamp it.

    The expected schema is replayed from the migration chain up to the named
    revision. Any mismatch is refused and nothing is written. Existing rows and
    objects are left untouched.
    """
    return _adopt_command(revision, "adopt")


def stamp(revision: str) -> int:
    """Compatibility alias for :func:`adopt`."""
    return _adopt_command(revision, "stamp")


def main(argv: list[str] | None = None) -> int:
    try:
        database.validate_configuration()
        storage.validate_configuration()
    except (database.DatabaseConfigurationError, storage.StorageConfigurationError) as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 1
    parser = argparse.ArgumentParser(prog="python -m app.migrate")
    sub = parser.add_subparsers(dest="command")

    p_upgrade = sub.add_parser("upgrade", help="Apply migrations (default: head).")
    p_upgrade.add_argument("revision", nargs="?", default="head")

    sub.add_parser("current", help="Show the current database revision.")
    sub.add_parser("history", help="List migration revisions.")
    sub.add_parser("check", help="Verify the database is at head and matches the models.")

    p_verify = sub.add_parser(
        "verify",
        help="Read-only comparison of the live schema with a named revision.",
    )
    p_verify.add_argument("revision")

    p_adopt = sub.add_parser(
        "adopt",
        help="Verify an existing unversioned schema against a named revision, then stamp it.",
    )
    p_adopt.add_argument("revision")

    p_stamp = sub.add_parser(
        "stamp", help="Compatibility alias for adopt: verify, then stamp a named revision."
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
    if args.command == "verify":
        return verify(args.revision)
    if args.command == "adopt":
        return adopt(args.revision)
    if args.command == "stamp":
        return stamp(args.revision)
    parser.print_help()
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
