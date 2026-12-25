# DataLens — Known Issues

Last reviewed: 2026-12-21

This file records confirmed unresolved problems and residual limits. It is not a
production-readiness claim.

## Open production gates

- **F-2 — No cap on outstanding jobs.** A client can create an unbounded number
  of queued jobs. Owner checks limit cross-session access but are not a rate
  limit.
- **F-4 — Object written before the row is committed.** A queued upload's
  object is written before its job row commits.
- **F-7 — Versioned migrations (Stage 1 and Stage 2A).** Alembic baseline
  `0001_baseline` and the `python -m app.migrate` CLI are in place. `verify`
  compares the live schema with a named revision through a read-only
  connection and never writes or stamps. `adopt` (and its `stamp` alias)
  replays the migration chain to a named revision and verifies the complete
  live schema before stamping. `upgrade` still refuses
  an existing database with no `alembic_version` table unless the explicit
  `DATALENS_MIGRATE_ADOPT_REVISION` setting names a revision; that setting does
  not bypass verification. Verification refuses drift, including CHECK
  constraints, index semantics (direction, NULL ordering, collation,
  predicates and dialect options), unique-constraint options and foreign-key
  options, and fails closed for expression or uninspectable indexes and
  constraints or migration operations that cannot be replayed. The Docker
  Compose `migrate` service keeps `upgrade head` as the default; existing
  unversioned volumes require explicit adoption after a backup. Still open:
  legacy schema repair migrations for drifted pre-`803e2e8` databases,
  production pipeline schema gating, and F-7 Stage 2B (`client_sessions`).
  No real existing database was inspected or changed in Stage 2A.
- **Production Celery remains disabled.** Do not enable it until F-2 is
  resolved, the F-3 ownership work has passed review, and production use is
  approved.

## F-3 residual limits (anonymous session ownership)

Implemented on the feature branch and covered by tests. These limits remain:

- **Retention windows differ.** Session lifetime is 24 hours
  (`DATALENS_CLIENT_SESSION_HOURS`), a published queued job may wait up to
  72 hours (`DATALENS_STALE_PUBLISHED_QUEUED_HOURS`), and a finished job's
  objects are retained for 24 hours after completion
  (`DATALENS_RETENTION_HOURS`). Defaults were not changed.
- **No server-side token revocation.** A copied cookie stays valid until its
  server-side expiry. Clearing it in the browser does not revoke the session.
- **Anonymous rows are not pruned.** Anonymous `User` rows, dataset rows and
  job rows are not deleted after expiry or retention. Stage 4 cleanup is not
  implemented. Expired data stays inaccessible but occupies storage.
- **Orphan owner row.** A queued publish failure after the owner row is
  written can leave an anonymous `User` row with no job.
- **CSRF relies on `SameSite=Lax`.** No `Origin` or `Sec-Fetch-Site` check is
  implemented for cookie-authenticated state-changing requests.
- **Legacy rows stay inaccessible and undeleted.** Rows under the old shared
  `anonymous@datalens.local` owner fail closed and are not reachable from any
  session. Their objects still follow the existing sweep and retention rules.
- **Clients must keep a cookie.** A queued-mode client that drops the session
  cookie cannot poll or download the job it created. Jobs are still cleaned up
  by retention.
- **Inline mode stays stateless.** No cookie or owner row is created in inline
  mode, so an inline analysis has no server-side ownership record.

## Operational limits

- Share links default to the in-memory store; a restart, spin-down or redeploy
  ends them unless `DATALENS_SHARE_STORE=database` is used.
- The share rate limiter is in memory per process; multiple workers each keep
  their own counter.
- Existing pandas/`dateutil` timestamp-inference warnings in
  `app/column_detector.py` and `app/semantic_roles.py` remain; they do not fail
  tests.
