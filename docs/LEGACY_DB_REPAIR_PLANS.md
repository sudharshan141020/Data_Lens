# Legacy database repair and adoption plans

Status: planning document only, added after F-7 Stage 2A. **No repair migration
is implemented. No repair SQL in this document has been executed. No database
was connected to or changed by writing this document.**

These plans cover unversioned PostgreSQL databases created before Alembic. The
target schema is the exact `0001_baseline` revision in
`migrations/versions/0001_baseline.py`, which matches `app/models.py`. API and
worker startup still never run migrations. Production Celery stays disabled.

This document does not replace live inspection. The three shapes below are
known historical cases, not a complete list of possible drift. If inspection
or adoption reports any other difference, stop and write a separate reviewed
plan.

## 1. Current commands versus proposed repair work

### Current, already implemented

These commands exist in `app/migrate.py`:

```bash
python -m app.migrate history
python -m app.migrate current
python -m app.migrate check
python -m app.migrate verify 0001_baseline    # read-only comparison; never stamps
python -m app.migrate upgrade head
python -m app.migrate adopt 0001_baseline
python -m app.migrate stamp 0001_baseline     # alias for adopt
```

`verify` is a read-only comparison against the named revision. It uses a
read-only connection (SQLite `mode=ro`; PostgreSQL read-only transaction),
never writes `alembic_version`, schema objects or data, and returns 0 only on
an exact match. `adopt` and `stamp` run the same comparison and stamp only on
an exact schema match; they do not repair anything. `upgrade head` applies
pending migrations to a fresh or already versioned database and refuses an
unversioned database. `check` works only on a versioned database and requires
the head revision plus a matching schema. API, worker and beat never run
migrations.

### Proposed, not implemented and not executed

The repair steps and SQL blocks below are proposals for a future, separately
approved change. They are not current commands. They are not a repair
migration. They must not be run until they are reviewed, tested, approved and
assigned a maintenance window.

Also not implemented: automatic repair, automatic backfill of missing values,
automatic stamping, destructive repair, dropping or recreating tables, and
auto-adoption of drifted databases.

## 2. Safety rules

- Keep the existing strict verification. Do not weaken `adopt` or `stamp`.
- Do not run repair SQL just because a schema looks similar. Prove the exact
  schema with live read-only inspection first.
- Take and verify a backup before any repair. Test the restore on a separate
  disposable database.
- Use only additive operations in the proposed plans: add a missing column,
  create a missing index, create the missing table. Never drop, truncate,
  rename or recreate an existing table or column.
- Do not fill missing values automatically. A reviewed data-preservation policy
  must approve every value written to existing rows.
- Run the proposed repair only when the application is stopped or in an
  approved maintenance window. Adding a `NOT NULL` constraint and building an
  index can lock or scan tables.
- Restore and recovery steps that overwrite or replace a live database need
  separate explicit approval. Keep the original backup unchanged.
- The SQL below targets PostgreSQL. SQLite legacy files need a separate plan
  and tests. This document assumes the default `public` schema; stop if the
  tables live in another schema.

## 3. Identify the schema safely

### 3.1 Read-only inspection

Use a read-only connection, or run only the `SELECT` statements below. Pass
the password through a secure prompt or `.pgpass`, never in the command text.

```bash
python -m app.migrate current
python -m app.migrate history
```

`current` reports `No revision (database is not versioned).` when there is no
`alembic_version` table. It does not repair or stamp the database.

```sql
SELECT to_regclass('public.alembic_version') AS alembic_version_table;

SELECT table_name
FROM information_schema.tables
WHERE table_schema = 'public' AND table_type = 'BASE TABLE'
ORDER BY table_name;

SELECT table_name, column_name, data_type, character_maximum_length,
       is_nullable, column_default
FROM information_schema.columns
WHERE table_schema = 'public'
  AND table_name IN ('users', 'share_links', 'secret_values')
ORDER BY table_name, ordinal_position;

SELECT tablename, indexname, indexdef
FROM pg_indexes
WHERE schemaname = 'public'
  AND tablename IN ('users', 'share_links', 'secret_values')
ORDER BY tablename, indexname;

SELECT conrelid::regclass AS table_name, conname, contype,
       pg_get_constraintdef(oid) AS definition
FROM pg_constraint
WHERE connamespace = 'public'::regnamespace
ORDER BY table_name, conname;
```

