# DataLens — Architecture Decisions

## ADR-001: Hybrid temporary and persistent workspace model

- **Status:** Accepted
- **Date:** 2026-11-25

### Context

DataLens currently follows a privacy-first workflow in which users can
analyze datasets without requiring accounts or permanent storage.

The project needs a path toward saved workspaces, background processing,
and larger datasets without removing the simplicity of the existing
temporary analysis experience.

### Decision

DataLens will use a hybrid model:

1. Temporary analysis is the default.
2. Users do not need an account to use temporary analysis.
3. Users may optionally create an account and use a persistent workspace.
4. Dataset and analysis persistence requires an explicit user action.
5. The existing analysis engine will be preserved and extended
   incrementally rather than replaced.

### Temporary mode

- No account is required.
- Uploaded datasets and analysis results are temporary.
- Temporary data must have a defined expiry and cleanup policy.
- Temporary data must not silently become persistent workspace data.
- Existing share-link protections must remain in place.

### Persistent workspace mode

- Authentication is required.
- Users can explicitly save datasets and analyses.
- Workspace records must be isolated by user ownership.
- Users must be able to delete their saved data.
- Storage and retention behavior must be documented clearly.

### Proposed technical direction

- React: frontend and workspace experience.
- FastAPI: API, authentication, upload validation and job orchestration.
- PostgreSQL: users, workspace metadata and durable job records.
- Redis: background-job queue and short-lived coordination.
- Celery workers: asynchronous dataset processing.
- S3-compatible object storage: persistent datasets and generated artifacts.

Temporary job state should expire. Do not persist temporary uploads
or results merely because the infrastructure supports persistence.

### Implementation principles

- Preserve existing APIs and analysis behavior where practical.
- Preserve share_guard.py and existing privacy protections.
- Introduce authentication and storage incrementally.
- Use explicit retention, deletion and access-control rules.
- Test user isolation and temporary-data cleanup.
- Do not claim scalability without measured load and memory tests.
- Do not introduce Kubernetes without a demonstrated need.

### Rollout order

1. Audit the current implementation and establish a baseline.
2. Define dataset and analysis job lifecycle contracts.
3. Introduce asynchronous processing without breaking temporary mode.
4. Add durable workspace metadata and object storage.
5. Add authentication and strict workspace isolation.
6. Add the optional save and revisit experience.
7. Test cleanup, deletion, security and performance.

### Non-goals

- Making account creation mandatory.
- Persisting every uploaded dataset by default.
- Rewriting the existing analysis engine.
- Running unlimited concurrent analysis jobs.
- Introducing Kubernetes in the initial implementation.

## ADR-002: Anonymous per-session ownership for temporary queued data

- **Status:** Accepted
- **Date:** 2026-12-15

### Context

Queued mode stores `Dataset` and `AnalysisJob` rows, and both require an owner.
Before F-3 every queued row belonged to one shared `anonymous@datalens.local`
owner, so any caller could list every dataset and read, cancel, retry or
download another caller's job. Inline mode remains stateless and needs no
owner.

### Decision

1. Each browser gets an anonymous session cookie named `datalens_client`, set
   only on a queued write, never on a read and never in inline mode.
2. The cookie carries a random 256-bit token. The owner id is derived with
   SHA-256 from a fixed prefix and the token; the token itself is never stored
   in the database, logs or responses.
3. The owner is an internal `User` row with an
exact `anon-<owner_id>@anonymous.invalid` address and a password hash no
password can match. It is not an account. An existing row that does not meet
both requirements is never reused; `ensure_owner()` fails closed.
4. The cookie is `HttpOnly`, `SameSite=Lax`, host-only, and `Secure` on HTTPS.
   `DATALENS_COOKIE_SECURE` can force `always` or `never`; `auto` trusts
   `X-Forwarded-Proto` only through the declared `DATALENS_TRUSTED_PROXIES`
   count.
5. Session lifetime is `DATALENS_CLIENT_SESSION_HOURS` (default 24 hours),
   enforced on the server from `User.created_at`. Replaying an expired token
   does not restore access; a new queued write mints a new session.
