# DataLens — Universal Data Intelligence

[![CI](https://github.com/sudharshan141020/Data_Lens/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/sudharshan141020/Data_Lens/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

Upload any structured dataset — CSV, TSV, or Excel — and get back a full
analytical report in seconds: automatic domain detection, the 3 most
valuable analyses for that specific dataset, a plain-English narrative
story, statistically-validated correlations, and concrete, prioritized
recommendations. Not a generic BI dashboard — the analysis itself adapts
to whether it's looking at healthcare, sales, retail, manufacturing,
marketing, education, HR, traffic, or finance data.

![DataLens in about 16 seconds: upload a file, get a report, see where a change came from, filter and the reports follow, ask a direct question, and a guard that stops before sharing personal data](docs/demo.gif)

**[Live demo →](#)** &nbsp;·&nbsp; *(add your Render URL here before sharing this repo)*

### In 30 seconds

- **What it is:** drop in a CSV or Excel file and get a report that adapts to the kind of data it sees, with a plain-English story, statistically-checked findings, and concrete next steps.
- **No AI service behind it.** It is rule-based end to end, so there are no API keys and no per-use cost, and every number traces back to a rule or a standard statistical test.
- **Built to be checked, not just trusted.** The newest features answer follow-up questions (*where did this change come from? is B really different from A? does this hold without the outliers?*), and are verified by tests that run the real thing: 870 backend tests, plus frontend and real-browser tests, all in CI. See [`docs/CASE_STUDY.md`](docs/CASE_STUDY.md) for what that testing caught.
- **Run it:** on Windows, double-click `start.bat`. Anywhere else: `pip install -r requirements.txt`, then `python run.py`, and open <http://127.0.0.1:8000>.

---

## Screenshots

**Upload → instant domain-aware dashboard.** Detected as Sales data at
100% confidence, with the three most relevant charts chosen automatically
for this specific dataset.

![Overview: dashboard with region/category breakdowns and a sales trend](docs/screenshots/01-overview.png)

**A narrative that reads like an analyst wrote it, plus linear trend
forecasting** — the dashed line projects forward, and the caveat
underneath explains exactly how (and how confidently), including
automatically excluding an incomplete final month from the projection.

![Story narrative and a trend chart with a forecasted dashed projection](docs/screenshots/02-story-and-forecast.png)

**Statistical rigor, not just charts.** Every correlation carries a
p-value and sample size, and measures are checked for multicollinearity
(VIF) so redundant metrics don't get mistaken for independent signals.

![Data Quality score and Correlation Center with VIF multicollinearity check](docs/screenshots/03-data-quality-and-correlations.png)

**Findings ranked by what's actually worth knowing**, plus concrete,
prioritized recommendations — not just "here's a chart," but "here's what
to do about it."

![Findings panel and prioritized Weak Points with suggested actions](docs/screenshots/04-findings-and-weak-points.png)

### Trust, depth and engineering quality

**"Why did it change?"** The movement split by category as a waterfall
that adds up exactly to the net change. It says where the change landed,
and states plainly that it can't say why.

![Waterfall showing which categories drove a 2.7% sales drop](docs/screenshots/feature-why-did-it-change.png)

**Test a Hypothesis.** The test is chosen and justified, the verdict leads
with the effect and the interval rather than the p-value, and the interval
graphic always shows zero so "no clear difference" is visible at a glance.

![Hypothesis test result with interval graphic, effect size and cross-check](docs/screenshots/feature-hypothesis-test.png)

**Does this hold without the outliers?** Resampling can't see a result
that is really about a handful of extreme rows; this can.

![Robustness panel comparing headline numbers with and without extreme rows](docs/screenshots/feature-robustness.png)

**Personal-data guard.** Sharing stops and asks first. Masking swaps real
values for stable placeholders in a copy of the result, so charts and
filters still work. Legible in both themes (a contrast test enforces it).

![Dialog asking whether to mask a Customer ID column before creating a share link](docs/screenshots/feature-personal-data-guard.png)

---

## Why this project is interesting

Most portfolio dashboards plot whatever columns exist. DataLens tries to
behave the way an actual analyst would: it figures out *what kind* of
dataset it's looking at, decides what's worth analyzing for that domain
specifically, and flags when a finding shouldn't be trusted.

- **Domain-aware, not one-size-fits-all.** Every uploaded file is scored
  against 9 domain profiles (healthcare, sales, retail, manufacturing,
  marketing, education, HR, traffic, finance) based on which semantic
  column roles are present, and the entire analysis — which KPIs matter,
  which charts get generated, what "weak points" even means — adapts to
  the result.
- **Statistically honest.** Every correlation is reported with its actual
  p-value and sample size, not just the coefficient. A strong-looking
  relationship on 12 rows gets flagged as unreliable instead of presented
  as a confident finding. Measures are also checked for multicollinearity
  (VIF) so redundant metrics don't get treated as independent signals.
- **100% rule-based — no LLM calls.** Every finding, story beat, and
  recommendation comes from an explicit, auditable scoring engine. This
  was a deliberate constraint: it keeps the tool free to run, safe to
  deploy publicly with no per-user API cost, and every output is
  traceable back to the exact rule that produced it.
- **Extensible by design.** Adding a new domain is one small analyzer
  file plus one registry line — the plugin architecture means domain
  logic never leaks into the shared pipeline.
- **Built to be checked, not just trusted.** The newer features are
  verified the hard way: the exported pandas script is *executed* and its
  numbers compared to the dashboard's, the hypothesis tests are
  calibration-tested (about 5% false positives when nothing is going on),
  and a real browser checks that masked share links really contain no
  personal data. See [`docs/CASE_STUDY.md`](docs/CASE_STUDY.md) for what
  that testing caught.

## Features

- Automatic semantic column detection (works on files it's never seen —
  no fixed schema)
- Domain detection across 9 verticals with a confidence score
- Auto-generated dashboard: the 3 most important analyses, picked and
  chart-typed automatically, with reasoning for each choice
- Narrative "Story" mode — findings chained into a Trend → Breakdown →
  Driver → Recommendation arc
- Ranked findings and weak-point detection (plain-English, no jargon)
- Data quality report: missing values, duplicates, constant columns,
  outliers, overall quality score
- Correlation Center with significance testing (p-values, sample-size
  caveats) and multicollinearity (VIF) detection
- Linear trend forecasting on time-series measures, with a confidence
  check so it stays silent rather than guessing on noisy data
- Interactive filtering — date range and per-dimension filters that
  live-update the trend and breakdown charts client-side, no re-upload
- Global search across findings, charts, weak points, story, and
  correlations, with click-to-jump navigation
- One-click Excel or PDF export of the full report
- Multi-file sessions with pinning and dataset combining
- **"Why did it change?"** — splits any move (latest month, or a detected
  break) by each category, so "sales fell 2.7%" becomes "68% of the drop
  is Category=Furniture". Plain groupby arithmetic; the pieces add up
  exactly to the total, and offsetting moves are called out instead of
  producing silly percentages
- **Personal-data detection and a share/export guard** — scans for emails,
  phone numbers, card numbers, government IDs and person identifiers, and
  stops a share link, HTML or PDF export to offer masking. Share links are
  also enforced **on the server**: it re-checks the payload itself, so a
  script that skips the dialog is refused too
- **Robustness check** — re-runs the headline numbers and top correlations
  with extreme rows set aside, and flags what moves materially or flips
  (a different failure mode from sampling noise)
- **Reports that follow the filter bar** — Seasonality, Period Comparison,
  *Why did it change?* and Robustness are recomputed for exactly the rows
  you're looking at, by the same code the upload runs, so they never disagree
  with the trend chart beside them (the panel says which numbers follow the
  filters and which still describe the full dataset)
- **Test a Hypothesis (A/B mode)** — pick a group column, two groups and an
  outcome; it chooses Welch's t, Mann-Whitney, chi-square or Fisher's exact,
  and answers with an effect size, an interval and a plain-language verdict
- **Show the code** — exports a pandas script that reproduces the loading,
  cleaning, headline numbers, the groupby behind each analysis and the
  active filters; template-based, no LLM

## Tech stack

| Layer | Choice |
|---|---|
| Backend | Python, FastAPI, pandas, NumPy, SciPy |
| Frontend | React 19, Vite, Recharts, lucide-react |
| Export | SheetJS (client-side .xlsx generation) |
| Deployment | Render (single process serves both API and built frontend) |
| Data & auth | None — everything is processed in memory per request and discarded |

---

## First-time setup (Windows)

Just **double-click `start.bat`**.

The first time you run it, it will:
1. Create a Python virtual environment (`venv`)
2. Install everything in `requirements.txt`
3. Launch the server and open your browser automatically at `http://127.0.0.1:8000`

Every time after that, double-clicking `start.bat` just launches it directly
(skips the setup since `venv` already exists) and opens your browser
automatically — no typing, no manual URLs.

## Manual setup (if you'd rather run it yourself)

```powershell
python -m venv venv
venv\Scripts\activate
pip install -r requirements.txt
python run.py
```

## Database migrations

Schema changes use Alembic. `alembic.ini` and `migrations/` live at the repo
root; the database URL comes from `DATALENS_DB_URL` (or `DATALENS_DB_*`), never
from `alembic.ini`. If `DATALENS_DB_URL` is unset, the CLI targets the default
local PostgreSQL URL, so set it explicitly for a local file or server.

```bash
python -m app.migrate upgrade head          # fresh empty database, or apply new revisions
python -m app.migrate current               # current revision
python -m app.migrate history               # list revisions
python -m app.migrate check                 # at head and schema matches the models
python -m app.migrate verify 0001_baseline  # read-only schema comparison with a revision
python -m app.migrate adopt 0001_baseline   # existing unversioned schema, verified first
python -m app.migrate stamp 0001_baseline   # compatibility alias for adopt
```

The commands have different jobs:

- `verify <revision>` is read-only. It compares the live schema with the
  schema replayed for that revision and exits 0 only on an exact match. It
  uses a read-only database connection (SQLite `mode=ro` plus
  `PRAGMA query_only`; PostgreSQL read-only transaction), fails closed when
  read-only state or schema inspection cannot be confirmed, and never writes
  `alembic_version`, schema objects or application data. It works on fresh,
  existing, versioned and unversioned databases.
- `adopt <revision>` runs the same strict comparison and, only on an exact
  match, explicitly stamps the database. `stamp` is its compatibility alias.
- `upgrade [revision]` applies pending migrations to a fresh or already
  versioned database. It refuses an existing unversioned database by default.

Examples:

```bash
# Fresh database: apply migrations, then verify the resulting schema
python -m app.migrate upgrade head
python -m app.migrate verify 0001_baseline

# Existing unversioned database: inspect read-only first, adopt only on a match
python -m app.migrate verify 0001_baseline
python -m app.migrate adopt 0001_baseline

# SQLite file
DATALENS_DB_URL=sqlite:///./local.db python -m app.migrate verify 0001_baseline
```

An existing database with no `alembic_version` table is never upgraded or
stamped automatically. `verify`, `adopt` and `stamp` replay the migration
scripts up to the named revision, compare the complete live schema with that
expected revision, and refuse any drift: missing or extra tables, columns,
CHECK constraints, indexes, unique rules or foreign keys. A named revision can
be verified or adopted even when later revisions exist. Index checks compare
uniqueness, column order, sort direction, NULL ordering, collation,
partial-index predicates and dialect options; on PostgreSQL the index-column
collation is read from `pg_catalog` (`indcollation`) and compared with the
column's declared/default collation. Foreign-key checks compare constrained
columns, referenced schema/table/columns, delete/update actions, match,
deferrability and initial ordering. Unique constraints include their dialect
options. Expression indexes or other indexes and constraints that cannot be
inspected reliably are refused, and a revision whose migration operations
cannot be replayed fails closed. `verify` never writes anything; `adopt`
preserves every row and object and writes only `alembic_version`. Malformed
or unreachable database URLs return a controlled non-zero error with the
password redacted. The baseline downgrade drops all five tables and is for
disposable development and test databases only.

Docker Compose runs `upgrade head` in the one-shot `migrate` service. A fresh
empty volume creates the schema. An existing unversioned volume is refused by
`upgrade head` until it is adopted explicitly with
`docker compose run --rm migrate python -m app.migrate adopt 0001_baseline`, or
for one start with the opt-in `DATALENS_MIGRATE_ADOPT_REVISION=0001_baseline`
setting (empty and disabled by default). That setting still runs full schema
verification and refuses drift. See
[`docs/DB_ADOPTION_AND_DEPLOY.md`](docs/DB_ADOPTION_AND_DEPLOY.md) for the
adoption and deployment runbook, and
[`docs/LEGACY_DB_REPAIR_PLANS.md`](docs/LEGACY_DB_REPAIR_PLANS.md) for the
separate planning-only legacy repair and adoption plans, and
[`docs/LEGACY_DB_READ_ONLY_VERIFICATION.md`](docs/LEGACY_DB_READ_ONLY_VERIFICATION.md)
for the operator-run read-only verification checklist. No repair migration
or repair SQL is implemented or executed. API and worker startup still do not
run migrations.

A dedicated `migrations-postgres` CI job runs live PostgreSQL 16 tests
(`tests/test_migrations_postgres.py` and `tests/test_jobs_postgres.py`) against
a disposable database per test, with zero skips required. The backend CI job
continues to run the SQLite tests and excludes both PostgreSQL-only modules.
The live PostgreSQL 16 baseline, drift, stamping, JSONB, rollback, redaction,
verify/adopt and job-admission concurrency tests pass in CI.

## Storage, database and dependency readiness

**Object storage fails fast.** An unset or empty `DATALENS_OBJECT_STORAGE_URL`
selects the documented local filesystem backend (`DATALENS_DATA_DIR`). A
non-empty value must be a valid `s3://bucket-name[/prefix]` URL; an unsupported
scheme, malformed URL, invalid bucket name or invalid prefix raises
`StorageConfigurationError` at API startup, worker startup and from the
migration CLI instead of silently falling back to local disk. When
`AWS_ENDPOINT_URL_S3` is set it must be a valid `http(s)` URL without
credentials, query or fragment. Errors name only the setting and never include
credentials, access keys, secret values or the complete configured URL.
See `app/storage.py` and `.env.example`.

**Database connection controls.** PostgreSQL engines receive a connection
establishment timeout (`DATALENS_DB_CONNECT_TIMEOUT_SECONDS`, default 5),
connection pool size/overflow/wait/recycle settings
(`DATALENS_DB_POOL_SIZE=5`, `DATALENS_DB_MAX_OVERFLOW=10`,
`DATALENS_DB_POOL_TIMEOUT_SECONDS=30`, `DATALENS_DB_POOL_RECYCLE_SECONDS=1800`)
and server-side statement, lock and idle-in-transaction timeouts
(`DATALENS_DB_STATEMENT_TIMEOUT_MS=30000`, `DATALENS_DB_LOCK_TIMEOUT_MS=10000`,
`DATALENS_DB_IDLE_IN_TRANSACTION_TIMEOUT_MS=60000`). SQLite keeps its own
options (`check_same_thread`, connect timeout) and is not given PostgreSQL-only
pool or server timeout options. Every value is validated at API, worker and
migration startup; invalid values stop the process rather than falling back.
Readiness waits at most `DATALENS_DB_READY_TIMEOUT_SECONDS` (default 2) for a
read-only `SELECT 1`. Database errors are reported as fixed safe categories
without connection strings, hostnames or credentials. No automatic retries are
added for non-idempotent operations.

**Dependency-aware readiness.** `GET /api/health` stays a lightweight liveness
check and never depends on PostgreSQL, Redis, S3 or the broker.
`GET /api/health/ready` checks only what the selected operating mode requires
and returns `503` with fixed safe categories when a required dependency is down:

| Operating mode | Required dependencies | Optional (`not_required`) |
|---|---|---|
| `DATALENS_ANALYZE_MODE=inline`, `DATALENS_SHARE_STORE=memory`, rate-limit backend `memory`, no S3 URL configured | None (the stateless local/demo mode) | Database, storage, broker, Redis limiter |
| Database share store (`DATALENS_SHARE_STORE=database`) | PostgreSQL (`SELECT 1`) and durable storage (local data directory writable, or S3 `HeadBucket` when configured) | Broker, Redis limiter unless selected |
| Queued analysis (`DATALENS_ANALYZE_MODE=celery`) | PostgreSQL, durable storage and the Celery broker | Redis limiter unless selected |
| Rate-limit backend `redis` | The Redis limiter (`PING` plus circuit state), in every mode | Unchanged for the other dependencies |

A configured S3 URL makes durable storage a required dependency even in inline
mode. Local durable storage is ready only when `DATALENS_DATA_DIR` exists and
is writable. S3 readiness performs one bounded `HeadBucket` request (no object
listing or bucket enumeration), so the configured credentials need bucket
head/read permission. Readiness responses contain only fixed statuses and
categories; they never expose URLs, hostnames, bucket names, credentials,
exception text or connection details. The endpoint is side-effect free: it does
not write data, create Redis keys or change limiter circuit state.

**Transactional share creation and cleanup.** With
`DATALENS_SHARE_STORE=database`, share creation, quota eviction and dead-row
cleanup run in one transaction protected by a transaction-scoped PostgreSQL
advisory lock, so separate API processes see one quota state. SQLite uses a
process lock plus `BEGIN IMMEDIATE` for tests and single-process development.
The existing quota values and oldest-expiring-first eviction order are
unchanged. Rows are removed inside the transaction, but stored objects are
deleted only after that transaction commits. If a transaction rolls back,
committed rows keep their objects. A failed insert, quota step or rollback
removes the newly written unreferenced object; if commit itself fails, its
outcome is uncertain and the new object is left in place rather than risking
deletion of a committed payload. Post-commit deletion checks that no other
non-revoked committed share still references the object with one targeted
query per object; the check runs after commit without holding the quota lock,
and it is best effort: a storage or reference-check failure leaves committed
database state intact, and there is no durable cleanup record or automatic
retry. Calling the cleanup helper again is safe and idempotent. Object reads
and deletes never run while the share quota lock or a database transaction is
open. The default in-memory share
store is unchanged. See `app/share_store.py` and `KNOWN_ISSUES.md` for the
remaining orphan-object limitation.

**Job attempt timestamps and stale sweeps.** A queued job's age is measured
from the current attempt's `attempt_queued_at` timestamp in the job `config`,
not from the original `AnalysisJob.created_at`, which is preserved for
historical reporting. Retrying a failed job resets `attempt_queued_at` to the
retry time in the same transactional update as the failed-to-queued reset
(and a refused publish restores the previous state). Published and unpublished
queued jobs both use that current-attempt age with their existing cutoffs
(`DATALENS_STALE_PUBLISHED_QUEUED_HOURS=72` and
`DATALENS_STALE_QUEUED_MINUTES=60`). Genuinely abandoned retries are still
swept, uploads of valid retries are kept, and legacy rows without the key fall
back to `created_at`. This is an additive config key, not a schema change; no
automatic production database upgrade is performed.

## Supported file formats
`.csv`, `.tsv`, `.xlsx`, `.xls` — column roles (date, revenue, profit,
category, region, customer, etc.) are auto-detected from the header names or
inferred from the data if the names don't match anything known.

## Project structure

```
Data_Lens/
  app/
    main.py                 — FastAPI app: serves both the API and the frontend
    understanding.py        — produces the DatasetProfile every downstream step consumes
    semantic_roles.py       — classifies each column into a semantic role
    domains.py               — scores which domain (healthcare/sales/etc.) the data belongs to
    analyzers/               — one plugin per domain (registry.py maps domain -> analyzer)
    analysis_planner.py      — decides which analyses to run and picks chart types
    executor_v2.py           — computes chart data for each planned analysis
    insight_engine.py        — positive findings
    weak_points.py           — problems, impact, priority, suggested action
    story_engine.py          — narrative arc over findings/weak points
    data_quality.py          — missing values, duplicates, outliers, quality score
    correlation_center.py    — correlation significance testing + multicollinearity (VIF)
    drivers.py               — "Why did it change?": splits a change by each dimension
    robustness.py            — re-runs headline numbers/correlations without extreme rows
    sensitive_data.py        — personal-data detection (column names and kinds, never values)
    hypothesis.py            — A/B mode: test selection, effect size, interval, verdict
    code_export.py           — template-based pandas script that reproduces the analysis
    kpi.py, insights.py, column_detector.py, planner.py, executor.py
                              — original sales-specific pipeline, kept running
                                alongside the domain-aware one (legacy fields in the API response)
    static/                   — the BUILT frontend (do not hand-edit — see below)
  frontend/                   — frontend SOURCE CODE (edit here, then rebuild)
  alembic.ini                 — Alembic config (database URL comes from the environment)
  migrations/                 — Alembic environment and versioned migrations (0001_baseline)
  requirements.txt
  run.py                      — launches the server + opens your browser
  start.bat                   — Windows one-click launcher
```

## If you want to change the frontend design or behavior

Edit files under `frontend/src/`, then rebuild into the backend's static
folder with one command (it builds `frontend/dist` and copies it over
`app/static`):

```powershell
cd frontend
npm install          # first time only
npm run build:static
```

Then just run `start.bat` (or `python run.py`) again — the server will pick
up the newly built files automatically since it serves whatever is in
`app/static`.

For active frontend development with hot-reload instead of rebuilding every
time, run the backend (`python run.py`) and, separately, `npm run dev`
inside `frontend/` — set `VITE_API_BASE=http://127.0.0.1:8000` in a
`frontend/.env` file so the dev server talks to your backend on a different
port.

## Deploying (Render)

`render.yaml` already describes the service. What it sets, and why:

| Setting | Value | Why |
|---|---|---|
| `healthCheckPath` | `/api/health` | Render restarts the service if it stops answering and waits for it before switching traffic |
| `PYTHON_VERSION` | `3.12.7` | the minor version CI tests on, instead of whatever Render defaults to |
| `DATALENS_MAX_FILE_MB` | `10` | the app's own default (250 MB) suits your own machine, not a 512 MB host (below) |
| `DATALENS_TRUSTED_PROXIES` | `1` | Render's proxy is what the app sees as the caller's address; without this, one rate-limit budget and one share quota are shared by every visitor |

**Why the upload cap is 10 MB on the free plan.** Measured on this app (single process, 9-column
sales-style CSV): it uses about 200 MB just to start, and peaks at roughly

| Upload | Peak memory |
|---|---|
| 600 rows | 246 MB |
| 50,000 rows (3 MB) | 355 MB |
| 200,000 rows (13 MB) | 397 MB |
| 500,000 rows (32 MB) | **619 MB** (over a 512 MB instance, which is killed and restarts) |

The cap is enforced while the file is being read, so an oversized upload is refused without being
loaded into memory first. On a larger plan, raise `DATALENS_MAX_FILE_MB`; wider files use more memory per MB,
so measure your own.

**What to expect on the free plan.**
- An idle service is spun down (after about 15 minutes) and the next visit waits roughly a minute for it to start.
- Share links are held in the server's memory for 24 hours, so a spin-down, restart or redeploy ends them.
  This is by design for the default in-memory share store (see `app/share_cache.py`), and worth knowing before sending a link to someone.
  The creator can revoke one early: creating a link also returns a `revoke_token`, which the
  Export menu keeps in that tab so its "Revoke share link" item can delete the link
  (`DELETE /api/share/{token}` with that value in `X-Share-Revoke`).
- There is no login: anyone with the address can upload and analyse. The two share endpoints are
  limited (30 creates and 120 reads a minute per address, see `app/rate_limit.py`). The expensive
  compute endpoints (`/api/analyze`, `/api/compare`, `/api/analyze-combined`, `/api/analyze-joined`,
  `/api/export/*`, `/api/filtered-reports` and `/api/hypothesis-test`) have a per-client budget
  (30 requests) and a global budget (120 requests) per 60-second window, configurable with
  `DATALENS_COMPUTE_CLIENT_LIMIT`, `DATALENS_COMPUTE_GLOBAL_LIMIT` and
  `DATALENS_COMPUTE_RATE_WINDOW_SECONDS`. Limits are checked before the request body is read and
  answer `429` with `Retry-After`; configure `DATALENS_TRUSTED_PROXIES` so `X-Forwarded-For` is not
  caller-controlled. Request bodies are refused over 25MB before they are parsed
  (`DATALENS_MAX_BODY_MB`; uploads keep their own cap). A combined upload checks the file count (at
  most 10) before reading and enforces the per-file cap and the cumulative cap (2 x
  `DATALENS_MAX_FILE_MB`) while streaming, so an oversized request stops part-way. Each address
  may hold 15MB / 20 share links out of the cache's 64MB. In the default inline mode nothing is
  stored beyond share links, but the server does the work for every request.
- **Rate-limit backends and Redis.** The default backend (`DATALENS_RATE_LIMIT_BACKEND=memory`)
  keeps counters in each API process: multiple workers or instances each get the full budget, so
  that mode is not distributed protection. Set `DATALENS_RATE_LIMIT_BACKEND=redis` and
  `DATALENS_RATE_LIMIT_REDIS_URL` to share counters across API processes and instances. Redis then
  stores atomic sliding-window counters for the share endpoints and for compute per-client and
  global budgets. A Lua script checks both budgets and records the request in one atomic step,
  uses Redis `TIME` for one shared clock and sets a TTL on every key. The client index is capped by
  `DATALENS_RATE_LIMIT_MAX_CLIENTS`; new clients over the cap are refused rather than growing Redis
  key storage without a bound. Optional settings: `DATALENS_RATE_LIMIT_KEY_PREFIX`,
  `DATALENS_RATE_LIMIT_REDIS_TIMEOUT_SECONDS`, `DATALENS_RATE_LIMIT_REDIS_RETRY_SECONDS` and
  `DATALENS_RATE_LIMIT_UNAVAILABLE_RETRY_AFTER_SECONDS`. **Failure policy:** Redis is not assumed to
  be present. All rate-limit settings are validated at startup; invalid values stop the app instead
  of falling back to a default. Selecting Redis also requires a valid URL. If Redis is unavailable, times out or returns an invalid reply, protected requests
  fail closed with HTTP `503`, `Retry-After` and `Cache-Control: no-store`. Failures never fall back
  to memory counters and never allow unlimited requests. After a failure each process fails closed
  for the retry delay, then tries Redis again automatically. The public error message is generic
  and contains no host, port, credential or backend exception detail. The Render deployment sets no
  Redis backend because no approved production Redis service exists; its effective backend stays
  `memory`. The local Compose stack defaults to Redis database 2, separate from the Celery broker
  and result backend.
- **Rate-limit observability and health checks.** Rate limiters keep low-cardinality in-process
  metrics: `rate_limit_requests_total` (labels `backend`, `limiter`, `outcome`
  `allowed|rejected_429|rejected_503`), `rate_limit_redis_command_latency_seconds` (labels
  `backend`, `limiter`; seconds), `rate_limit_redis_failures_total` (`category` and `operation`),
  `rate_limit_redis_initialization_failures_total`, `rate_limit_circuit_breaker_transitions_total`
  (`transition` `open|retry|recovery`) and `rate_limit_client_index_exhausted_total`. Labels use
  fixed vocabularies only; no IP address, client key, header, path, Redis URL, credential or
  exception text is used as a label. `GET /api/health/metrics` returns a JSON snapshot of this
  process's metrics only with an operator bearer token from `DATALENS_METRICS_TOKEN` (32 to 512
  visible ASCII characters, no spaces; keep it in the deployment secret store). Requests send
  `Authorization: Bearer <token>`. If the token is unset or invalid the endpoint fails closed with
  `503`; missing, malformed, or wrong authorization returns `401`; liveness and readiness remain
  public. Metrics reset on restart and are not aggregated across workers. Structured
  logs use logger `app.rate_limit` with `event=... backend=... limiter=...` and safe fields.
  Successful requests are not logged; rejections, 503s, Redis failures, initialization failures,
  client-index exhaustion and circuit transitions (`event=circuit_breaker_transition
  transition=open|retry|recovery`) are logged without secrets or client identifiers.
  `GET /api/health` remains liveness only and never touches PostgreSQL, Redis or object storage.
  `GET /api/health/ready` reports the limiter backend, Redis reachability, circuit state and whether
  the limiter is operational; it returns `503` when a Redis backend is unreachable or its circuit
  is open, and `200` for the memory backend. It also reports the selected `mode` (`analyze` and
  `share_store`) and per-dependency status for `database`, `storage` and `broker`. Only the
  dependencies the selected mode requires are checked; optional dependencies report
  `not_required` and never make the endpoint fail. See the dependency-readiness section below.
  Health endpoints are GET-only and do not spend rate-limit budgets; the readiness probe runs a
  read-only Redis `PING`, a read-only database `SELECT 1`, a local-directory check or one bounded
  S3 `HeadBucket`, and a bounded broker probe only when required. It never creates rate-limit keys
  or changes limiter circuit state. No Prometheus dependency was added; this keeps the existing
  minimal dependency set. Metrics and health details are per process and are not a
  production-readiness claim. Vendor-neutral alert definitions and the
  response runbook are in `docs/RATE_LIMIT_OPERATIONS_RUNBOOK.md`; no alert destination or delivery
  is configured, and no alert is actively sent.
- **Queued-mode job caps (F-2) and ordering (F-4).** When queued mode is used, a new upload or a
  retry is refused with `429` when queued plus processing jobs reach
  `DATALENS_MAX_OUTSTANDING_JOBS_GLOBAL` (default 100) or
  `DATALENS_MAX_OUTSTANDING_JOBS_PER_OWNER` (default 10). The admission check and row insert share
  one locked transaction (PostgreSQL advisory lock; SQLite uses a process lock and `BEGIN
  IMMEDIATE`). Rows commit first, objects are written second, and tasks are published last; a
  refused request leaves no job row, dataset row, object, cookie or new owner row behind.
  Production Celery remains disabled; do not change deployment settings or the queue for this.

**Anonymous sessions in queued mode (F-3).** The Render deployment does not set `DATALENS_ANALYZE_MODE`, so it stays
inline and stateless: no cookie, no database row. When queued mode (`DATALENS_ANALYZE_MODE=celery`) is used, each browser
gets an anonymous session cookie named `datalens_client` on its first queued write. The cookie is `HttpOnly`,
`SameSite=Lax`, host-only and `Secure` on HTTPS; it carries a random token and the database stores only a one-way
derived owner id. The owner is a `User` row with an `@anonymous.invalid` address and a password hash no password can
match; it is not an account.

- **Protected endpoints:** `GET /api/datasets`, `GET /api/datasets/{dataset_id}`, `GET /api/jobs/{job_id}`,
  `GET /api/jobs/{job_id}/download`, `POST /api/jobs/{job_id}/cancel` and `POST /api/jobs/{job_id}/retry` return `404`
  for a missing, foreign, malformed or expired session. The queued creation endpoints (`/api/analyze`, `/api/compare`,
  `/api/analyze-combined`, `/api/analyze-joined`, `/api/export/*`) set the cookie when they store a job.
- **Expiration is server-side:** expiry uses the owner row's `User.created_at` and `DATALENS_CLIENT_SESSION_HOURS`
  (default 24). Replaying an expired token does not restore access; a new queued write mints a new session.
- **Configuration:** `DATALENS_CLIENT_SESSION_HOURS` (default 24), `DATALENS_COOKIE_SECURE` (`auto` default, or
  `always`/`never`) and `DATALENS_TRUSTED_PROXIES` (0 by default; Render sets 1) control the session. In `auto` mode,
  `X-Forwarded-Proto` is trusted only when the declared proxy count is met; see `.env.example`.
- **Legacy rows fail closed:** rows under the old shared `anonymous@datalens.local` owner are not reachable from any
  session. They are not deleted.
- **Retention mismatch:** the session lives 24 hours, a published queued job may wait up to 72 hours
  (`DATALENS_STALE_PUBLISHED_QUEUED_HOURS`), and a finished job's objects are kept for 24 hours
  (`DATALENS_RETENTION_HOURS`). Do not change these defaults without a separate retention decision.
- **Known limits:** no server-side token revocation, anonymous `User` rows are not pruned (Stage 4), CSRF protection
  relies on `SameSite=Lax`, and production Celery remains disabled pending approval; F-2, F-4 and F-7 remain open
  gates. This is not a claim of production readiness.

**Before you deploy, refresh the frontend.** `npm run build:static` in `frontend/` builds the SPA and
copies it into `app/static`, which is what the server serves. `npm run build` alone only writes
`frontend/dist`, which nothing serves — so a deploy after that ships the new backend with the old frontend.
CI fails when `app/static` does not match `frontend/src`, so this cannot drift unnoticed.

**Check a deployment.** This runs against the live address; it builds and starts nothing, waits for a sleeping
instance to wake, and changes nothing except one tiny share link that expires in 24 hours:

```powershell
$env:LIVE_URL = "https://your-app.onrender.com"
cd frontend
npm run test:live
```

It checks that the deployed frontend is the current build (and tells you the exact commands if it is
stale), that the upload cap is set to a safe value, and that the main features work against the real server,
including that the share API refuses personal data.

## Notes
- In the default inline mode nothing is persisted or sent anywhere beyond your own machine — each
  upload is processed in memory and discarded after the response is sent
  (the one exception is a share link, which a deployed server keeps in memory for 24 hours).
  Queued mode (`DATALENS_ANALYZE_MODE=celery`) stores temporary dataset and job rows under an anonymous session
  owner, as described above.
- If you ever move or rename this folder, delete `venv` and let `start.bat`
  recreate it — virtual environments hard-code absolute paths and break if
  the folder moves.

## Roadmap
- More domains (Retail, Manufacturing, Agriculture, Sports, Marketing,
  Customer Support)
- Interactive filtering (date/region/category filters live-updating charts)
- Global search across charts/insights/findings
- Trend forecasting on time-series measures
- PDF export
- Auth + persistence — an open product decision, not a default: this app
  is currently pitched as "nothing is stored," and adding accounts
  reverses that. See `HANDOFF.md` for the full reasoning.


## Testing

Three layers, from fast to realistic. All run in CI (`.github/workflows/ci.yml`).

| Layer | Command | What it covers |
|-------|---------|----------------|
| Backend (pytest) — 1,074 tests | `python -m pytest tests/` | the analysis pipeline, API endpoints, statistics, real-Redis shared rate-limit, observability and multi-process resilience tests (when `DATALENS_TEST_REDIS_URL` is set; CI sets `DATALENS_TEST_REDIS_REQUIRED=1`), and a **contract test** that fails if `/api/analyze` drops or retypes a field the frontend relies on |
| Frontend (Vitest) — 443 tests | `cd frontend && npm test` | pure logic (filtering, query builder, snapshots, masking, API client), every panel rendered in jsdom, the whole `<App />` driven from a *real* captured backend response, and a source scan that fails on JS unicode escapes written in JSX text (they render literally and build clean) |
| End to end (Playwright) — 13 tests | `cd frontend && npm run test:e2e` | a real browser against the real server: upload, dashboard, query builder, Present, navigation; the hypothesis test; **downloading the exported Python script and running it**; the personal-data guard, including that a masked share request contains no real customer ids, and that the share API itself refuses personal data from a caller that skips the UI; the driver and robustness panels, and that after filtering through the real filter bar they show **the same answer as uploading the pre-filtered file**; and a WCAG contrast check of the warning in both themes. Any uncaught exception or console error fails a test |

A few tests are worth singling out because they check the *answer*, not just that code runs:

- **Round trip:** the generated pandas script is executed on the sample datasets and every analysis and headline number is compared to what the dashboard computed.
- **Calibration:** with no real difference between groups, about 5% of 600 simulated hypothesis tests must come out significant; with a real effect, over 90% must, and none may point the wrong way. A miswired p-value fails this even when every unit test passes.
- **Agreement with the real pipeline:** the reports recomputed for a filter are compared with running the whole upload pipeline on the pre-filtered file (3 datasets × 4 filters), and must match.
- **Mutation-checked guards:** the share enforcement and the contrast check were each verified by switching the protection off and confirming the tests fail.
- **Independent cross-checks:** the Welch interval equals SciPy's exactly, and the Newcombe interval is rebuilt from SciPy's own Wilson intervals.

First run of the browser test: `cd frontend && npx playwright install chromium`.
If you can't download browsers, point `PLAYWRIGHT_CHROMIUM_EXECUTABLE` at any Chromium/Chrome binary.
The exported-script test needs `python` (or `python3`, or `$PYTHON`) on the PATH.

**Distributed rate-limit tests.** Start a local Redis 7 server (for example
`redis-server --port 6379 --save "" --appendonly no`) and run the real-Redis module
with a separate logical database:

```bash
DATALENS_TEST_REDIS_URL=redis://127.0.0.1:6379/15 DATALENS_TEST_REDIS_REQUIRED=1 \
  python -m pytest tests/test_distributed_rate_limit.py tests/test_rate_limit_observability.py -q
```

Without `DATALENS_TEST_REDIS_URL` the real-Redis tests skip locally; CI sets it to a Redis 7
service and sets `DATALENS_TEST_REDIS_REQUIRED=1`, so missing or unreachable Redis fails instead of
skipping. The tests use real Redis for shared per-client and global budgets, atomic concurrent
increments, window reset and TTL expiry, bounded client keys, trusted-proxy keys, fail-closed error
responses, timeout recovery, metrics and circuit transitions, readiness during outages and
recovery, and two real API processes sharing one Redis. Log and diagnostic safety checks assert
that client addresses, cookies, authorization headers, request bodies, Redis URLs and credentials,
and exception messages never appear in rate-limit logs, metrics or readiness responses.

**Load tests, multi-process checks and Redis failure drills.** The repeatable
load suite runs local API processes and a dedicated Redis against synthetic
payloads only. The failure drills cover Redis down before/after startup,
timeouts, recovery, empty restart, script/command errors and client-index
exhaustion. See `docs/RATE_LIMIT_LOAD_AND_FAILURE_TESTS.md` for the measured
local baseline, every scenario and its limits:

```bash
# Deterministic multi-process subset (also runs in CI)
DATALENS_TEST_REDIS_URL=redis://127.0.0.1:6379/15 DATALENS_TEST_REDIS_REQUIRED=1 \
  python -m pytest tests/test_rate_limit_load_resilience.py -q

# Load scenarios and failure drills (each starts its own local processes)
python scripts/rate_limit_load_test.py --scenario all --output load-all.json
python scripts/rate_limit_failure_drills.py --scenario all --output drills-all.json
```

After an intentional change to the API response shape, refresh the captured fixture:
`python scripts/regenerate_frontend_fixture.py`, then re-run `npm test`.

To regenerate the screenshots in this README from the running app:
`cd frontend && DATALENS_SCREENSHOTS=1 npx playwright test e2e/screenshots.spec.js`
(skipped otherwise, so CI never runs it).
## Data Security and Privacy

DataLens follows a privacy-first approach to dataset analysis.

- **Temporary analysis:** Users can analyse datasets without creating an account.
- **Session isolation:** Anonymous queued jobs and datasets are associated with individual browser sessions.
- **Protected access:** Dataset and job access is restricted to the owning session.
- **Secure database migrations:** Alembic manages schema changes with explicit verification for existing databases.
- **Input validation:** Uploaded datasets and API requests are subject to server-side validation.
- **Controlled persistence:** Persistent workspaces are intended to remain opt-in rather than mandatory.

### Database Migration Verification

Before applying database migrations, check the current schema:

```bash
python -m app.migrate check
```

For an existing unversioned database, verify compatibility before adoption:

```bash
python -m app.migrate verify 0001_baseline
```

Existing databases must not be automatically stamped or upgraded without successful schema verification.
data manipulation up next
## Production Readiness & Development Status

DataLens is actively evolving from a privacy-first data analysis platform toward a reliable, production-oriented application.

### Implemented Engineering Foundations

- **Privacy and ownership:** Anonymous session ownership, protected dataset and job access, and secure share-link handling.
- **Rate limiting:** Per-client and global request limits, with an optional distributed Redis-backed implementation.
- **Operational visibility:** Rate-limit metrics, structured logging, protected diagnostics and readiness checks.
- **Database migrations:** Alembic-based schema management with explicit adoption and verification for existing databases.
- **Upload protection:** Request-size limits, streaming upload handling and file-path security controls.
- **Testing:** Backend, PostgreSQL, Redis integration, frontend, Docker and Playwright CI coverage.
- **Resilience testing:** Multi-process rate-limit tests, Redis failure drills and repeatable load-testing tools.

### Current Development Priorities

The project is not yet considered production-ready. Current engineering priorities include:

- Reliable database and object-storage backups with verified restoration.
- Durable object deletion and retention enforcement.
- Database connection resilience and dependency-aware readiness.
- Reliable background-job recovery and retry handling.
- Strict object-storage configuration validation.
- Improved upload resource controls and operational monitoring.

### Development Philosophy

DataLens follows an incremental engineering approach:

1. Identify and document reliability or security gaps.
2. Implement focused changes on dedicated feature branches.
3. Add regression and integration tests.
4. Validate changes through GitHub Actions.
5. Review and merge changes into `develop` before considering production releases.

Production deployment settings, secrets and databases are kept separate from development and testing workflows.

## Contribution Workflow

DataLens follows a pull-request-based development workflow:

- `main` is the protected production branch.
- `develop` is the integration branch.
- New features and fixes should use dedicated feature branches.
- Pull requests should target `develop`.
- CI checks should pass before merging.
- Direct pushes and force pushes to `main` are restricted.

This keeps changes reviewable, tested, and separate from production releases.