Check the following before choosing a plan:

1. `alembic_version` is absent, or `current` reports no revision.
2. The five application tables that should exist are present, unless the
   planned difference is the missing `secret_values` table.
3. Record which of these objects exist and their exact definitions:
   `users.is_active`, `share_links.creator_key_hash`,
   `share_links.size_bytes`, `ix_share_links_creator_key_hash`,
   `ix_share_links_expires_at` and `secret_values`.
4. Look for any other missing or unexpected object, wrong type, wrong
   nullability, wrong default or wrong index definition.

If a named object exists with the wrong definition, or if any object outside
this document is different, stop. That is not one of these exact cases.

### 3.2 Safe way to get the exact difference list

Use `verify 0001_baseline` on the live database. It is read-only, never stamps,
and never changes `alembic_version`, schema objects or data:

```bash
python -m app.migrate verify 0001_baseline
```

On a match it exits 0 and reports `Schema matches revision 0001_baseline.`
without stamping. On drift it exits non-zero and prints the exact missing and
unexpected objects. Keep that output with the repair record.

`adopt 0001_baseline` writes `alembic_version` when a schema matches, so do not
use it on live just to inspect a schema unless you are ready to stamp it if it
matches. On a disposable restored copy (section 4), `adopt` is a safe post-
repair test because it stamps only the disposable copy:

## 4. Backup, integrity check and restore test

These are operator-run backup and restore procedures, not commands executed by
this change. Run them before inspection results are approved for repair.

### 4.1 PostgreSQL backup

```bash
pg_dump --format=custom --no-owner \
  --file=datalens-pre-repair-YYYYMMDD-HHMM.dump \
  --host <host> --port <port> --username <user> <database>

sha256sum datalens-pre-repair-YYYYMMDD-HHMM.dump
```

For Docker Compose, write the dump outside the container and outside the
`db_data` volume:

```bash
docker compose exec -T db pg_dump --format=custom --no-owner \
  --username <user> --dbname <database> \
  > datalens-pre-repair-YYYYMMDD-HHMM.dump
```

### 4.2 Verify the dump and test the restore

`pg_restore --list` must succeed and show the expected tables. Then restore
into a new disposable database, never into the live database:

```bash
pg_restore --list datalens-pre-repair-YYYYMMDD-HHMM.dump > /dev/null

createdb --host <host> --port <port> --username <user> \
  datalens_restore_check_YYYYMMDD

pg_restore --no-owner --exit-on-error \
  --host <host> --port <port> --username <user> \
  --dbname datalens_restore_check_YYYYMMDD \
  datalens-pre-repair-YYYYMMDD-HHMM.dump
```

Verify the restored copy before any repair:

- Run the section 5 count and data snapshot queries on the live database and
  on the restored copy. Counts and existing-column hashes must match.
- Run section 10 catalog checks on the restored copy.
- Store the dump and its hash in an approved location. Do not delete it until
  the repair is accepted and the retention period ends.
- Drop the disposable restore database only with separate approval.

For a SQLite file, stop the application, copy the file, then open the copy
with `sqlite3 <copy> "PRAGMA integrity_check;"` and confirm the table counts.
Restore-test the copy on a separate file. Do not use the PostgreSQL SQL on
SQLite.

If the backup, dump listing or restore test fails, stop. Do not repair.

## 5. Data snapshot for preservation checks

Take this snapshot before the repair. After the repair, compare only the
columns that existed before the repair; new columns are checked separately.

