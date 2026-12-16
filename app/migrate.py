"""
Database migration entry point.

Right now this is the smallest thing that creates the schema the models define:
``python -m app.migrate init`` creates all tables from ``app.models`` via
SQLAlchemy's ``create_all``.

This is fine for local development and for the first deployment, where there is
no existing schema to migrate between. Once there is a second revision to apply
(Model V2 over Model V1), this is replaced by an Alembic migration setup with
explicit versioned scripts (``app/alembic.ini`` is the stub for that). Until
then, ``init`` is the migration story: it is idempotent (``create_all`` is a
no-op when the tables already exist) and it is the only command this module
exposes for now.

The connection target is printed so a failed run says which database it tried,
but the password is redacted: container logs are widely readable, and a
migration log line is no place for a credential.
"""

from __future__ import annotations

import argparse
import sys

from app.database import create_all, get_engine, redacted_db_url


def init(verbose: bool = False) -> int:
    """Create all tables defined in ``app.models``. Safe to run more than once."""
    print(f"Database: {redacted_db_url()}", file=sys.stderr)
    if verbose:
        # The flag's help text promised SQL logging and the flag did nothing
        # with it. echo is read when a statement runs, so it has to be set
        # before create_all().
        get_engine().echo = True
    create_all()
    print("Database schema created.", file=sys.stderr)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.migrate")
    sub = parser.add_subparsers(dest="command")

    p_init = sub.add_parser("init", help="Create the database schema from the current models.")
    p_init.add_argument("--verbose", action="store_true", help="Log SQL.")

    args = parser.parse_args(argv)
    if args.command == "init":
        return init(verbose=args.verbose)
    parser.print_help()
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
