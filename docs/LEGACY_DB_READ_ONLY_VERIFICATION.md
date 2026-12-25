# Read-only legacy database verification checklist

Status: operator checklist for F-7 Stage 2A. This procedure uses only the
implemented read-only command:

```bash
python -m app.migrate verify 0001_baseline
```

**Do not run `adopt`, `stamp`, `upgrade`, repair SQL or destructive commands as
part of this checklist.** `verify` never stamps, upgrades, downgrades or
repairs. `adopt` and `stamp` write `alembic_version` when the schema matches.
`upgrade` applies migrations. Repair SQL and repair migrations do not exist yet
and must not be executed. Do not run this checklist against production without
explicit approval. Do not put passwords in command text, shell history or
logs.

The expected schema is the exact `0001_baseline` revision in
`migrations/versions/0001_baseline.py`. The known legacy cases are listed in
`docs/LEGACY_DB_REPAIR_PLANS.md`. This document does not replace a verified
backup, live inspection evidence or a separate repair review.

## 0. What `verify 0001_baseline` does

- It replays the migration scripts up to `0001_baseline` to build the expected
  schema, then compares the live database schema with it. It does not compare
  with `app/models.py` or with a later revision.
- It reports missing and unexpected tables, columns, indexes and constraints,
  and checks types, nullability, defaults, primary keys, foreign keys, unique
  constraints, CHECK constraints, index columns, order, direction, NULL
  ordering, collation, uniqueness, predicates and dialect options.
- It fails closed when the schema cannot be inspected reliably.
- It uses a read-only connection:
  - SQLite: URI mode `ro`, `PRAGMA query_only=ON` on every connection, and a
    check that `PRAGMA query_only` returns `1`.
  - PostgreSQL: `default_transaction_read_only=on` on every connection, and a
    check that `SHOW transaction_read_only` returns `on`.
  - Other dialects, in-memory SQLite and unconfirmed read-only connections
    fail with an error.
- It prints the database URL with the password redacted to stderr.
- It does not create, drop or alter objects, does not change data, does not
  require `alembic_version` to exist and never writes `alembic_version`. An
  existing `alembic_version` table is ignored by the comparison.
- Exit codes and output:
  - `0` and `Schema matches revision 0001_baseline.` on stdout: exact match.
  - `1` and `Schema does not match revision 0001_baseline:` on stderr,
    followed by `  - <difference>` lines: drift.
  - `1` and `Verification failed: ...` on stderr: unknown revision, connection
    error, or inspection that failed closed. This is not a drift report.

Record the evidence for every step below. Do not edit earlier evidence.

## 1. Confirm the database connection target without exposing credentials

Record only the host, port, database name or file path, and user. Never record
the password.

The CLI reads `DATALENS_DB_URL` when set. Otherwise it assembles the URL from
`DATALENS_DB_HOST`, `DATALENS_DB_PORT`, `DATALENS_DB_NAME`,
`DATALENS_DB_USER` and `DATALENS_DB_PASSWORD`. The database URL is the only
target the command uses. `alembic.ini` has no credentials.

### PostgreSQL

Check the target variables without printing the password:

```bash
printf 'host=%s port=%s database=%s user=%s\n' \
  "${DATALENS_DB_HOST:-localhost}" \
  "${DATALENS_DB_PORT:-5432}" \
  "${DATALENS_DB_NAME:-datalens}" \
  "${DATALENS_DB_USER:-datalens}"

python - <<'PY'
import os
from sqlalchemy.engine import make_url
url = os.environ.get("DATALENS_DB_URL")
if url:
    parsed = make_url(url)
    print(f"scheme={parsed.drivername} host={parsed.host} port={parsed.port} "
          f"database={parsed.database} user={parsed.username}")
else:
    print("DATALENS_DB_URL is not set; using DATALENS_DB_* variables")
PY
```

This prints no password and no full URL. If `DATALENS_DB_URL` is set, confirm
its host, port and database name match the intended target. If it is not set,
confirm the individual variables match the intended target. Check the server
identity again in step 3 before you classify any result. Stop if the target is
not the database you were told to check.

### SQLite

Record the file path that the URL points to and confirm it is the intended
file. SQLite URLs use `sqlite:///relative/path.db` or
`sqlite:////absolute/path/to/file.db`. Use an absolute path for this
procedure. The CLI opens that file read-only.

```bash
export DATALENS_DB_URL="sqlite:////absolute/path/to/legacy.db"
python - <<'PY'
import os
from pathlib import Path
from sqlalchemy.engine import make_url
parsed = make_url(os.environ["DATALENS_DB_URL"])
path = Path(parsed.database).resolve()
print(f"database={parsed.database}")
print(f"resolved={path}")
print(f"exists={path.is_file()}")
PY
```

Stop if `exists=False` or the resolved path is not the intended file. An
in-memory SQLite URL is not supported by `verify` and fails with an error.

## 2. Confirm a verified backup exists

Do not continue until all items below are true and recorded:

- A backup of the exact database was taken after the last write to it, or the
  application was stopped during the backup.
