# DataLens — Known Issues

Last reviewed: 2027-01-02

This file records confirmed unresolved problems and residual limits. It is not a
production-readiness claim.

## Resolved audit priorities (2026-12-25)

- **F-2 — Job admission cap implemented.** New uploads and retries count queued
  plus processing jobs and enforce a global cap (default 100) and a per-owner cap
  (default 10), configurable with `DATALENS_MAX_OUTSTANDING_JOBS_GLOBAL` and
  `DATALENS_MAX_OUTSTANDING_JOBS_PER_OWNER`. Over-cap requests answer `429` with
  `Retry-After`. The count, admission decision and insert/reset share one locked
  transaction (PostgreSQL advisory lock; SQLite process lock and
  `BEGIN IMMEDIATE`).
- **F-4 — Row-before-object-before-publish ordering implemented.** Dataset and
  job rows commit before any object is written, and the task is published only
  after the objects exist. A storage or publish failure removes the rows, any
  written objects, and a newly created owner row.

## Open production gates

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
- **Production Celery remains disabled.** F-2 and F-4 are addressed, but
  production Celery stays off until production use is approved and the remaining
  F-7 gates are closed as required. The queue configuration was not changed.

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
- **Owner row cleanup on refusal.** A refused upload or retry (admission cap,
  storage failure or publish failure) removes a newly created anonymous owner
  row. An accepted job that later fails, is cancelled or is pruned keeps its
  owner row because that row owns the job and dataset records.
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
- The default rate-limit backend is still in memory per process; multiple
  workers or instances each keep their own per-client and global counters. Set
  `DATALENS_RATE_LIMIT_BACKEND=redis` and `DATALENS_RATE_LIMIT_REDIS_URL` to share
  counters across processes. Production Render has no approved Redis service and
  keeps the memory backend; no production deployment configuration was changed.
- Redis-backed limits fail closed: Redis unavailable, timeout or an invalid
  reply answers protected requests with `503` and `Retry-After`. This makes the
  rate-limited endpoints depend on Redis availability. There is no fallback to
  memory and no silent unlimited mode.
- Redis-backed counters use one Redis endpoint and Lua scripts, with server
  `TIME` and per-key TTLs. Sentinel, cluster failover, replication guarantees and
  Redis persistence are outside this implementation. A Redis restart or data
  loss resets the sliding windows (rate limits may briefly allow a fresh budget).
- The Redis client index is bounded by `DATALENS_RATE_LIMIT_MAX_CLIENTS`; new
  clients over the cap receive `429` rather than creating unbounded keys. This
  can refuse new legitimate clients during an address-rotation attack until old
  windows expire; the global budget still applies.
- Memory-backed rate-limit counters reset on process restart. Queued job caps
  return `429` with a short `Retry-After` without predicting when a queued job
  will finish.
- Job admission caps are cross-process on PostgreSQL (transaction-scoped
  advisory lock). On SQLite the lock is in-process plus `BEGIN IMMEDIATE`; that
  backend is for tests and single-process development.
- Rate-limit metrics and logs are in-process per worker. Metrics reset on
  restart, are not aggregated across API processes and are not scraped by
  Prometheus or another monitoring system. `GET /api/health/metrics` exposes only
  the current process's bounded JSON snapshot and requires an operator bearer
  token from `DATALENS_METRICS_TOKEN`. If the token is unset or invalid the
  endpoint fails closed with `503`; missing, malformed, or wrong authorization
  returns `401`. Liveness and readiness stay public. No extra monitoring
  dependency was added.
- Alert definitions and the incident runbook are documented in
  `docs/RATE_LIMIT_OPERATIONS_RUNBOOK.md`. No alert provider, collector,
  destination, or delivery path is configured or tested; no alert is actively
  sent. Alert thresholds are suggestions until a real monitoring system and an
  operational owner exist.
- `GET /api/health/ready` runs a read-only Redis `PING` bounded by the Redis
  timeout when a Redis backend is configured. It answers `503` while Redis is
  unreachable or the circuit is open, while `GET /api/health` remains a pure
  liveness check with `200` and no Redis call. Circuit state is per process.
  Health checks do not run limiter scripts and do not spend rate-limit budgets.
- Rate-limit operational logs contain fixed event fields only. There is no
  per-client audit trail. Liveness, readiness, and the protected metrics
  endpoint expose only fixed backend/circuit/metric fields without URLs,
  credentials or client identifiers.
- Existing pandas/`dateutil` timestamp-inference warnings in
  `app/column_detector.py` and `app/semantic_roles.py` remain; they do not fail
  tests.

## Rate-limit load and failure-drill limits (2026-12-29)

- The measured load baseline is local loopback only (2-vCPU shared VM, load
  generator and API in the same VM, synthetic small compute payloads). It is not
  a production capacity, multi-host throughput or latency guarantee. See
  `docs/RATE_LIMIT_LOAD_AND_FAILURE_TESTS.md`.
- The full load and failure-drill scripts manage their own local Redis and API
  processes and are not run in CI. CI runs only the deterministic 5-test subset
  in `tests/test_rate_limit_load_resilience.py`. A local `redis-server` binary
  is required to reproduce the load and drill runs.