```sql
SELECT 'users' AS table_name, COUNT(*) AS row_count FROM users
UNION ALL SELECT 'datasets', COUNT(*) FROM datasets
UNION ALL SELECT 'analysis_jobs', COUNT(*) FROM analysis_jobs
UNION ALL SELECT 'share_links', COUNT(*) FROM share_links
UNION ALL SELECT 'secret_values', COUNT(*) FROM secret_values
ORDER BY table_name;
```

Run only the rows for tables that exist before the repair. Use `COUNT(*)`
plus `COUNT(DISTINCT id)` for `users`, `datasets`, `analysis_jobs` and
`share_links`. For important column data, hash existing columns in a stable
order before and after the repair, for example:

```sql
SELECT COUNT(*) AS row_count,
       md5(COALESCE(string_agg(
           id || '|' || email || '|' || password_hash || '|' ||
           created_at::text || '|' || updated_at::text,
           E'\n' ORDER BY id
       ), '')) AS data_hash
FROM users;

SELECT COUNT(*) AS row_count,
       md5(COALESCE(string_agg(
           id || '|' || token || '|' || COALESCE(owner_id, '') || '|' ||
           COALESCE(dataset_id, '') || '|' || revoke_token_hash || '|' ||
           expires_at::text || '|' || access || '|' || created_at::text,
           E'\n' ORDER BY id
       ), '')) AS data_hash
FROM share_links;
```

For `79ecdf3`, exclude the newly added `share_links` columns from the hash.
For the other tables, list the existing key columns in the same way. The
hashes must match before and after the repair. Record the counts and hashes in
the repair record.

Also snapshot existing relationship orphans before and after. Existing
foreign keys should already prevent new orphans; the point is to prove the
repair did not change relationships:

```sql
SELECT COUNT(*) FROM datasets d
LEFT JOIN users u ON u.id = d.owner_id WHERE u.id IS NULL;

SELECT COUNT(*) FROM analysis_jobs j
LEFT JOIN users u ON u.id = j.owner_id WHERE u.id IS NULL;

SELECT COUNT(*) FROM analysis_jobs j
LEFT JOIN datasets d ON d.id = j.dataset_id
WHERE j.dataset_id IS NOT NULL AND d.id IS NULL;

SELECT COUNT(*) FROM share_links s
LEFT JOIN users u ON u.id = s.owner_id
WHERE s.owner_id IS NOT NULL AND u.id IS NULL;

SELECT COUNT(*) FROM share_links s
LEFT JOIN datasets d ON d.id = s.dataset_id
WHERE s.dataset_id IS NOT NULL AND d.id IS NULL;
```

## 6. Expected differences from `0001_baseline`

| Object | `79ecdf3` | `691d48f` | Any schema missing `users.is_active` |
|---|---|---|---|
| `users.is_active` | Present | Present | Missing |
| `share_links.creator_key_hash` | Missing | Present | Usually present; inspect each schema |
| `share_links.size_bytes` | Missing | Present | Usually present; inspect each schema |
| `ix_share_links_creator_key_hash` | Missing | Present | Usually present; inspect each schema |
| `ix_share_links_expires_at` | Missing | Present | Usually present; inspect each schema |
| `secret_values` table | Missing | Missing | Usually present; inspect each schema |

The missing objects must match the baseline exactly:

- `users.is_active`: `BOOLEAN`, `NOT NULL`, server default `true`.
- `share_links.creator_key_hash`: `VARCHAR(64)`, nullable, no server default.
- `ix_share_links_creator_key_hash`: non-unique B-tree index on
  `share_links (creator_key_hash)`.
- `share_links.size_bytes`: `INTEGER`, `NOT NULL`, **no server default** in
  the database schema. The model has a Python-side default of `0`, not a
  database default.
- `ix_share_links_expires_at`: non-unique B-tree index on
  `share_links (expires_at)`.