6. `GET /api/datasets`, `GET /api/datasets/{dataset_id}`,
   `GET /api/jobs/{job_id}`, `GET /api/jobs/{job_id}/download`,
   `POST /api/jobs/{job_id}/cancel` and `POST /api/jobs/{job_id}/retry` are
   scoped to the session owner. Foreign or missing sessions get the same `404`
   as a real miss. Cancel and retry include the owner in the write predicate.
7. Rows under the legacy shared `anonymous@datalens.local` owner fail closed:
   they are not derivable from any token and stay inaccessible. They are not
   deleted.
8. The cookie is a pseudonymous session key. No IP address, user agent,
   fingerprint, referrer or analytics identifier is stored.

### Consequences and limits

- Clients that use queued mode must keep a cookie jar; a client that drops the
  cookie cannot poll the job it created. Retention still removes the objects.
- The session lifetime (24 hours), published queued-job window (72 hours) and
  finished-job retention (24 hours after completion) are different windows and
  were not changed by this decision.
- There is no server-side token revocation, no anonymous-owner cleanup yet
  (Stage 4), and CSRF protection relies on `SameSite=Lax`. Anonymous `User`
  rows can remain if a queued publish fails after the owner row is written.
- This decision does not make production Celery ready; F-2, F-4 and F-7 stay
  open and production Celery stays disabled.

## ADR-003: Alembic baseline with verified stamping for existing databases

### Context

The schema was created by `create_all`, which cannot alter an existing table.
The models already drifted once (`users.is_active`, `share_links` columns and
index, `secret_values`), so an existing database cannot be assumed to match the
current models.

### Decision

- Use a conventional root `alembic.ini` and `migrations/` layout. `env.py`
  reads the URL through `app.database.db_url()`; no credential lives in config
  or logs.
- `0001_baseline` explicitly creates the five current model tables and is the
  only revision. It contains no legacy repair and no deferred table.
- `python -m app.migrate` keeps one CLI: `upgrade`, `current`, `history`,
  `check`, `stamp`. A fresh empty database may `upgrade head`. An existing
  database with no `alembic_version` table is refused by `upgrade`.
- `stamp` compares the live schema (tables, columns, types, nullability,
  defaults, primary keys, CHECK constraints, index semantics including
  uniqueness, order, direction, NULL ordering, collation, predicates and
  dialect options, unique rules with dialect options, and foreign keys with
  constrained columns, referenced schema/table/columns, delete/update actions,
  match, deferrability and initial ordering) with `Base.metadata` and refuses
  any difference before writing the version row. PostgreSQL index-column
  collation is read from `pg_catalog` (`indcollation`) and compared with the
  column's declared/default collation. Uninspectable indexes or constraints
  fail closed. It must be run explicitly after review; it is never automatic.
- CLI configuration and engine creation run inside controlled error handling:
  malformed or unreachable URLs return a non-zero exit code with a redacted
  message and no traceback, and any created engine is disposed.
- Baseline downgrade exists for disposable development/test databases only
  and destroys all five tables.
- `create_all()` stays temporarily for existing test fixtures; API and worker
  startup do not run migrations.

### Consequences

- Drifted pre-`691d48f` or pre-`803e2e8` databases are refused rather than
  silently upgraded; repairing them needs a separate reviewed migration.
- PostgreSQL and SQLite use the same JSON/JSONB variant. PostgreSQL-shaped
  tests cover the reflection helpers, and live PostgreSQL 16 migration tests
  pass in the dedicated CI job.
- Existing-database adoption and legacy repair stay open F-7 work.

## ADR-004: Verified adoption of pre-Alembic databases

- **Status:** Accepted
- **Date:** 2026-12-21

### Context

Databases created before Alembic have application tables but no
`alembic_version` table. Running `upgrade head` on them refuses, which stops
the Docker Compose `api` and `worker` services because they wait for the
`migrate` service. Automatically stamping those databases would hide schema
drift. Adding a second revision while `stamp` only accepts head would also
make later adoption harder: an old database could no longer be stamped at
`0001_baseline`.

### Decision

1. Add `python -m app.migrate adopt <revision>` as the explicit adoption
   command. `stamp <revision>` remains a compatibility alias.
2. Resolve the expected schema for the named revision by replaying the
   migration scripts from base through that revision into metadata. This keeps
   `0001_baseline` verifiable after later revisions exist. A migration
   operation that cannot be replayed fails closed; verification is never
   weakened.