- Failure drills cover stopped Redis, client pause/timeout, empty restart,
  ACL-denied script commands and client-index exhaustion. They do not cover
  packet loss, DNS failure, TLS errors, disk failure, Sentinel/Cluster failover
  or multi-host network partitions; those features are not implemented.
- Redis command latency is reported as the server-side average from `INFO
  commandstats` and as bucket-approximate in-process histogram percentiles that
  include waiting inside the API process. No exact server-side percentile log is
  kept; the 1 ms latency-monitor threshold recorded no events during the
  measured runs.
- A Redis restart without persistence loses counters and restores a fresh
  budget (verified in drill E). Redis remains a single endpoint with no
  Sentinel, Cluster, replication or persistence guarantee in this project.

## Phase 7 hardening resolved limits (2027-01-01)

- **H-6 — Storage configuration fails fast.** An unset/empty
  `DATALENS_OBJECT_STORAGE_URL` still selects local disk. A non-empty malformed
  or unsupported URL, invalid bucket/prefix, or invalid `AWS_ENDPOINT_URL_S3`
  now raises `StorageConfigurationError` at API, worker and migration startup
  instead of silently selecting local storage. Errors do not echo URLs or
  credentials. Real S3/S3-compatible provider store/read/delete was not
  verified; tests use mocked S3 clients plus configuration/readiness checks.
- **H-5 — Database controls and dependency-aware readiness.** PostgreSQL has
  validated connect, pool and server-side statement/lock/idle-in-transaction
  timeout settings; SQLite keeps SQLite-only options. Readiness checks only
  the dependencies required by the selected mode, uses bounded probes, returns
  fixed safe categories, and keeps liveness independent. S3 readiness uses a
  bounded `HeadBucket`, which requires bucket head permission and was not
  tested against a real provider. Readiness database pool-exhaustion coverage
  is unit-level; real PostgreSQL tests run in CI.
- **M-1 — Retry attempt timestamp.** Queued-job staleness uses the current
  attempt's `attempt_queued_at` config timestamp; retries reset it
  transactionally and `created_at` is preserved. Existing rows without the key
  fall back to `created_at`. No schema migration was required.

## Phase 8 resolved limits (2027-01-02)

- **M-2 — Share transaction and quota race.** Database-backed share creation,
  eviction and dead-row cleanup now run under one transaction with a
  transaction-scoped PostgreSQL advisory lock (separate key from job admission)
  or a SQLite process lock plus `BEGIN IMMEDIATE`. Concurrent API processes
  cannot both consume the same quota slot, and existing quota values and
  eviction order are unchanged.
- **Delete-before-commit fixed; cleanup remains best effort.** Object deletion
  runs only after the database transaction commits and skips objects still
  referenced by another non-revoked committed share. Rollback leaves committed
  rows and objects intact. Pre-commit failures remove the new unreferenced
  object; an ambiguous commit failure leaves the new object in place. A storage
  deletion failure or post-commit reference-check failure leaves committed
  state intact but can leave an orphan object. The post-commit shared-reference
  check runs after the quota lock is released, so it is a best-effort guard;
  the API creates a unique object URI per share, so no concurrent API request
  can add a shared reference to a URI being deleted. There is no durable cleanup
  record, outbox or automatic retry, so guaranteed eventual object deletion is
  not claimed. A repeated cleanup call is safe and idempotent.

### Phase 8.1 review hardening (2027-01-02)

- Lock helper now yields only the session and releases the SQLite process lock
  even if session close fails; no nested locking or storage calls under the
  quota lock. Post-commit reference lookup is one targeted SQL query per URI
  and `get_share` reads object storage after its database session closes.
- Added deterministic SQLite tests for concurrent revocation and creation,
  expiration cleanup during eviction, shared-reference survival on eviction,
  reference-check failure, and a commit that succeeds then raises. Added real
  PostgreSQL 16 tests for rollback preserving committed objects, storage
  deletion failure, and multi-process revocation with creation. Cleanup
  remains best effort; the orphan-object limit is unchanged.

## Remaining Phase 6 findings (not addressed in Phases 7-8)

These are still open and are not resolved by the fixes above:

- **High:** H-1 no automated backup/restore or RPO/RTO verification; H-2 Render
  demo topology (single process, no durable database/Redis/object storage,
  memory-only shares); H-3 durable cleanup and metadata retention gaps
  (anonymous rows not pruned, cleanup best-effort); H-4 queue recovery gaps
  beyond the stale sweep (no full reconciliation or Celery retry architecture).
- **Medium:** M-3 no accounts/token revocation; M-4 missing job status/date indexes and
  `lazy="selectin"` fan-out; M-5 upload memory limits; M-6 frontend upload
  error handling and job link lost on reload; M-7 alert delivery/monitoring
  not configured; M-8 `xlsx` dependency advisories; M-9 migration concurrency
  lock missing; M-10 historical baseline CI backend failure was not reproduced
  locally (real-Redis suites pass) and must be confirmed on the new PR CI.
- **Low:** L-1 headers/CSRF hardening; L-2 SQLite foreign-key pragma at
  runtime; L-3 UI/backend format mismatch; L-4 CSV formula injection; L-5
  localStorage snapshots; L-6 accessibility; L-7 unpinned Python dependencies;
  L-8 import-time body cap; L-9 missing external/failure integration tests.

Phases 7 and 8 do not make DataLens production-ready.