- `secret_values`: table with these columns and primary-key constraint:

  | Column | Type | Nullable | Server default |
  |---|---|---|---|
  | `name` | `VARCHAR(128)` | NOT NULL | none |
  | `ciphertext` | `TEXT` | NOT NULL | none |
  | `description` | `VARCHAR(512)` | NULL | none |
  | `created_at` | `TIMESTAMP WITH TIME ZONE` | NOT NULL | `now()` |
  | `updated_at` | `TIMESTAMP WITH TIME ZONE` | NOT NULL | `now()` |

  Primary key: `CONSTRAINT pk_secret_values PRIMARY KEY (name)`.

An existing legacy schema may be in more than one case at once. For example,
a schema missing `users.is_active` can also be missing `secret_values`. Apply
only the steps for every difference found, after inspecting the full diff.

Do not recreate an existing table, index or column to fix a definition
difference. If an object exists with the wrong definition, stop and write a
separate plan.

## 7. Proposed repair for `691d48f` (missing `secret_values` only)

### 7.1 Identification

Use this plan only when inspection shows:

- no `alembic_version` table or no current revision;
- `users`, `datasets`, `analysis_jobs` and `share_links` present;
- `users.is_active`, `share_links.creator_key_hash`,
  `share_links.size_bytes`, `ix_share_links_creator_key_hash` and
  `ix_share_links_expires_at` present with the baseline definitions;
- `secret_values` absent;
- no other difference from the baseline.

If the disposable-copy `adopt 0001_baseline` refuses with any difference other
than `missing table: secret_values`, stop and review separately.

### 7.2 Proposed non-destructive steps (not implemented, not executed)

Preferred future form: a separately approved repair migration or repair
mechanism with tests that creates only the missing table. The equivalent
proposed SQL is shown for review only:

```sql
-- PROPOSED ONLY. Not implemented. Not executed. Requires separate approval.
BEGIN;

CREATE TABLE secret_values (
    name VARCHAR(128) NOT NULL,
    ciphertext TEXT NOT NULL,
    description VARCHAR(512),
    created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT now(),
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT now(),
    CONSTRAINT pk_secret_values PRIMARY KEY (name)
);

COMMIT;
```

This creates a new empty table. It does not read, update or delete rows in any
existing table. No secrets are copied or invented; operators add operator
secrets through the application after the repair.

### 7.3 Preservation and verification

- Existing tables and rows are untouched. Row counts and data hashes from
  section 5 must match.
- `secret_values` starts with zero rows. Verify all five columns, types,
  nullability, defaults and `pk_secret_values` with the section 10 checks.
- A failed statement rolls back with the transaction. Do not stamp after a
  failure.
- After the section 11 conditions are met, run verified adoption.

## 8. Proposed repair for `79ecdf3`

### 8.1 Identification

Use this plan only when inspection shows `users.is_active` present and all of
these missing with no other difference:

- `share_links.creator_key_hash`;
- `share_links.size_bytes`;
- `ix_share_links_creator_key_hash`;
- `ix_share_links_expires_at`;
- `secret_values`.

If `users.is_active` is also missing, combine this plan with section 9. If any
other object differs, stop.

### 8.2 Proposed phase A: additive schema objects (not implemented, not executed)

This phase adds nullable columns and creates the missing indexes and table. It
does not write values to existing rows.

```sql
-- PROPOSED ONLY. Not implemented. Not executed. Requires separate approval.
BEGIN;

ALTER TABLE share_links ADD COLUMN creator_key_hash VARCHAR(64);
ALTER TABLE share_links ADD COLUMN size_bytes INTEGER;

CREATE INDEX ix_share_links_creator_key_hash
    ON share_links (creator_key_hash);
CREATE INDEX ix_share_links_expires_at
    ON share_links (expires_at);

CREATE TABLE secret_values (
    name VARCHAR(128) NOT NULL,
    ciphertext TEXT NOT NULL,
    description VARCHAR(512),
    created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT now(),
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT now(),
    CONSTRAINT pk_secret_values PRIMARY KEY (name)
);

COMMIT;
```

