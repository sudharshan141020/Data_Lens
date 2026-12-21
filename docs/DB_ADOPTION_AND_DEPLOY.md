# Database adoption and deployment runbook

Status: F-7 Stage 2A. Applies to databases created before Alembic and to
future schema deployments. API and worker startup never run migrations.
Production Celery stays disabled.

This runbook does not repair drifted schemas automatically. It gives the safe
checks, backup steps and commands. Never delete or reset an existing database
volume to get past an adoption check.

## 1. Commands and settings

```bash
python -m app.migrate history                 # list revisions
python -m app.migrate current                 # show the database revision
python -m app.migrate upgrade head            # fresh database, or apply new revisions
python -m app.migrate check                   # at head and schema matches the models
python -m app.migrate adopt 0001_baseline     # verify an existing unversioned schema, then stamp it
python -m app.migrate stamp 0001_baseline     # compatibility alias for adopt
```

`adopt` (and `stamp`) replays the migration scripts up to the named revision
into an expected schema. It compares the complete live schema with that
expected schema: tables, columns, types, nullability, defaults, primary keys,
indexes (direction, NULL ordering, collation, uniqueness, predicates and
dialect options), unique constraints, CHECK constraints and foreign keys. Any
difference refuses the adoption and prints the exact differences. The command
writes only `alembic_version`; it never creates, drops or changes application
tables or rows.

A named revision stays verifiable when later revisions exist. For example,
once a `0002` revision exists, `adopt 0001_baseline` still compares against the
`0001_baseline` schema, not against the newer models. If a migration contains
an operation that cannot be replayed for verification, adoption fails closed.

Environment variables:

- `DATALENS_DB_URL`, or `DATALENS_DB_HOST`, `DATALENS_DB_PORT`,
  `DATALENS_DB_USER`, `DATALENS_DB_PASSWORD`, `DATALENS_DB_NAME`: database
  target. Credentials never belong in `alembic.ini`.
- `DATALENS_MIGRATE_ADOPT_REVISION`: opt-in setting for the Docker Compose
  `migrate` service. Empty by default. When set to a revision such as
  `0001_baseline`, `upgrade head` first verifies and adopts that revision on an
  existing unversioned database, then continues to `upgrade head`. It never
  bypasses verification and does nothing to a fresh or already-versioned
  database. Clear it after adoption.

## 2. Database inventory

Before any deployment or adoption, list every database that may hold DataLens
data:

- local Docker Compose `db_data` volume
- any staging or production PostgreSQL database
- local SQLite files used by tests or manual runs

For each database record: owner, connection target (host, port, database,
user), last known application version or commit, approximate data size and
whether it is needed. Do not inspect production databases in this stage
without separate approval.

## 3. Backup and restore verification

Take a backup before every adoption or migration.

PostgreSQL example (run outside the application container, with credentials
from a secure secret store):

```bash
pg_dump --format=custom --no-owner --file=datalens-pre-adoption.dump \
  --host <host> --port <port> --username <user> <database>
```

Restore verification (use a separate disposable database, never the live one):

```bash
createdb -h <host> -p <port> -U <user> datalens_restore_check
pg_restore --no-owner --dbname=datalens_restore_check datalens-pre-adoption.dump
```

Then compare table counts between the live database and the restored copy for
`users`, `datasets`, `analysis_jobs`, `share_links` and `secret_values` when
present. For Docker Compose, keep a copy of the dump outside the container and
outside the Docker volume. For SQLite, copy the file while the application is
stopped and open the copy read-only to confirm it loads.

Do not continue if the backup or restore check fails.

## 4. Identify fresh versus existing database

Inspect the database without changing it:

- `python -m app.migrate current` prints `No revision (database is not versioned).`
  when there is no `alembic_version` table.
- `python -m app.migrate history` lists the migrations available in this code.
- A fresh database has no application tables and no `alembic_version` table.
- A versioned database has `alembic_version` and a revision reported by
  `current`.
- An existing unversioned database has application tables but no
  `alembic_version` table.

Use `python -m app.migrate check` only on a versioned database. It fails when
the database is not versioned or is not at head.

## 5. Fresh database deployment

1. Confirm the target is empty or has no application tables.
2. Run `python -m app.migrate upgrade head`.
3. Run `python -m app.migrate check`.
4. Start the API and worker with the same migration revision in the image.

Docker Compose does this in its one-shot `migrate` service with `upgrade head`.
API, worker and beat wait for `migrate` to finish successfully. A fresh
Compose stack needs no adoption setting.

## 6. Matching existing database adoption

Use this only when the existing schema matches the named revision exactly.
For a pre-Alembic database created by the current models (commit `803e2e8` or
later), the expected target is `0001_baseline`.

1. Take and verify a backup (section 3).
2. Confirm the database is unversioned with application tables.
3. Run the explicit adoption command against the database, either on the host
   with the same environment variables or through Compose:

   ```bash
   python -m app.migrate adopt 0001_baseline
   ```

   ```bash
   docker compose run --rm migrate python -m app.migrate adopt 0001_baseline
   ```

   Or, for one Compose start only, set `DATALENS_MIGRATE_ADOPT_REVISION=0001_baseline`
   in `.env` and start the stack. The `migrate` service verifies and stamps,
   then runs `upgrade head`. Remove the setting after success.