3. Compare the complete live schema against the expected revision metadata
   using the existing strict checks. Stamp only on an exact match. Adoption
   writes only `alembic_version`; it never creates, drops, changes or repairs
   application tables.
4. Keep `upgrade head` fail-closed for existing unversioned databases by
   default. The opt-in `DATALENS_MIGRATE_ADOPT_REVISION` setting allows a
   Compose start to run the same verified adoption before `upgrade head`. It
   is empty/disabled by default and cannot skip verification.
5. Drifted legacy schemas are refused with exact differences. Legacy repair
   is a separate reviewed plan with backup and restore checks; Stage 2A does
   not create a repair migration or execute destructive repair.
6. API and worker startup do not run migrations. Production Celery stays
   disabled.

### Consequences

- Docker Compose fresh databases still run `upgrade head`. Existing matching
  volumes can use explicit adoption, or the opt-in one-start setting after a
  backup.
- Historical `79ecdf3` and `691d48f` schemas are not compatible with the
  baseline and are refused. Schemas created from `803e2e8` onward match the
  baseline only if live verification finds no differences.
- Future revisions must keep migration operations replayable for adoption
  targets, or adoption of that revision fails closed until replay support is
  added.
- Production pipeline schema gating and Stage 2B remain separate work.

## ADR-005: Read-only schema verification for named revisions

- **Status:** Accepted
- **Date:** 2026-12-25

### Context

`adopt` verifies a schema and stamps it on an exact match. Operators also need
to inspect any database, including live production databases, without writing
`alembic_version` or changing schema or data. Inspection must use the same
strict comparison and the same named-revision replay as adoption so the two
commands cannot disagree.

### Decision

1. Add `python -m app.migrate verify <revision>` with the same revision replay
   and strict `schema_differences` comparison used by adoption and `check`.
2. Use a read-only database connection: SQLite URI `mode=ro` plus `PRAGMA
   query_only` on every connection; PostgreSQL connections with
   `default_transaction_read_only=on`. Fail closed if read-only state cannot be
   confirmed or the dialect is unsupported.
3. Never call Alembic write commands, never write `alembic_version`, never
   create, drop or alter schema objects, and never modify application data.
   Migration replay builds metadata only and fails closed on unsupported
   operations.
4. Return 0 only for an exact match; return non-zero for drift, invalid
   revisions, replay limitations or inspection errors. Redact database
   passwords from all output.
5. Keep `adopt` and `upgrade` safety rules and Compose defaults unchanged.

### Consequences

- Operators can capture exact drift differences on live databases read-only.
- SQLite in-memory databases and other dialects are refused by `verify`
  instead of using a writable connection.
- Legacy repair remains a separate reviewed plan; `verify` does not repair.

## ADR-006: Opt-in Redis shared rate-limit backend with fail-closed outages

### Context

The PR #15 limiter keeps per-client and global sliding-window counters in each
API process. Multiple API processes or instances therefore each allow the full
budget. A shared store is needed to enforce one budget across processes, but
Redis is not currently part of the production deployment (Render has no Redis
service), and the application must not assume Redis is available.

### Decision

1. Keep the existing in-memory limiters as the default `memory` backend and
   preserve their settings, middleware ordering, trusted-proxy client key and
   `429` response shape.
2. Add opt-in `redis` backend limiters. Each check is one atomic Lua script that
   prunes by Redis `TIME`, checks the per-client and global budgets together,
   records only allowed requests, maintains a bounded client index and sets TTLs
   on every key. Keys are namespaced and include a hash tag.
3. Validate Redis configuration at startup. Missing or invalid configuration
   fails startup; Redis connection or script errors at runtime fail closed with
   `503`, `Retry-After` and a generic detail. Do not fall back to memory and do
   not allow unlimited requests. Keep a short per-process retry delay so the
   process recovers automatically.
4. Do not change Render or production deployment configuration. Enable Redis in
   local Compose on a dedicated logical database; leave `.env.example` on memory.
   A production Redis service and setting change need separate approval.
5. Test against a real Redis server (single database, disposable key prefixes,
   two real API processes, real timeout and recovery); mocked Redis does not
   count as distributed evidence.

### Consequences

- Deployments with Redis configured get shared per-client and global budgets.
- Deployments without Redis keep the previous per-process behavior, including
  Render, until a production Redis dependency is approved.