After phase A, `share_links.size_bytes` is still nullable, so the schema does
**not** match `0001_baseline` yet and must not be stamped. Do not add a
`DEFAULT 0` to the table to skip the data policy; the baseline has no database
default on this column.

### 8.3 Proposed phase B: approved data policy, then `NOT NULL`

Phase B is separate and requires a reviewed data-preservation policy. No
blanket value is approved by this document.

1. Review existing `share_links` rows and their linked datasets. Decide the
   correct value source for each class of link. Possible policies, each with
   different meaning, include:
   - use a value derived from the linked dataset's `datasets.size_bytes` only
     when the link exposes that dataset and the reviewer accepts that
     approximation;
   - use a measured result size when that size is available from a trusted
     source;
   - use `0` only if the product owner accepts that old links report no stored
     size.
   Do not use one rule blindly when a link can expose a saved result that is
   not tied to `dataset_id`.
2. Record the approved policy and the exact SQL expression before running it.
3. Apply the approved expression only to rows where `size_bytes IS NULL`.
   Check that every row has a non-null, valid integer value and compare a
   distribution of values for review.
4. Only after the check passes, set the final nullability in the same approved
   change:

```sql
-- PROPOSED ONLY. Replace <approved expression> only after policy approval.
-- Not implemented. Not executed.
BEGIN;

UPDATE share_links
SET size_bytes = <approved expression>
WHERE size_bytes IS NULL;

SELECT COUNT(*) AS null_size_bytes
FROM share_links
WHERE size_bytes IS NULL;  -- must be 0 before continuing

ALTER TABLE share_links
    ALTER COLUMN size_bytes SET NOT NULL;

-- The baseline has no server default for this column.
ALTER TABLE share_links
    ALTER COLUMN size_bytes DROP DEFAULT;

COMMIT;
```

For `creator_key_hash`, leave existing rows `NULL`. The column is nullable in
the baseline. Do not invent caller identity hashes or copy IP addresses into
it. New links written by the application after repair get values through the
normal application path.

### 8.4 Preservation and verification

- Existing `share_links` rows, primary keys, owner/dataset relationships and
  all pre-existing columns stay in place. No row is deleted or recreated.
- Before phase B changes, count rows and hash existing columns using the
  section 5 approach. After phase B, counts and hashes of pre-existing columns
  must match. New `size_bytes` values must match the approved policy.
- Verify zero NULLs in `size_bytes`; verify `creator_key_hash` nullability
  remains `YES`; verify both index definitions, `secret_values` and the rest of
  the schema with section 10, and stamp only under section 11.
- If phase B fails, do not stamp. Follow section 11.

## 9. Proposed repair for any schema missing `users.is_active`

### 9.1 Identification

Use this plan only when inspection shows `users.is_active` is absent. This can
be the only difference or can overlap with section 7 or 8. Confirm whether
`users.is_active` is the only difference, or enumerate any other difference
and apply only the matching reviewed sections.

If a column named `is_active` exists with a different type, nullability or
default, stop. Do not alter it under this plan.

### 9.2 Proposed steps (not implemented, not executed)

Adding the column as nullable first avoids silently choosing account state.
The value policy must be reviewed before the backfill.

1. Decide the account-state policy. The baseline default is `true` (active).
   Setting every existing account to `true` preserves login access; setting
   accounts to `false` disables them. There is no historical source that
   proves every old account was active. Record the approved policy and the
   exact row rule.
2. Add the nullable column, apply the approved rule, check for NULLs, then set
   the database default and `NOT NULL`:

```sql
-- PROPOSED ONLY. Replace <approved expression> only after policy approval.
-- Not implemented. Not executed.
BEGIN;

ALTER TABLE users ADD COLUMN is_active BOOLEAN;

UPDATE users
SET is_active = <approved expression>
WHERE is_active IS NULL;

SELECT COUNT(*) AS null_is_active
FROM users
WHERE is_active IS NULL;  -- must be 0 before continuing

ALTER TABLE users
    ALTER COLUMN is_active SET DEFAULT true;

ALTER TABLE users
    ALTER COLUMN is_active SET NOT NULL;

COMMIT;
```

### 9.3 Preservation and verification

- Existing user rows and all existing columns stay in place. Datasets, jobs
  and share links keep their owner relationships.
- Compare user counts, user data hashes for pre-existing columns, and
  relationship orphan counts from section 5 before and after. They must match.
- Check the distribution of `is_active` values against the approved policy.
- Verify `users.is_active` is `BOOLEAN`, `NOT NULL`, default `true`, and that
  no new index or constraint was added. Use the section 10 checks.
- If any other difference exists, handle it only through its own approved
  plan.

## 10. Verify schema, indexes, constraints and foreign keys

### 10.1 Catalog checks

Run these read-only checks after the repair and on the restored test copy:

```sql
SELECT table_name, column_name, data_type, character_maximum_length,
       is_nullable, column_default
FROM information_schema.columns
WHERE table_schema = 'public'
  AND (
    (table_name = 'users' AND column_name = 'is_active')
    OR (table_name = 'share_links'
        AND column_name IN ('creator_key_hash', 'size_bytes', 'expires_at'))
    OR table_name = 'secret_values'
  )
ORDER BY table_name, ordinal_position;

SELECT tablename, indexname, indexdef
FROM pg_indexes
WHERE schemaname = 'public'
  AND tablename IN ('users', 'share_links')
ORDER BY tablename, indexname;

SELECT conrelid::regclass AS table_name, conname, contype,
       pg_get_constraintdef(oid) AS definition
FROM pg_constraint
WHERE connamespace = 'public'::regnamespace
ORDER BY table_name, conname;

SELECT COUNT(*) AS null_is_active FROM users WHERE is_active IS NULL;
SELECT COUNT(*) AS null_size_bytes FROM share_links WHERE size_bytes IS NULL;
```

Confirm:

- Column types, nullability and defaults match section 6 exactly.
- `ix_share_links_creator_key_hash` and `ix_share_links_expires_at` exist with
  the correct columns, are non-unique and have the expected definitions.
- No index, constraint or foreign key was dropped, renamed or changed.
- The existing foreign keys remain:
  `datasets.owner_id` to `users.id`; `analysis_jobs.owner_id` to `users.id`;
  `analysis_jobs.dataset_id` to `datasets.id`; `share_links.owner_id` to
  `users.id`; `share_links.dataset_id` to `datasets.id`.
- `secret_values` has the five expected columns and `pk_secret_values`; it has
  no foreign keys and no extra indexes.
- Null checks return zero after `NOT NULL` is set.

### 10.2 Exact adoption check on a disposable copy

After applying the proposed repair to the restored disposable copy, run the
read-only comparison first and then the disposable adoption check:

```bash
# DATALENS_DB_URL must point at the disposable copy.
python -m app.migrate verify 0001_baseline
python -m app.migrate adopt 0001_baseline
```

Both must report an exact match with no differences; `adopt` then stamps the
copy. If either refuses, read the exact difference list and do not apply the
repair to live. Remember that `adopt` stamps on a match, so never point this
test at live merely to inspect; use `verify` for read-only live inspection.

## 11. When verified stamping is permitted

Stamp the live database only after all of these are true:

1. The backup exists, its hash is recorded, `pg_restore --list` passes, and a
   restore test on a separate disposable database passed with matching counts.
2. Read-only live inspection matches one of the documented cases, or an
   approved combination, with no other drift.
3. The repair was reviewed, tested on the disposable restore, and approved for
   the maintenance window.
4. Any data policy for `users.is_active` or `share_links.size_bytes` was
   reviewed and approved before values were written.