- The backup was verified: for PostgreSQL, `pg_restore --list` succeeded and a
  restore into a separate disposable database succeeded; for SQLite, a copy
  was checked with `sqlite3 "file:<copy>?mode=ro" "PRAGMA integrity_check;"`
  and reported `ok`, and the copy can be opened.
- The backup location, timestamp, size and SHA-256 checksum are recorded
  outside the database.
- The restore copy is not the live database.

See `docs/LEGACY_DB_REPAIR_PLANS.md` section 4 for PostgreSQL dump and
`pg_restore` examples and for the SQLite copy check. Do not delete the backup.
If the backup is missing or unverified, stop. Do not run step 4.

## 3. Record the database engine and version

Record this before verification. Use a read-only session. Do not write to the
database.

### SQLite

```bash
sqlite3 "file:/absolute/path/to/legacy.db?mode=ro" "SELECT sqlite_version();"
python -c "import sqlite3; print('sqlite3 module', sqlite3.sqlite_version)"
python --version
```

### PostgreSQL

Use `.pgpass` or `PGPASSFILE` so no password appears in the command. The
`PGOPTIONS` setting below makes the session read-only at the server:

```bash
PGOPTIONS='-c default_transaction_read_only=on' \
psql "host=<host> port=<port> dbname=<database> user=<user>" \
  -X -c "SELECT version();" \
  -c "SHOW transaction_read_only;"

python -c "import psycopg2, sys; print('psycopg2', psycopg2.__version__)"
python --version
```

Record the PostgreSQL server version, the client version and the read-only
setting (`on`). Do not continue when `transaction_read_only` is not `on` for
inspection queries.

## 4. Run the read-only verification command

Run only `verify`:

```bash
python -m app.migrate verify 0001_baseline
```

### PostgreSQL example without exposing the password

Do not put the password in the command. Use a protected `~/.pgpass` file
(mode `600`) or `PGPASSFILE`. Option 1 uses the assembled URL without a
password; `psycopg2` then reads the password from `~/.pgpass`:

```bash
export DATALENS_DB_HOST=<host>
export DATALENS_DB_PORT=<port>
export DATALENS_DB_NAME=<database>
export DATALENS_DB_USER=<user>
unset DATALENS_DB_PASSWORD DATALENS_DB_URL

python -m app.migrate verify 0001_baseline
```

Option 2 prompts for the password without echo and keeps it out of shell
history:

```bash
read -r -s -p "DB password: " DATALENS_DB_PASSWORD
export DATALENS_DB_PASSWORD
echo

python -m app.migrate verify 0001_baseline
unset DATALENS_DB_PASSWORD
```

If you must use `DATALENS_DB_URL`, load it from a protected secret store or
environment file, never from a command typed on the shell command line. A
password inside a URL must be URL-encoded. Run the command from the project
root so `python -m app.migrate` and `alembic.ini` are found. In Docker
Compose, run the same command in the application image with the same target
variables; the CLI prints only the redacted URL.

### SQLite example

```bash
export DATALENS_DB_URL="sqlite:////absolute/path/to/legacy.db"
python -m app.migrate verify 0001_baseline
```

Use the file that step 1 identified. Do not point the URL at a test database,
a copy or another file by mistake. Do not use `sqlite:///:memory:`.

## 5. Capture the exact drift output and exit code

Keep stdout, stderr and the exit code separately. Use a new evidence folder for
this run:

```bash
RUN="legacy-verify-$(date -u +%Y%m%dT%H%M%SZ)"
mkdir -p "verify-evidence/$RUN"

set +e
python -m app.migrate verify 0001_baseline \
  >"verify-evidence/$RUN/stdout.txt" \
  2>"verify-evidence/$RUN/stderr.txt"
echo $? >"verify-evidence/$RUN/exit-code.txt"
set -e

cat "verify-evidence/$RUN/stdout.txt"
cat "verify-evidence/$RUN/stderr.txt"
cat "verify-evidence/$RUN/exit-code.txt"
sha256sum "verify-evidence/$RUN/stdout.txt" \
  "verify-evidence/$RUN/stderr.txt" \
  "verify-evidence/$RUN/exit-code.txt"
```

Do not edit or trim the captured output. Do not rerun the command just to get
nicer output. Record the operator name, UTC timestamp, command, revision,
target host/database or file path, engine version, backup reference and
evidence file checksums in the evidence log. Check that the printed `Database:`
line shows the intended target and a redacted password (`***`). If a password
appeared in output, stop, restrict access to the evidence and report it; do
not copy it into the repair record.

## 6. Classify the result

Classify from the captured output and exit code only:

1. **Matching**: exit code `0` and stdout contains
   `Schema matches revision 0001_baseline.` with no differences. The live
   schema matches `0001_baseline` exactly. This does not authorize stamping.
   Stamping is a separate decision and `adopt` is not part of this checklist.
2. **Known legacy drift**: exit code `1`, stderr starts with
   `Schema does not match revision 0001_baseline:`, and every `  - ` difference
   is one of the exact known legacy cases in `docs/LEGACY_DB_REPAIR_PLANS.md`.
   Record which known case each difference maps to. If any difference does not
   map exactly, use classification 3.