- With Redis enabled, the rate-limited endpoints depend on Redis availability;
  an outage refuses those requests rather than letting them through.
- The implementation uses one Redis endpoint and does not provide Sentinel,
  cluster failover or persistence guarantees. Redis data loss resets windows.

## ADR-007: In-process low-cardinality rate-limit metrics and separate readiness

### Context

PR #16 introduced the opt-in Redis rate-limit backend, fail-closed `503`
behavior and a per-process circuit breaker, but had no operational metrics,
structured logs or dependency-readiness signal. The project has no Prometheus
or other monitoring stack, uses standard-library logging, and keeps a minimal
dependency list. Production Render is still on the memory backend, with no
approved production Redis service.

### Decision

1. Keep metrics in-process in `app/rate_limit.py` through a small thread-safe
   registry. Use only fixed label vocabularies (backend, limiter role, outcome,
   safe error category, operation, transition). Never accept client keys, IPs,
   headers, paths, Redis URLs, credentials or exception messages as labels.
2. Emit structured operational logs on logger `app.rate_limit` for rejections,
   fail-closed responses, Redis failures, initialization failures, client-index
   exhaustion and circuit transitions. Do not log successful requests. Log only
   fixed safe fields.
3. Keep `GET /api/health` as a pure liveness check that never touches Redis.
   Add `GET /api/health/ready` for dependency readiness with backend, Redis
   reachability, circuit state, safe error category and operational status
   (`200`/`503`), and `GET /api/health/metrics` for the JSON metrics snapshot.
4. Readiness uses a read-only Redis `PING` (no limiter script, no budget spend,
   no key writes, no circuit mutation). Health routes are GET-only and are not
   rate-limited. A half-open circuit whose cooldown elapsed reports ready when
   the ping succeeds so readiness does not block recovery traffic.
5. Do not add Prometheus or another monitoring dependency. Expose the bounded
   JSON snapshot through the existing app instead. External scraping or alerting
   infrastructure is a separate decision.

### Consequences

- Metrics and logs are per process, reset on restart and are not aggregated
  across API workers. There is no metrics history or alerting.
- `/api/health/ready` adds one read-only Redis check per call, bounded by the
  configured Redis timeout, only when a Redis limiter backend is configured.
- Existing `429`/`503` client responses, `/api/health` liveness behavior,
  thresholds and production configuration are unchanged.
- Adding Prometheus metrics, a scrape endpoint or production Redis still needs a
  separate infrastructure and approval decision.

## ADR-008: Operator bearer token for metrics and strict startup validation

### Context

`GET /api/health/metrics` from ADR-007 was readable without authorization.
Rate-limit configuration also used forgiving fallbacks for share/compute
windows and thresholds, so a bad value could silently change from the intended
setting. There is no account system, API gateway auth, or monitoring provider
in the repository.

### Decision

1. Protect only `GET /api/health/metrics` with a single operator bearer token
   from `DATALENS_METRICS_TOKEN`. The token is environment-based, 32 to 512
   visible ASCII characters with no spaces, validated at startup, never stored
   in `RateLimitConfig`, never logged, and compared with
   `hmac.compare_digest`. No external authentication framework is added.
2. Fail closed on the endpoint: an unset or invalid token returns `503`; missing,
   malformed, or wrong authorization returns `401` with
   `WWW-Authenticate: Bearer`. Successful responses include
   `Cache-Control: no-store`. Liveness and readiness remain public and do not
   depend on this token.
3. Validate every rate-limit setting at startup and reject bad values instead
   of falling back. Preserve the `memory` default and Redis fail-closed runtime
   behavior. Error messages name the setting and never print values, URLs, or
   credentials. A valid Redis URL with the `memory` backend stays accepted so
   the Compose opt-out keeps working; a malformed URL is rejected.
4. Keep alert rules vendor-neutral in
   `docs/RATE_LIMIT_OPERATIONS_RUNBOOK.md`. Do not add a provider or claim alert
   delivery until a collector, destination, owner, and production secrets are
   configured and tested.

### Consequences

- Operators need a shared secret before metrics can be scraped. Rotating it
  requires a coordinated update of the deployment and collector.
- A missing or invalid token disables metrics but keeps liveness and readiness
  working. There is no per-operator identity or audit trail for metrics reads.
- Previously ignored bad rate-limit values now stop startup. Defaults and the
  memory/Redis behavior are unchanged.