5. The live repair completed without error inside its transaction.
6. Row counts, pre-existing column hashes and relationship orphan counts match
   the pre-repair snapshot. New-column checks pass.
7. Catalog checks in section 10 pass: columns, indexes, constraints, foreign
   keys, nullability and defaults all match the baseline.
8. Run `python -m app.migrate verify 0001_baseline` on live and confirm an
   exact match. Then run `python -m app.migrate adopt 0001_baseline` only now.
   On an exact match it verifies and stamps `alembic_version`; on any
   difference it refuses and leaves the schema unversioned. Never insert or
   edit `alembic_version` by hand. Use `verify`, not `adopt`, whenever you only
   want to inspect a schema.
9. Confirm `python -m app.migrate current` reports `0001_baseline`. If later
   revisions exist in the deployed code, run `python -m app.migrate upgrade head`
   and then `python -m app.migrate check`. At the current code head,
   `python -m app.migrate check` must pass immediately after adoption.
10. Only after successful adoption, restart API and worker with the same code
    revision. If using the one-time Compose setting
    `DATALENS_MIGRATE_ADOPT_REVISION=0001_baseline`, set it only for that
    start and clear it afterwards. Keep the default empty and fail-closed.

Do not stamp before the repair. Do not stamp a database whose verification
still reports differences. Do not use `stamp` or `adopt` as a substitute for
repair.

## 12. Recovery and restore if verification fails

### 12.1 Repair transaction fails

PostgreSQL DDL and the proposed SQL blocks are transactional. If a statement
fails, roll back and confirm the schema still matches the pre-repair
inspection. Do not stamp. Fix the cause in a new reviewed change; do not edit
the database by hand.

### 12.2 Repair commits but verification fails

Do not stamp. Keep the original backup unchanged and keep the failed diff.
Choose one approved path:

- **Reviewed forward fix:** a new, separately approved additive change that
  corrects the remaining difference, followed by the full section 10 and 11
  checks; or
- **Restore the backup:** restore into a separate new database, verify counts
  and hashes against the pre-repair snapshot, then switch the application to
  it under a separate approved change. Do not overwrite the live database or
  the original backup without explicit approval.

Example restore-test command (restore into a new database, never over live):

```bash
createdb --host <host> --port <port> --username <user> \
  datalens_restore_recovery_YYYYMMDD

pg_restore --no-owner --exit-on-error \
  --host <host> --port <port> --username <user> \
  --dbname datalens_restore_recovery_YYYYMMDD \
  datalens-pre-repair-YYYYMMDD-HHMM.dump
```

Verify the recovered database with section 5 counts and hashes and section 10
catalog checks. For Docker Compose, stop the application services before
placing any backup issue in the volume; never delete or reset the volume as a
repair step. For any overwrite of an existing live database, take a fresh
backup first and get explicit approval.

Do not run the baseline downgrade. It drops all five tables and their data
and is for disposable development and test databases only.

## 13. Plan summary

| Case | Missing objects | Proposed repair type | Rows affected |
|---|---|---|---|
| `691d48f` | `secret_values` | Create one new empty table | None in existing tables |
| `79ecdf3` | `share_links.creator_key_hash`, `share_links.size_bytes`, `ix_share_links_creator_key_hash`, `ix_share_links_expires_at`, `secret_values` | Add two columns, add one table, create two indexes, then approved `size_bytes` policy and `SET NOT NULL` | Existing rows get values only through an approved policy; `creator_key_hash` stays NULL |
| Missing `users.is_active` | `users.is_active` | Add one column, then approved account-state policy and set default/`NOT NULL` | Existing rows get `is_active` only through an approved policy |

All three plans are proposals. No repair migration exists. No repair SQL has
been run. The read-only `python -m app.migrate verify 0001_baseline` command
can inspect any schema without changing it. The only current adoption path
remains the unchanged verified `python -m app.migrate adopt 0001_baseline`.
