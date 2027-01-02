# DataLens — Project Status

Last reviewed: 2026-12-26

## 1. Project overview

DataLens is a universal dataset intelligence platform built with React
and FastAPI. It analyzes datasets across multiple domains and produces
KPIs, visualizations, findings, weak points, data-quality assessments,
statistical relationships and narrative explanations.

## 2. Current verified architecture

### Backend
- FastAPI application.
- Python-based dataset analysis pipeline.
- Semantic column-role detection and dataset understanding.
- Domain-specific analyzer architecture.
- Analysis planning and chart execution.
- Findings, weak-point detection and story generation.
- Data quality and correlation analysis.
- Existing share-link, rate-limit and request-body protection modules.
- Anonymous per-session ownership for queued datasets and jobs
  (`app/client_session.py`), with owner checks in the dataset and job
  endpoints and server-side session expiration.

### Frontend
- React application.
- Dashboard and multi-session analysis experience.
- Interactive charts, findings, weak points and data-quality panels.
- Share-link and export functionality documented in the handoff.

### Deployment
- Render deployment configuration exists.
- GitHub main branch is the shared source of truth.
- Repository: https://github.com/sudharshan141020/Data_Lens

## 3. Infrastructure audit

Audited on 2026-11-25 using dependency and Python-source searches.

| Capability | Audit result |
|---|---|
| FastAPI | Present |
| PostgreSQL / SQLAlchemy | No implementation found in audit |
| Redis | No implementation found in audit |
| Celery | No implementation found in audit |
| S3-compatible storage | No implementation found in audit |
| Authentication / JWT | No implementation found in audit |
| Persistent workspaces | No implementation found in audit |
| Dedicated background job APIs | No implementation found in audit |

These results describe the searches performed, not an exhaustive
proof that no related code exists.

## 4. Product direction

Accepted architecture decision: ADR-001 in DECISIONS.md.

DataLens will follow a hybrid model:

- Temporary analysis is the default.
- Account creation is optional.
- Users can explicitly save datasets and analyses in persistent
  workspaces.
- Temporary data must not silently become permanent.
- Persistent workspace data must be isolated by user ownership.
- Existing privacy and share-link protections must be preserved.

## 5. Existing capabilities

The existing handoff documents the following capabilities:

- Multi-domain dataset understanding and analysis.
- Domain-specific analyzers.
- Dynamic analysis planning and chart selection.
- Findings and weak-point recommendations.
- Narrative story generation.
- Data-quality analysis.
- Correlation significance and multicollinearity analysis.
- Share links with expiry, revocation and rate limits.
- Request-body limits and upload protections.
- Anonymous session ownership for queued datasets and jobs, with fail-closed
  access for legacy shared-owner rows (F-3).
- Global dashboard search and export features.

These are documented existing capabilities. Their verified test
counts are recorded in section 10.

## 6. Historical test baseline

HANDOFF.md records the following results as of 2026-11-06:

- Backend: 372 pytest tests.
- Frontend: 443 Vitest tests.
- End-to-end: 13 Playwright tests.
- Additional opt-in tests.

Do not treat these as current test counts; the counts verified on
`develop` on 2026-11-28 are in section 10.

## 7. Scalability direction

Long-term goal: support large datasets, including datasets exceeding
one million rows, through measured and controlled processing.

Proposed infrastructure:

- PostgreSQL for users, workspace metadata and durable job records.
- Redis for job queueing and coordination.
- Celery workers for asynchronous analysis.
- S3-compatible object storage for persistent datasets and artifacts.
- FastAPI for job lifecycle and workspace APIs.

No dataset-size or concurrency target is considered achieved until
validated through repeatable load, memory and correctness tests.

## 8. Prioritized roadmap

### Phase 1 — Baseline and design
- [ ] Re-run backend, frontend and end-to-end tests.
- [ ] Measure current upload and analysis memory usage.
- [ ] Audit upload lifecycle and temporary data cleanup.
- [ ] Define dataset and analysis job lifecycle contracts.
- [ ] Define temporary versus persistent data boundaries.

### Phase 2 — Asynchronous processing
- [ ] Introduce job submission and status APIs.
- [ ] Add controlled background worker execution.
- [ ] Preserve existing temporary analysis behavior.
- [ ] Add cancellation and failure handling.
- [ ] Test concurrent submissions and resource limits.

### Phase 3 — Optional persistence
- [ ] Introduce PostgreSQL metadata models.
- [ ] Add S3-compatible object storage.
- [ ] Implement explicit save and delete operations.
- [ ] Define retention and cleanup policies.

### Phase 4 — Accounts and workspaces
- [ ] Implement authentication.
- [ ] Enforce workspace ownership and data isolation.
- [ ] Add saved datasets and analyses.
- [ ] Add the optional workspace experience to the frontend.

### Phase 5 — Scale and reliability
- [ ] Benchmark representative large datasets.
- [ ] Test worker failure and job recovery.
- [ ] Test storage cleanup and deletion.
- [ ] Test authorization and share-link security.
- [ ] Document measured limits and operational costs.

## 9. Working rules

- Read AGENTS.md before implementation.
- Read HANDOFF.md and relevant CHANGELOG.md sections.
- Preserve working features and API contracts.
- Make incremental, testable changes.
- Update this document when project status changes.
- Record architecture decisions in DECISIONS.md.
- Record confirmed unresolved issues in KNOWN_ISSUES.md.
- Never claim tests or benchmarks passed without running them.

## 10. Phase work — 2026-11-28

### Completed: Phase 1 test cleanup (merged as PR #1)