4. Confirm `python -m app.migrate current` reports `0001_baseline` and
   `python -m app.migrate check` passes.
5. Confirm row counts match the backup/live counts taken before adoption.
6. If a later revision exists, run `python -m app.migrate upgrade head`, then
   `check` again.

Adoption does not change application rows or stored objects. A repeated
adoption refuses because the database is already versioned.

## 7. Drifted legacy database handling

Do not stamp a drifted schema. Adoption prints every missing or unexpected
object and leaves the database unchanged. Common historical shapes in this
repository are:

| Source commit | Schema shape | Baseline compatibility |
|---|---|---|
| `79ecdf3` (first persistence commit) | Has `users.is_active`; lacks `secret_values`, `share_links.creator_key_hash`, `share_links.size_bytes`, `ix_share_links_expires_at` and `ix_share_links_creator_key_hash` | Not compatible; adopt refuses |
| `691d48f` | Adds `share_links.creator_key_hash`, `share_links.size_bytes`, `ix_share_links_expires_at` and `ix_share_links_creator_key_hash`; still lacks `secret_values` | Not compatible; adopt refuses |
| `803e2e8` and later, before Alembic | Adds `secret_values`; models match the baseline (a live schema is compatible only when verification finds no differences) | Compatible after verified adoption |
| Any schema missing `users.is_active` | `users.is_active` existed from the first persistence commit; a schema without it is drift | Not compatible; adopt refuses |

For an incompatible schema:

1. Keep the backup and preserve every row and object.
2. Do not use `stamp`, do not reset the volume, and do not run a downgrade.
3. Capture the exact difference list safely: restore the verified backup to a
   separate disposable database and run `python -m app.migrate adopt 0001_baseline`
   there. On drift it refuses and prints the exact differences without
   changing the live database. Do not run adoption on live just to inspect it.
4. Use the separate reviewed plans in
   [`LEGACY_DB_REPAIR_PLANS.md`](LEGACY_DB_REPAIR_PLANS.md) for the known
   legacy shapes. Those plans are documentation and planning only; no repair
   migration or repair SQL is implemented or executed. If live inspection
   shows any other drift pattern, stop and write a separate reviewed plan.
5. After an approved repair, verify the schema, data preservation, indexes,
   constraints, foreign keys, nullability and defaults again. Stamp only when
   verification finds an exact match; do not mark the database adopted until
   `check` passes.

For a disposable local database with no data that must be kept, recreating the
volume is a separate, explicitly approved destructive action. It is not part
of adoption or startup.

## 8. Migration execution

1. Ensure the backup is verified.
2. Run `python -m app.migrate upgrade head`.
3. Run `python -m app.migrate check`.
4. Confirm `python -m app.migrate current` reports head.
5. Start or restart the API and worker only after `check` passes.

A failed migration must stop the rollout. Check `current` and the error output.
PostgreSQL DDL is transactional here; a failed revision rolls back its DDL.
Do not manually stamp past a failed revision.

## 9. Pre-deployment schema check gate

Treat `python -m app.migrate check` as a required pre-deployment gate. It
fails when the database is unversioned, is not at the head revision, or does
not match the models. Docker Compose already runs the migration before API and
worker start; run `check` as the final gate before switching traffic.

API and worker startup must not run migrations. Run migrations as a separate
step, then deploy the same code revision to API and worker.

This stage documents the gate and the Compose behavior. Production pipeline
changes are not part of Stage 2A and need separate approval.

## 10. Application and worker version compatibility

- Run the migration step from the same code revision as the API and worker.
- Upgrade the schema before starting processes that expect the new revision.
- Do not run old API or worker code against a schema that has a newer,
  incompatible revision. Stop old workers before applying a breaking change,
  or use an expand/contract release that keeps both versions compatible.
- Do not enable production Celery during this rollout.
- Keep API and worker startup free of `create_all` and Alembic.

## 11. Rollback and recovery

- Before adoption: restore the verified backup if anything is wrong. The
  adoption command writes nothing until verification passes.
- After a failed adoption or migration verification: fix the cause, restore
  from backup if needed, and run the checks again. Do not force a stamp.
- After a successful adoption but before later revisions: the database is
  truthfully at the adopted revision. Continue with `upgrade head` when ready.
- After a failed later migration: check the revision and error. PostgreSQL DDL
  rolls back on failure. Fix forward with a reviewed change, or restore the
  backup with approval.
- Before any rollback that deletes data or runs a downgrade, take a fresh
  backup and get explicit approval. The baseline `downgrade()` drops all five
  tables and is for disposable development and test databases only.
- Never run `alembic downgrade` or the baseline downgrade against a real
  database. The CLI does not expose a downgrade command.

## 12. Verification checklist

- [ ] Database inventory completed.
- [ ] Backup created and restore-tested.
- [ ] Fresh or existing database identified with `current`.
- [ ] Existing matching database adopted with `adopt` only after verification.
- [ ] Drifted database refused and handled by a separate reviewed plan.
- [ ] `upgrade head` completed (if a later revision exists).
- [ ] `check` passed before traffic.
- [ ] API and worker run the same code revision.
- [ ] Row counts checked against pre-change counts.
- [ ] No volume was deleted or reset.
- [ ] Production Celery remains disabled.