- Alert rules are documentation only. Monitoring history, provider setup, alert
  delivery, owner assignment, and production Redis remain separate operational
  gates.

## ADR-009: Local load and failure-drill tools separate from ordinary CI

### Context

The Redis rate limiter needed repeatable load measurements, concurrent
multi-process budget checks and controlled Redis failure drills. Running
duration-based load or destructive drills inside the ordinary pytest job would
make CI slower and timing-sensitive, while the existing backend CI job already
provides a real Redis 7 service.

### Decision

1. Keep repeatable load scenarios and Redis failure drills as standalone local
   scripts (`scripts/rate_limit_load_test.py`,
   `scripts/rate_limit_failure_drills.py`, shared helpers in
   `scripts/load_harness.py`). They start their own loopback Redis (no
   persistence) and uvicorn API processes, use synthetic payloads and unique
   key prefixes, and never contact Render or any external service.
2. Put only a small deterministic subset in `tests/`
   (`tests/test_rate_limit_load_resilience.py`): fixed-count concurrent shared
   budget checks across two API processes, process restart with Redis available,
   counter expiry/recovery and fail-closed startup. These run in the existing
   backend CI job against its Redis 7 service.
3. Report local baseline numbers as measured local results only, with hardware,
   versions, concurrency and limitations documented in
   `docs/RATE_LIMIT_LOAD_AND_FAILURE_TESTS.md`; make no production capacity
   claim. Keep production Render, Redis, secrets, thresholds, retention and
   deployment configuration unchanged.

### Consequences

- CI gains about 25 seconds of deterministic real-Redis multi-process checks,
  without adding a workflow or load runner. Throughput numbers vary between
  runs on the shared 2-vCPU VM; reproducibility comes from the commands and
  measured method, not from fixed RPS assertions.
- Larger load and failure drills remain manual, require a local Redis 7 binary
  and are not a merge gate. They should be rerun when limiter logic, Redis
  scripts or protected endpoints change.
- Failure drills cover stopped Redis, client pause, empty restart, ACL-denied
  commands and client-index exhaustion; Sentinel, Cluster, replication and
  multi-host network faults remain out of scope.

## ADR-010: Share quota locking and post-commit object deletion

### Context

Database-backed share creation checked quotas and evicted rows without a lock,
so concurrent API requests could both consume the same slot. Eviction and
revocation also deleted stored objects before the database transaction
committed; a rollback could leave a committed row pointing at a missing object.
A durable cleanup outbox would be a larger architectural change outside the
focused Phase 6 M-2 fix.

### Decision

1. Serialize share creation, expired-row pruning, per-client/global eviction,
   dead-row cleanup and revocation with one transaction-scoped PostgreSQL
   advisory lock (`SHARE_LOCK_KEY`, separate from job admission). SQLite uses a
   process lock plus `BEGIN IMMEDIATE` for tests and single-process development.
   Quota values and eviction ordering are unchanged.
2. Commit database row changes first. Collect affected object URIs and delete
   them only after a successful commit. Before deletion, skip any URI still
   referenced by another non-revoked committed share.
3. Treat deletion as best effort: catch storage and reference-check failures so
   committed database state stays valid. Do not add a durable outbox or claim
   guaranteed eventual deletion in this phase. Repeated cleanup calls are
   idempotent. A pre-commit failure removes the new unreferenced object; an
   ambiguous commit failure leaves the new object in place.

### Consequences

- Concurrent API processes cannot exceed the configured share quota, and a
  rolled-back transaction cannot delete an object still referenced by a
  committed share.
- A storage deletion failure can leave an orphan object with no automatic
  retry. A durable cleanup record or reconciliation job remains future work.
- SQLite locking provides single-process development/test behavior; PostgreSQL
  is the multi-process target. No quota/retention default or deployment setting
  changes.

### Phase 8.1 hardening note

- `_locked_share_session()` yields only the session and takes an optional
  commit-state object; the SQLite process lock and session close are released
  in nested `finally` blocks. The post-commit reference check is one targeted
  JSON-`uri` query per object and runs after the lock is released, which is
  safe because the API never reuses a share object URI across shares. Object
  reads and deletes never run while the share quota lock or a database
  transaction is open. Cleanup remains best effort with no outbox or retry.