3. **Unexpected drift**: exit code `1` with any difference outside the known
   legacy cases, or exit code `1` with `Verification failed: ...` (unknown
   revision, connection error, read-only check failure, unreplayable migration
   or unreliable inspection), or any other result. Stop. Do not repair from
   this checklist. Write a separate reviewed repair plan.

Record the classification, the reason for it and the list of differences in the
evidence log. Do not classify from memory or from an earlier run.

## 7. Record evidence for a separate repair review

Assemble one evidence record per run. Use `docs/LEGACY_DB_REPAIR_PLANS.md`
as the repair planning reference. Include:

- Date and time (UTC), operator and approval reference.
- Target: database host, port, database name or SQLite file path, and engine
  and version. Never include a password or full connection URL with secrets.
- Confirmation that a verified backup exists: location, timestamp, size and
  SHA-256 checksum, restore-test result and where the restore was tested.
- The exact command run: `python -m app.migrate verify 0001_baseline`.
- Paths and SHA-256 checksums of the captured stdout, stderr and exit-code
  files.
- The exit code and the exact output, unedited.
- Classification: matching, known legacy drift or unexpected drift, with the
  reason and known-case mapping.
- For drift, a proposed repair scope for separate review. Do not include
  executed SQL, do not claim approval and do not apply changes.
- The result of step 8 (read-only confirmation).
- Any limitation, such as an unreachable database or an inspection error.

Do not run repair SQL, do not write a repair migration and do not stamp as
part of this checklist. Any repair needs its own reviewed change, tests,
approval and maintenance window.

## 8. Confirm that verification did not stamp or modify the database

Run these checks after step 4 and append the output to the same evidence
record. Run them before any other tool opens the database.

### SQLite

```bash
# File hash before and after the verify run.
sha256sum /absolute/path/to/legacy.db

# Read-only inspection of tables and version table.
sqlite3 "file:/absolute/path/to/legacy.db?mode=ro" \
  "PRAGMA query_only=ON;
   SELECT name FROM sqlite_master WHERE type='table' ORDER BY name;
   SELECT name FROM sqlite_master
   WHERE type='table' AND name='alembic_version';"

# Read-only row counts for the tables that exist.
sqlite3 "file:/absolute/path/to/legacy.db?mode=ro" \
  "PRAGMA query_only=ON; SELECT COUNT(*) FROM users;"
```

Confirm:

- The file SHA-256 matches the hash recorded before step 4. If sidecar files
  (`-wal` or `-shm`) exist, record their state before and after. A read-only
  connection does not write, but a running application can still write to the
  file; stop the application or note this limitation.
- There is no new `alembic_version` table, or the `alembic_version` content
  (`SELECT version_num FROM alembic_version;`) is the same as before step 4.
- Table list and row counts match the values recorded before step 4.

### PostgreSQL

Open a read-only session and check the version table and row counts:

```bash
PGOPTIONS='-c default_transaction_read_only=on' \
psql "host=<host> port=<port> dbname=<database> user=<user>" \
  -X -c "SHOW transaction_read_only;" \
  -c "SELECT to_regclass('public.alembic_version') AS alembic_version_table;" \
  -c "SELECT table_name FROM information_schema.tables
      WHERE table_schema='public' AND table_type='BASE TABLE'
      ORDER BY table_name;" \
  -c "SELECT COUNT(*) AS users_rows FROM users;"
```

Confirm:

- `transaction_read_only` is `on` for these checks.
- `alembic_version_table` is `NULL` when it was absent before step 4, or the
  table contents (`SELECT version_num FROM public.alembic_version;`) are the
  same as before step 4. `verify` never creates or updates this table.
- The table list and row counts match the values recorded before step 4.
- The backup still matches its recorded checksum and was not changed.

For PostgreSQL, do not run `python -m app.migrate current` or `check` as a
substitute for these checks. They are not part of this checklist and do not
use the read-only connection that `verify` uses. `verify` itself is the only
command in this checklist that opens the database through the application.

## Quick reference

| Result | Exit code | Classification | Next step |
| --- | --- | --- | --- |
| `Schema matches revision 0001_baseline.` | 0 | Matching | Record evidence. Do not stamp in this checklist. |
| Differences that all map to known legacy cases in `docs/LEGACY_DB_REPAIR_PLANS.md` | 1 | Known legacy drift | Record evidence for separate repair review. |
| Other differences | 1 | Unexpected drift | Stop. Write a separate reviewed plan. |
| `Verification failed: ...` | 1 | Unexpected result (not drift) | Stop. Investigate the error and target first. |

## Commands not allowed in this checklist

- `python -m app.migrate adopt 0001_baseline`
- `python -m app.migrate stamp 0001_baseline`
- `python -m app.migrate upgrade ...`
- SQL repair statements, repair migrations, `ALTER`, `CREATE`, `DROP`,
  `TRUNCATE`, `DELETE` or `UPDATE`
- Starting the application against the legacy database to test it

Do not run any of these as part of read-only verification.