`develop` reached `575ec68a` with the merge commit for PR #1 from `freebuff/phase1`. Phase 1 removed two obsolete
tests (the "four uploads run four analyses at once" concurrency test and the "body is parsed and validated
before the budget is spent" test), kept the rest of the rate-limit suite, added a share-cache regression
test, and ignored the test runner's `.logs/` directory. No application code changed.

### Merged: Phase 2 share-create rate limiting (PR #2)

Merge commit `651a0630` on `develop`, from branch `phase/2-rate-limit` (based on `575ec68a`).
Implementation commit `67c87ed` ("Spend the share-create budget before FastAPI reads the body"),
plus a documentation commit.

- New `ShareCreateRateLimitMiddleware` (`app/rate_limit.py`), pure ASGI and registered after
  `BodySizeLimitMiddleware`, so it is the outermost of the two: an over-budget `POST /api/share` is answered
  429 without its body being read — not by the router, not by the size cap.
- Expected order of refusals: 429 (budget) before 422 (validation) and before 413 (size cap).
- `create_share_link` no longer calls the limiter; `GET /api/share/{token}` keeps its handler-level limiter.
- The 429 body, `Retry-After` and the client key are unchanged.

**Verification at the time (2026-11-27).** Focused rate-limit, body-limit and share-cache tests: 46 passed. Full
backend suite: 489 passed, 11 pre-existing pandas/`dateutil` warnings, no failures. That 489 is a historical count:
PR #3 later added nine trailing-slash tests, so the current count is higher (see "Latest verified tests" below).
Real uvicorn 0.54.0 over TCP
(httpx2, `curl`, raw socket; budget 3 per 5 s, 1 MB body cap) returned 200 and 413 under budget and
`429` with `retry-after: 5` over budget for normal, malformed, oversized, 6 MB `Content-Length` and 6 MB
chunked posts. No connection reset, EPIPE or hang, including a client that kept uploading 8 MB after the
429; the window refilled to 200, the read endpoint stayed unaffected, and 10 simultaneous posts gave
exactly 3 × 200 and 7 × 429.

**Status:** merged as PR #2; nothing was deployed as part of the merge.

### Merged: Phase 2B.1 trailing-slash charging (PR #3)

Merge commit `171c4986` on `develop`, from branch `phase/2b-trailing-slash`; implementation commit
`5927d08` ("Charge trailing-slash share requests to the create budget"). Starlette answers
`POST /api/share/` with 405 rather than redirecting to the canonical URL, so the slashed spelling was
refused without spending the create budget. The middleware now folds exactly one trailing slash, and
nothing else, into the create path, so both spellings are charged to the same budget; the slashed
request still answers 405.

### Current share-create rate-limit behavior

Checked against `develop` at `171c4986` (`app/rate_limit.py`, `app/main.py`, `tests/test_rate_limit.py`).

- `POST /api/share` and `POST /api/share/` are charged to the same per-client create budget.
- Exactly one trailing slash is folded into the create path. `/api/share//` is not normalized and is not
  charged, and no other path or method is rewritten.
- Under budget, the trailing-slash request is still passed to the application and returns HTTP 405. The
  middleware neither redirects it nor turns it into a successful share creation.
- Once the shared budget is exhausted, either spelling receives HTTP 429 with the existing `Retry-After`
  header and `{"detail": "Too many requests. Try again in ..."}` body.
- The limiter is in memory, per process. It is **not** distributed: with multiple workers each worker
  would keep its own counter, so the effective budget would be multiplied by the worker count. Sharing
  the budget across instances would need a shared store such as Redis.

Middleware ordering (429 before 422 and 413, body unread) and the separate
`GET /api/share/{token}` read limiter are unchanged from Phase 2 above.

### Latest verified tests (2026-11-28, `develop` `171c4986`)

- Backend: 498 passed, 11 pre-existing pandas/`dateutil` warnings; run locally on this commit. (489 was
  the count before PR #3's nine trailing-slash tests.)
- Frontend: 449 passed (Vitest, 29 files); run locally on this commit.
- End-to-end: the Playwright job passed in CI for PR #3's head `5927d08`. It was not run in the local
  Linux sandbox, which lacks the browser system libraries, so its pass is a CI result, not a local one.

### Remaining tasks

- Decide whether the create budget should be shared across workers.
- Keep the create-side budget and the read-side limiter in step if either limit is tuned.
- Add a CORS or auth middleware only with the knowledge that it would sit outside the limiter.

## 11. F-3 ownership isolation — 2026-12-15

Implemented and committed on the PR #7 branch
(`freebuff/fa7e4c05bc3af02e76b2284c`), pushed for review, not deployed and not
claimed production-ready.

### Current behavior
- Each browser that performs a queued write gets an anonymous session cookie
  named `datalens_client` (`HttpOnly`, `SameSite=Lax`, host-only, `Secure` on
  HTTPS). The token is never stored; the database stores a SHA-256-derived
  owner id and an anonymous `User` row with an `@anonymous.invalid` address and
  a non-verifiable password hash.
- `GET /api/datasets`, `GET /api/datasets/{dataset_id}`, `GET /api/jobs/{job_id}`,
  `GET /api/jobs/{job_id}/download`, `POST /api/jobs/{job_id}/cancel` and
  `POST /api/jobs/{job_id}/retry` are scoped to the session owner and fail
  closed with `404` for missing, foreign, malformed or expired sessions.
- Expiration is enforced on the server from `User.created_at` using
  `DATALENS_CLIENT_SESSION_HOURS` (default 24). `DATALENS_COOKIE_SECURE`
  (`auto` default, `always`, `never`) and `DATALENS_TRUSTED_PROXIES` control
  the `Secure` cookie attribute.
- `ensure_owner()` reuses an existing row only when its email matches the
  exact anonymous session address for that owner id and its password hash is
  the non-verifiable session marker; any other row fails closed.
- Legacy rows under `anonymous@datalens.local` are not reachable from any
  session and are not deleted.
- Inline mode remains stateless: no cookie, no owner row, no dataset or job
  row.

### Retention limits (unchanged defaults)
- Session lifetime: 24 hours.
- Published queued-job window: 72 hours (`DATALENS_STALE_PUBLISHED_QUEUED_HOURS`).
- Finished-job object retention: 24 hours after completion
  (`DATALENS_RETENTION_HOURS`).

### Verified tests (2026-12-15, this workspace)
- Focused ownership suite: **82 passed**, 4 warnings.
- Full backend suite: **723 passed**, 29 existing pandas/`dateutil` warnings.
- Baseline before this review's five added ownership tests: 718 passed.

### Remaining limits and gates
- No server-side session/token revocation.
- Anonymous `User` rows are not pruned; dataset and job rows are still never
  deleted (Stage 4 cleanup is not implemented).
- CSRF protection relies on `SameSite=Lax`; no `Origin`/`Sec-Fetch-Site` check
  is implemented.
- An orphan anonymous `User` row can remain if a queued publish fails after
  the owner row is written.
- F-2 (no cap on outstanding jobs), F-4 (object written before row commit) and
  F-7 (versioned migrations) remain open. Production Celery stays disabled.

## F-7 Stage 1 — Alembic foundation (2026-12-19)

Implemented on branch `f7-stage1-alembic-foundation` (PR open, not merged):

- Root `alembic.ini`, `migrations/env.py`, `migrations/script.py.mako` and
  `migrations/versions/0001_baseline.py`; the old `app/alembic.ini` stub is
  removed. The URL is read through `app.database.db_url()`, never stored in
  `alembic.ini`, and logs/errors show only the redacted URL.
- `0001_baseline` creates `users`, `datasets`, `analysis_jobs`, `share_links`
  and `secret_values` with the current model foreign keys, indexes, uniqueness,
  nullability, defaults and JSON/JSONB variant. It does not add
  `client_sessions` and does not repair legacy schemas.
- `python -m app.migrate` provides `upgrade [revision]`, `current`, `history`,
  `check` and `stamp <revision>`. `upgrade` refuses an existing database with
  no `alembic_version` table; `stamp` compares the live schema with
  `Base.metadata` and refuses drift before writing anything. Drift checks
  cover CHECK constraints, index semantics (uniqueness, order, direction,
  NULL ordering, collation, predicates, dialect options), unique-constraint
  dialect options and foreign keys (constrained columns, referenced
  schema/table/columns, delete/update actions, match, deferrability and
  initial ordering), and fail closed for expression or uninspectable
  indexes/constraints. On PostgreSQL, index-column collation is read from
  `pg_catalog` (`indcollation`) and compared with the column's declared/default
  collation. Malformed URLs and engine failures return controlled redacted
  errors without tracebacks.
- `.github/workflows/ci.yml` has a separate `migrations-postgres` job with a
  PostgreSQL 16 service. It requires `DATALENS_TEST_POSTGRES_REQUIRED=1`,
  fails when configuration is missing, checks JUnit output for zero
  skips/failures/errors, and runs each test in a disposable database. The
  backend job excludes only `tests/test_migrations_postgres.py` and still runs
  the SQLite tests.
- `Dockerfile` copies `migrations/` and `alembic.ini`; Compose `migrate` runs
  `upgrade head`. `create_all()` remains for existing test fixtures. No API,
  worker or Celery startup runs migrations automatically.

Verified tests (2026-12-21, this workspace and GitHub Actions): live
PostgreSQL 16.16 `tests/test_migrations_postgres.py` **11 passed**, JUnit
`tests=11 failures=0 errors=0 skipped=0`; `tests/test_migrations.py`
**39 passed**, 0 warnings locally; full backend CI job **762 passed**, 29
existing warnings (excludes PostgreSQL-only module); Frontend, E2E and Docker
checks passed. F-7 stays open for existing-database adoption/stamping, legacy
repair migrations and startup/deploy schema enforcement. No Stage 2 work or
`client_sessions` change was started.

## F-7 Stage 2A — existing-database adoption and Compose startup (2026-12-21)

Implemented on branch `f7-stage2a-adoption-gate` (PR pending review;
Stage 2B not started):

- `python -m app.migrate adopt <revision>` explicitly verifies an existing
  unversioned database against the named revision and stamps it only on an
  exact match. `stamp` remains a compatibility alias.
- The expected schema for a named revision is replayed from the migration
  chain up to that revision, so `0001_baseline` stays verifiable when later
  revisions exist. Unsupported replay operations fail closed. Verification
  still checks every table, column, type, default, constraint, index and
  foreign key, including PostgreSQL collation and index semantics.
- `upgrade head` remains fail-closed for existing unversioned databases. The
  opt-in `DATALENS_MIGRATE_ADOPT_REVISION` setting (empty by default) lets the
  Compose `migrate` service verify and adopt before `upgrade head`. It never
  skips verification and does nothing to fresh or already-versioned databases.
- Docker Compose keeps `upgrade head` as the `migrate` command. Fresh empty
  volumes create the schema. Existing volumes need explicit adoption after a
  backup; no volume is ever dropped, reset or overwritten automatically.
- Historical schema inspection: `79ecdf3` had `users.is_active` but lacked
  `secret_values`, `share_links.creator_key_hash`, `share_links.size_bytes`,
  `ix_share_links_expires_at` and `ix_share_links_creator_key_hash`; `691d48f`
  still lacked `secret_values`; schemas from `803e2e8` onward match the
  baseline when verification finds no differences. Incompatible schemas are
  refused and need a separate reviewed repair plan.
- `docs/DB_ADOPTION_AND_DEPLOY.md` documents inventory, backup and restore
  checks, fresh versus existing identification, verified adoption, drifted
  legacy handling, migration execution, pre-deployment checks, version
  compatibility and rollback/recovery.
- No new schema revision, `client_sessions` work, repair migration, production
  database change, Render change or Celery enablement.

## F-7 Stage 2A — read-only schema verify command (2026-12-25)

Implemented on branch `f7-stage2a-adoption-gate` (PR #14, not merged; Stage 2B
not started):

- `python -m app.migrate verify <revision>` compares the live schema with the
  schema replayed for the named revision using the existing strict
  comparison. It exits 0 only on an exact match and returns non-zero for
  drift, invalid or unreplayable revisions and inspection errors, with
  database passwords redacted.
- Strict read-only connection path: SQLite URI `mode=ro` plus
  `PRAGMA query_only=ON`; PostgreSQL `default_transaction_read_only=on`.
  Verify confirms read-only state or fails closed. It never writes
  `alembic_version`, never stamps, upgrades, downgrades or repairs, and never
  changes schema objects or application data. It works on fresh, existing,
  versioned and unversioned databases.
- `tests/test_migrations.py`: 66 passed locally (12 new verify tests).
  PostgreSQL 16 CI job (run `51746195473`): 25 passed, JUnit `tests=25
  verify_tests=9 failures=0 errors=0 skipped=0`. Backend CI job: 789 passed,
  29 warnings. Frontend, E2E and Docker CI checks passed.
- Updated `README.md`, `docs/DB_ADOPTION_AND_DEPLOY.md`,
  `docs/LEGACY_DB_REPAIR_PLANS.md`, `DECISIONS.md` (ADR-005),
  `KNOWN_ISSUES.md`, `HANDOFF.md` and `CHANGELOG.md` with command distinction
  and fresh/existing examples. No repair migration or SQL execution, no
  adoption safety or Compose default change, no production database
  connection, no Stage 2B, no `client_sessions`, no retention change, no
  production Celery enablement and no Render change.

## F-7 Stage 2A — legacy database read-only verification checklist (2026-12-25)

- Added `docs/LEGACY_DB_READ_ONLY_VERIFICATION.md` with the operator-run
  procedure for `python -m app.migrate verify 0001_baseline`: target check
  without credentials, verified backup, engine/version record, read-only run,
  exact output and exit-code capture, result classification, evidence for a
  separate repair review and confirmation that no stamp or change happened.
- Includes SQLite and PostgreSQL examples and an explicit ban on `adopt`,
  `stamp`, `upgrade`, repair SQL and destructive commands in the checklist.
  Documentation only; no database was connected to or modified, no repair SQL
  or migration was created, and PR #14 stays open and unmerged.
- CI run `51746971881` on documentation commit `a7650a7`: all 5 jobs passed.

## Security and availability audit priorities (2026-12-25)

Implemented on branch `fix/audit-priority-security`. The branch started from
`develop` `a2b774fe347aeea63e1bce2eeffd6bc02e54fa6c` while PR #14 was still open;
PR #14 merged during the work, so the latest `develop` (`89610d3`, merge of
PR #14) was merged into the feature branch without rebasing or force-pushing.
PR #15 is open for review and is not merged.

- **Compute rate limits.** `POST /api/analyze`, `/api/compare`,
  `/api/analyze-combined`, `/api/analyze-joined`, `/api/export/cleaned-csv`,
  `/api/export/pdf`, `/api/export/html`, `/api/export/code`,
  `/api/filtered-reports` and `/api/hypothesis-test` share a per-client budget
  (default 30) and a global budget (default 120) per 60-second window. The
  limiter runs in outermost ASGI middleware before the body is parsed, returns
  a consistent `429` JSON body with `Retry-After` and `Cache-Control: no-store`,
  ignores caller-supplied `X-Forwarded-For` unless `DATALENS_TRUSTED_PROXIES`
  declares how many proxies append it, and bounds its client table. Counters are
  in memory per process, so multiple workers each keep their own budgets; this
  is not distributed rate limiting. Configuration: `DATALENS_COMPUTE_CLIENT_LIMIT`,
  `DATALENS_COMPUTE_GLOBAL_LIMIT`, `DATALENS_COMPUTE_RATE_WINDOW_SECONDS`.
- **F-4 ordering.** `app/jobs.py` creates job and dataset rows in one admitted
  transaction, writes objects next, and publishes the Celery task last for
  single, multi-input, cleaned-CSV and report export jobs. A storage or publish
  failure removes rows, written objects and a newly created owner row.
- **F-2 admission cap.** Queued plus processing jobs are capped globally
  (default 100) and per owner (default 10); retries count too. The count,
  decision and insert/reset happen in one transaction guarded by a PostgreSQL
  transaction-scoped advisory lock (SQLite uses a process lock and
  `BEGIN IMMEDIATE`). Over-cap requests answer `429` with `Retry-After` and leave
  no job, dataset, object, cookie or new owner row. Configuration:
  `DATALENS_MAX_OUTSTANDING_JOBS_GLOBAL` and
  `DATALENS_MAX_OUTSTANDING_JOBS_PER_OWNER`.
- **Combined upload memory protection.** `/api/analyze-combined` checks the file
  count before reading and enforces the per-file and cumulative caps chunk by
  chunk, stopping immediately when either is crossed. Existing single-file
  capture and response contracts are preserved.
- **Tests.** New `tests/test_compute_rate_limit.py`,
  `tests/test_job_admission.py`, `tests/test_jobs_postgres.py` and
  `tests/test_combined_upload_limit.py`; `tests/conftest.py` resets compute
  counters between tests. On the merged tree, the full backend suite passed
  **842 tests** with 29 existing warnings (excluding the two PostgreSQL-only
  modules). Local PostgreSQL 16.2 passed **29 tests** (`tests/test_migrations_postgres.py`
  25 and `tests/test_jobs_postgres.py` 4), including global admission, per-owner
  admission, and upload-versus-retry concurrency races. Frontend, E2E and Docker
  were not run because no frontend, deploy or container files changed except the
  CI workflow.
- **Remaining limits.** Rate limits and global compute budgets are per process
  and reset on restart. The admission cap is a queue protection, not a
  completion-time SLA. Production Celery remains disabled, and Render,
  production infrastructure, secrets, retention defaults and deployment
  settings were not changed.

## Phase 2 — Distributed shared rate limiting (2026-12-26)

Branch `feat/distributed-rate-limiting` from `develop` `1df81fa`. The PR #15
in-memory limiter is preserved as the default `memory` backend. No production
Redis service was added, and Render, production secrets, databases and
deployment settings were not changed.

- **Architecture.** `app/rate_limit.py` adds `RedisSlidingWindowLimiter` (share
  create/read) and `RedisTieredSlidingWindowLimiter` (compute per-client plus
  global). Both use one atomic Lua script per limiter call, Redis server `TIME`
  for a shared clock, sorted sets for sliding windows, per-key TTLs, and a
  bounded client index. The scripts return the allowed/refused decision and wait
  in one round trip; refused requests record nothing. Redis keys are namespaced
  with `DATALENS_RATE_LIMIT_KEY_PREFIX` and use hash tags so all keys for a
  limiter share one slot. `reset()` deletes only the limiter namespace (never
  `FLUSHDB`).
- **Configuration.** `DATALENS_RATE_LIMIT_BACKEND=memory|redis` (default
  `memory`), `DATALENS_RATE_LIMIT_REDIS_URL` (required for Redis; supports
  `redis://`, `rediss://`, `unix://`), `DATALENS_RATE_LIMIT_KEY_PREFIX`,
  `DATALENS_RATE_LIMIT_MAX_CLIENTS`, `DATALENS_RATE_LIMIT_REDIS_TIMEOUT_SECONDS`,
  `DATALENS_RATE_LIMIT_REDIS_RETRY_SECONDS` and
  `DATALENS_RATE_LIMIT_UNAVAILABLE_RETRY_AFTER_SECONDS`. Existing client/global
  limits and windows are unchanged. Invalid backend, missing/malformed URL, bad
  prefix or bad Redis timing fails startup with an error that names the setting
  and never prints its value.
- **Fail-closed policy.** Unavailable, timed-out or malformed Redis replies
  return `503` with `Retry-After` and `Cache-Control: no-store`, with a generic
  detail that exposes no infrastructure or credential detail. Middleware
  refuses before reading the body; the sync share-read path maps the same error.
  No memory fallback and no unlimited mode. A per-process short circuit breaker
  fails closed immediately during an outage and retries after the retry delay,
  so recovery needs no restart.
- **Integration.** `app/main.py` builds all three limiters with
  `rate_limit.build_limiters()`, checks limiters through the async backend path
  in middleware, closes Redis clients during lifespan shutdown, and maps shared
  backend errors to `503` in the share-read handler. `requirements.txt` lists
  `redis>=5.0` explicitly. Local `docker-compose.yml` defaults the API to Redis
  database 2 (Celery uses 0 and 1); `.env.example` defaults to memory. The
  backend CI job runs a Redis 7 service with `DATALENS_TEST_REDIS_URL` and
  `DATALENS_TEST_REDIS_REQUIRED=1`.
- **Tests.** New `tests/test_distributed_rate_limit.py`: 28 real-Redis tests
  covering shared per-client/global budgets, atomic concurrency, window reset
  and TTL expiry, bounded client keys, trusted-proxy behavior, share middleware,
  fail-closed error responses, timeout and recovery, invalid/missing config,
  cold-start sync/async initialization contention, failed-init retry, and two
  real uvicorn API processes sharing one Redis. Local verification used Redis
  7.2.5 on loopback. Focused suites (distributed + existing share/compute rate
  limit): 85 passed. Full backend suite with real Redis: 870 passed, 29 existing
  warnings. PostgreSQL job tests were not affected and were not rerun.
- **PR #16 follow-up.** `_RedisLimiterBase` now builds Redis clients, Lua script
  registrations and error types privately, then publishes one immutable
  `_RedisClientState` under the lock. Failed initialization discards partial
  clients and leaves no state, so the next call retries safely. Cold-start tests
  use barriers/events to contend concurrent sync and async callers and verify
  every caller sees complete state with scripts registered and no duplicate
  initialization.
- **Limitations.** Memory remains the default when Redis is not configured; N
  processes each keep their own budget in that mode. Redis backend makes the
  protected endpoints depend on Redis availability (fail-closed 503). Single
  Redis endpoint; no Sentinel/cluster or persistence guarantee in this change.
  Redis restart/data loss resets windows. Enabling Redis in production needs an
  approved Redis service and deployment setting change, which was not made.

## Phase 3 — Rate-limit observability and operational monitoring (2026-12-26)

Branch `feat/rate-limit-observability` stacked on `feat/distributed-rate-limiting`
(head `12f1e84`, which contains the latest `develop` `1df81fa`). The new PR
targets `develop` and is not merged. No Render configuration, production Redis,
secrets, databases, Celery, retention policy or rate-limit threshold was changed.

- **Existing observability found.** The project uses standard-library logging
  (`app.main`, `app.jobs`, `app.tasks`, `app.client_session`) and had no metrics
  library, metrics endpoint, readiness endpoint or rate-limit operational logs.
  `GET /api/health` was liveness only and returned `status` and `max_file_mb`.
  PR #16 had a per-process circuit breaker and fail-closed `503` path but no
  visibility into transitions, Redis latency, failure categories or client-index
  exhaustion.
- **Metrics.** `app/rate_limit.py` adds a thread-safe, in-process
  `RateLimitMetrics` registry with fixed label vocabularies. Metrics:
  `rate_limit_requests_total` (`backend`, `limiter`, `outcome`
  `allowed|rejected_429|rejected_503`), `rate_limit_redis_command_latency_seconds`
  (`backend`, `limiter`), `rate_limit_redis_failures_total` (`category`,
  `operation`), `rate_limit_redis_initialization_failures_total` (`category`),
  `rate_limit_circuit_breaker_transitions_total` (`transition`
  `open|retry|recovery`) and `rate_limit_client_index_exhausted_total`.
  Memory and Redis backends share the request counter and are separated by
  `backend`; Redis-only metrics have no memory series. `GET /api/health/metrics`
  returns a safe JSON snapshot. No Prometheus client or other monitoring
  dependency was added.
- **Logging.** Structured logs use logger `app.rate_limit` and fixed fields:
  `event`, `backend`, `limiter`, safe `error_category`/`reason`/`operation`/
  `transition`. Events cover request rejections (`429`), unavailable responses
  (`503`), Redis failures, initialization failures, client-index exhaustion and
  circuit transitions. Successful requests are not logged. Exception messages,
  client keys, IP addresses, headers, paths, Redis URLs and credentials are
  never logged. Client-facing `429`/`503` responses are unchanged.
- **Health and readiness.** `GET /api/health` stays a pure liveness check and
  never touches Redis. `GET /api/health/ready` reports the configured limiter
  backend, Redis reachability via a read-only `PING`, circuit state, safe error
  category and whether the limiter is operational; it returns `200` for memory
  and for healthy Redis, and `503` when Redis is unreachable or the circuit is
  open. A half-open cooldown that is retry-ready reports operational when the
  ping succeeds. The probe does not run limiter scripts, consume budgets, create
  keys or change circuit state. `GET /api/health/metrics` is also read-only and
  budget-free. None of these health routes expose URLs, hostnames, ports,
  credentials or detailed exceptions.
- **Tests.** New `tests/test_rate_limit_observability.py`: 12 tests covering
  memory and real-Redis metrics for allowed/429/503, Redis latency histogram,
  connection/timeout/script failure categories, circuit open/retry/recovery
  transitions, recovery after a real `CLIENT PAUSE` outage, initialization
  failure with retry, client-index exhaustion, bounded label cardinality with
  many clients/paths/headers, no sensitive data in logs/metrics/diagnostics, and
  health/readiness behavior during Redis outages. Local Redis 7.2.5 on loopback.
  Focused observability plus existing distributed/share/compute rate-limit
  suites: **97 passed**. Full backend suite with real Redis: **882 passed**,
  29 existing warnings (PostgreSQL-only modules excluded and not rerun).
- **Limitations.** Metrics and logs are per API process and reset on restart; no
  Prometheus scraping or cross-worker aggregation exists. `/api/health/ready`
  adds a read-only Redis `PING` bounded by the Redis timeout when a Redis backend
  is configured. Production Render keeps the memory backend because Redis is not
  approved for production; no production configuration was changed.

## Phase 4 — Operational safety for rate limiting (2026-12-26)

Branch `feat/rate-limit-operational-safety` from `develop` `924ff8f`, after
PR #16 and PR #17 were merged. No Render configuration, production Redis,
secrets, databases, Celery, retention settings or rate-limit thresholds were
changed.

- **Metrics endpoint protection.** `GET /api/health/metrics` now requires
  `Authorization: Bearer <token>` with an operator token from
  `DATALENS_METRICS_TOKEN` (32 to 512 visible ASCII characters, no spaces). The
  token is read from the environment, validated at startup, and never stored in
  `RateLimitConfig` or logged. Missing or invalid configuration fails closed
  with `503`; missing, malformed, or wrong authorization returns `401` with
  `WWW-Authenticate: Bearer`; authorized responses return `200` with
  `Cache-Control: no-store`. Token comparison uses `hmac.compare_digest`.
  `GET /api/health` and `GET /api/health/ready` stay public. The metrics endpoint
  remains read-only: it creates no Redis keys and does not change metrics or
  circuit state.
- **Startup validation.** `load_rate_limit_config()` now validates all rate-limit
  settings and fails startup on bad values instead of silently falling back:
  backend, Redis URL shape when present, key prefix, maximum clients, Redis
  timeout/retry/Retry-After values, share and compute windows and thresholds,
  trusted proxies, and the metrics token. Windows must be at least 1 second and
  thresholds/capacities must be positive integers. `memory` stays the default
  backend; a valid Redis URL with `memory` is accepted because local Compose
  keeps it available for an opt-out, while a malformed URL is rejected. Errors
  name the setting and never print values, URLs, or credentials. Redis runtime
  behavior remains fail closed.
- **Alerts and runbook.** New `docs/RATE_LIMIT_OPERATIONS_RUNBOOK.md` documents
  six vendor-neutral alert rules: sustained 503s, circuit opening/failure to
  recover, Redis initialization failures, Redis command latency, client-index
  exhaustion, and Redis connection failures. Each includes signal, suggested
  warning/critical thresholds, evaluation and recovery conditions, likely
  causes, investigation, safe mitigation, and the explicit owner placeholder
  `RATE_LIMIT_OPERATIONS_OWNER_TBD`. Monitoring instrumentation is implemented,
  alert rules are documented, and alert delivery is not configured or active.
- **Tests.** New `tests/test_rate_limit_operational_safety.py` has 61 tests for
  authorized/unauthorized/malformed/missing access, constant-time comparison,
  secret-free logs, invalid startup settings, boundary values, secret-free
  errors, subprocess startup failure, and read-only metrics access against real
  Redis (no new keys, no circuit mutation). Existing observability tests now
  authenticate the metrics endpoint. Focused rate-limit suites: **158 passed**
  (61 new + 12 observability + 28 distributed + 57 existing). Full backend suite
  with local Redis 7.2.5: **943 passed**, 29 existing warnings (PostgreSQL-only
  modules excluded and not rerun).
- **Operational gates.** Alert delivery, a monitoring collector/provider, a
  production metrics token, a named owner, and production Redis approval are
  still required before alerts can be called operational. No production service
  or secret was changed.

## Phase 5 — Load testing, concurrency and Redis failure drills (2026-12-29)

Branch `feat/rate-limit-load-resilience` from `develop` `45d5e07` (after PR #16,
#17 and #18 were merged). No Render configuration, production Redis, secrets,
databases, Celery, retention settings or rate-limit thresholds were changed.

- **Tooling.** Added `scripts/load_harness.py`, `scripts/rate_limit_load_test.py`
  and `scripts/rate_limit_failure_drills.py` for local-only, synthetic load
  scenarios, multi-process checks and Redis failure drills (A-G plus three
  recovery cycles). Each run starts a dedicated loopback Redis and real uvicorn
  API processes, uses its own key prefix and reports JSON with throughput,
  status rates, latency percentiles, Redis command latency, CPU/memory and
  metrics-consistency checks.
- **Baseline (local 2-vCPU VM, Python 3.12.3, Redis 7.2.5, load generator in the
  same VM).** One API process delivered about 147-170 requests/s on the small
  synthetic compute endpoint at 8-16 workers, using about 1.3-1.4 CPU cores;
  rejected requests were much cheaper (spike scenario ~1,227 requests/s, 96%
  `429`). Server-side Redis script time was 20.6-50.8 microseconds per call with
  no latency-monitor events above 1 ms. Fixed-count scenarios matched exact
  budgets across one and two API processes, and keys/connections stayed bounded.
  These are local measurements, not production capacity claims.
- **Failure drills.** All eight drills passed (233 checks): fail-closed `503`
  with `Retry-After` and `Cache-Control: no-store` and generic bodies for Redis
  down before/after startup, timeouts and script/command errors; automatic
  recovery without restart; empty Redis restart resets windows (documented
  limitation); client-index exhaustion returns `429` without growing keys;
  repeated outage cycles recover with one circuit-open transition and one Redis
  failure per outage, stable connection count and key count, and no leaked
  secrets in logs or responses.
- **Defect found and fixed.** `GET /api/share/{token}` rate-limit `429` was
  missing `Cache-Control: no-store` (the other `429` paths and all `503` paths
  already sent it). Fixed in `app/main.py` `_enforce_rate_limit`, with
  regression assertions in `tests/test_rate_limit.py` and
  `tests/test_distributed_rate_limit.py`.
- **Tests.** New `tests/test_rate_limit_load_resilience.py` (5 deterministic
  tests, ~25 s) runs in the existing backend CI job with the Redis 7 service:
  concurrent per-client and global budgets across two API processes, API
  process restart while Redis stays available, counter expiry/recovery, and
  fail-closed startup with unreachable Redis. Full load/drill scripts stay out
  of CI; no workflow change was needed. Focused new module: **5 passed**. Full
  backend suite with real Redis 7.2.5: **948 passed**, 29 existing warnings
  (PostgreSQL-only modules excluded and not rerun). All load scenarios and
  all drills passed locally.
- **Documentation and limits.** Added
  `docs/RATE_LIMIT_LOAD_AND_FAILURE_TESTS.md` with the measured baseline,
  reproduction commands, CI evaluation and limits; updated README,
  KNOWN_ISSUES, DECISIONS (ADR-009), HANDOFF and CHANGELOG. Results are local
  loopback measurements on a shared 2-vCPU VM; Redis remains a single endpoint
  without Sentinel/Cluster or persistence guarantees; metrics stay per process.

## Phase 7 — Storage, database and job-lifecycle hardening (2027-01-01)

Branch `feat/phase7-storage-db-job-hardening` from `develop`
`ad62400c8deba7fbec3db3d934ed8e21d4729f8c`. Phase 7 addresses three confirmed
Phase 6 audit findings only: H-6, H-5 and M-1.

- **H-6 — fail-fast storage configuration.** `app/storage.py` now validates
  `DATALENS_OBJECT_STORAGE_URL` and optional `AWS_ENDPOINT_URL_S3` through
  `validate_configuration()`, called at API lifespan startup, worker module
  startup, migration CLI startup and Alembic environment loading. Empty/unset
  selects local disk; valid `s3://bucket[/prefix]` selects S3; malformed,
  unsupported, invalid bucket/prefix and invalid endpoint values raise a safe
  `StorageConfigurationError` that never echoes the configured URL or
  credentials. Storage APIs and key/path containment checks are unchanged.
- **H-5 — database connection controls and readiness.** `app/database.py` adds
  validated configuration for PostgreSQL connect timeout, pool size/overflow/
  wait/recycle and server statement/lock/idle-in-transaction timeouts, with
  conservative defaults documented in `.env.example` and README. SQLite keeps
  only its compatible options. `check_database_ready()` runs a bounded,
  read-only `SELECT 1` and returns fixed safe categories.
  `GET /api/health` remains liveness only; `GET /api/health/ready` now checks
  database, durable storage, broker and Redis limiter only when the selected
  operating mode requires them, reports optional dependencies as
  `not_required`, returns `503` on required outages, and exposes only safe
  fields/categories.
- **M-1 — retry attempt timestamp.** `app/jobs.py` records
  `attempt_queued_at` in job `config` for new jobs and resets it transactionally
  on retry while preserving `created_at`. The stale sweep uses the current
  attempt timestamp for queued jobs (published and unpublished with their
  existing cutoffs); legacy rows without the key fall back to `created_at`.
  No schema migration was required.
- **Tests.** New `tests/test_storage_configuration.py`,
  `tests/test_database_readiness.py`, retry/sweep regression tests in
  `tests/test_jobs.py`, and real PostgreSQL 16 engine/readiness/retry tests in
  `tests/test_jobs_postgres.py`. Full local backend suite, PostgreSQL CI and
  S3 limitations are reported in the Phase 7 handoff/report; real S3 provider
  integration remains outstanding.
- **Scope control.** No backup/restore automation, outbox/orphan
  reconciliation, queue redesign, authentication, share-quota redesign, upload
  memory changes, frontend changes, Redis Sentinel/Cluster or deployment
  changes were made. The remaining Phase 6 findings stay open in
  `KNOWN_ISSUES.md`, and this is not a production-readiness claim.

## Phase 8 — Transactional share store and quota safety (2027-01-02)

Branch `feat/phase8-transactional-share-store` from merged PR #20 (`develop`
`7c790493cabd5b7271542dfc636863a6deb1839b`). This addresses Phase 6 finding
M-2 only; quota and retention defaults are unchanged.

- **Root cause reproduced.** On the previous code, two concurrent SQLite
  creates with `MAX_ENTRIES=1` both committed (2 rows), and a create that
  evicted an old row and then failed commit left the old committed row pointing
  at an already-deleted object.
- **Atomic quota and eviction.** `app/share_store.py` now runs share creation,
  expired-row pruning, per-client and global eviction, and insertion under one
  transaction. PostgreSQL locks with `pg_advisory_xact_lock` under a separate
  share lock key so separate API processes serialize the quota decision;
  SQLite uses a process lock and `BEGIN IMMEDIATE`. The existing per-client
  first, then global oldest-expiring-first policy is preserved.
- **Post-commit object deletion.** Database work records object URIs for
  deletion and commits first. Physical `delete_object` calls happen only after
  commit, with a check that no other non-revoked committed share references the
  same URI. Rollback deletes no existing object. Revocation, expired-link
  cleanup and unusable-reference cleanup use the same ordering.
- **Failure behavior.** A pre-commit insert/quota/rollback failure removes the
  new unreferenced object and leaves committed rows and objects unchanged. An
  ambiguous commit failure leaves the new object in place instead of risking a
  committed payload's deletion. Storage deletion failures keep committed state
  intact and are best effort; there is no durable cleanup record or automatic
  retry, and repeated helper calls are safe/idempotent.
- **Tests.** New `tests/test_share_store_transactions.py` covers rollback,
  insert/quota/commit failures, deletion ordering, deletion failure,
  idempotent cleanup, shared-reference protection, expired links and SQLite
  concurrency. New `tests/test_share_store_postgres.py` runs real PostgreSQL 16
  rollback/deletion checks and separate-process quota tests; CI now includes
  that file in the PostgreSQL 16 job. Existing share, ownership, storage and
  endpoint suites remain in place.
- **Scope control.** No share-store redesign, durable outbox, retention or
  quota default change, backup/restore, queue reconciliation, Celery,
  authentication, frontend, Redis Sentinel/Cluster or deployment change was
  made. This is not a production-readiness claim.

## Phase 8.1 — Share-store review hardening (2027-01-02)

Branch `feat/phase8-transactional-share-store`, same PR #21; review and
hardening of Phase 8 with no change to quota or retention defaults.

- **Locking simplification.** `_locked_share_session()` now yields only the
  session and uses an explicit commit-state object for post-error cleanup.
  The SQLite process lock and session close are released in nested `finally`
  blocks, so a close failure cannot leak the process lock. PostgreSQL keeps
  one transaction-scoped advisory lock; there is no nested lock, and cleanup
  and object-storage work run only after the lock is released.
- **Cleanup simplification.** `_uri_is_referenced()` is one targeted SQL query
  on the JSON `uri` field instead of loading every non-revoked row. `get_share`
  copies row fields in a short session and reads object storage after the
  database session closes. Cleanup remains post-commit, best effort and
  idempotent; the post-commit reference check is documented as a best-effort
  guard because it runs after the lock is released.
- **Tests.** Added deterministic SQLite tests for concurrent revocation and
  creation, expiration cleanup concurrent with eviction, shared reference
  survival on eviction, reference-check failure, and commit-success-then-error.
  Strengthened commit-failure tests to assert the new object is kept. Added
  real PostgreSQL 16 tests for rollback preserving committed objects, deletion
  failure preserving committed state, and separate-process revocation with
  creation.
- **Verified.** Focused share/persistence/ownership/storage suites passed
  locally (262 tests); full backend and real PostgreSQL 16 results are recorded
  in the task report and CI. The remaining orphan-object limitation is
  unchanged; no durable outbox or retry was added.
