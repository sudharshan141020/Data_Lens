# Rate-Limit Load Tests, Multi-Process Checks and Redis Failure Drills

Last measured: 2026-12-29 on the project's sandbox VM.

This document describes the local load-testing and resilience-testing suite for
the Redis-backed rate limiter and the protected API endpoints. It records what
was measured, how to reproduce each test, what failed and was fixed, and the
remaining limits. All numbers are local loopback measurements on a small shared
VM. **They are not production capacity claims.** No Render production service,
production Redis, production secret, database, Celery worker, deployment
configuration or rate-limit threshold was changed.

## 1. Scope and safety

- Every tool starts its own processes on `127.0.0.1` only: one or more real
  `uvicorn` API processes and (where needed) a dedicated `redis-server` process
  with `--save "" --appendonly no` (no persistence).
- Requests use small synthetic payloads (`scripts/load_harness.py`). No
  production data, personal data, dataset files or external network services are
  used.
- Each run uses a unique rate-limit key prefix and deletes only keys under that
  prefix (never `FLUSHDB`).
- The operator metrics token used by the tools is a fixed local test-only value,
  not a deployment secret. Drill checks scan API logs and responses for secrets
  and internal details.
- The tools never contact Render, a remote Redis, or a shared database.

## 2. Architecture reviewed and bottlenecks found

Files reviewed: `app/rate_limit.py`, `app/main.py`, `docker-compose.yml`,
`.github/workflows/ci.yml`, `.env.example`, `requirements.txt`, and the existing
rate-limit test modules (`tests/test_rate_limit*.py`,
`tests/test_distributed_rate_limit.py`, `tests/test_compute_rate_limit.py`).

How the protected path works today:

- `ComputeRateLimitMiddleware` (outermost) covers ten compute endpoints and
  checks a per-client plus a global sliding window in one atomic Lua script on
  Redis. `ShareCreateRateLimitMiddleware` covers `POST /api/share` before the
  body is read. `GET /api/share/{token}` enforces its own share-read limiter
  inside the handler.
- The Redis backend uses one Lua script call per protected request, Redis
  `TIME` as the shared clock, sorted sets per key, a TTL of window + 1 s, and a
  bounded per-namespace client index. On Redis errors each process opens a
  short circuit breaker for `DATALENS_RATE_LIMIT_REDIS_RETRY_SECONDS` and fails
  closed with `503`.
- `GET /api/health` is liveness only. `GET /api/health/ready` performs a
  read-only `PING`. `GET /api/health/metrics` is a protected per-process snapshot.

Bottlenecks observed from the measurements:

1. **The API process is CPU-bound on the synthetic compute endpoint.** One
   uvicorn process used about 1.3-1.4 CPU cores at 8-16 workers and delivered
   about 147-170 requests/s across two full runs. Raising concurrency from 8 to
   16 did not raise throughput; it raised p50 latency from about 49 ms to about
   105 ms. The load generator runs in the same 2-vCPU VM and competes for the
   same CPU, so part of the latency is generator/thread scheduling overhead.
   This is the main limit on single-process synthetic compute throughput.
2. **Rejection is much cheaper than computation.** A rejected request returns
   after the limiter script without running the endpoint. The spike scenario
   measured about 1,227 requests/s while 96% of requests were `429`.
3. **Redis itself was not the bottleneck.** Server-side `INFO commandstats`
   showed 20.6-50.8 microseconds per script call (average `evalsha`/`eval`),
   and Redis CPU time was 0.01-0.16 s per scenario. No Redis `LATENCY` event
   above the 1 ms threshold was recorded.
4. **Application-level "Redis command latency" is higher than server-side
   command time.** The in-process histogram measures the awaited call from the
   API process (pool/connection wait and event-loop/thread scheduling included):
   mean 3.7-20.1 ms across scenarios. It is reported as observed, not as pure
   Redis processing time.
5. **Import/RSS baseline is large.** Each API process starts around 399-406 MB
   RSS (pandas/scipy/reportlab and the rest of the app import at startup) and
   took roughly 2-4 s to become healthy on this VM.
6. **Process/connection counts stayed bounded.** Redis keys matched the expected
   bound per scenario (for example 102 keys for 1 global set + 1 client index +
   100 accepted clients; 3 keys for one client), and repeated outage cycles kept
   the same Redis connection count and 3 keys.

Existing tests already covered single-process atomicity, basic fail-closed
behavior, metrics and two-process sequential budgets. The new work adds the
repeatable load scenarios, concurrent multi-process checks, restart/expiry
checks and the Redis failure drills; no existing test was duplicated as a load
scenario.

## 3. Tooling

| File | Purpose |
|---|---|
| `scripts/load_harness.py` | Local helpers: dedicated Redis, API process launcher, synthetic payloads, HTTP/Redis/proc metrics, percentile and histogram helpers. |
| `scripts/rate_limit_load_test.py` | Repeatable load scenarios and JSON benchmark report. Not collected by pytest. |
| `scripts/rate_limit_failure_drills.py` | Controlled Redis failure drills A-G and repeated recovery cycles. Not collected by pytest. |
| `tests/test_rate_limit_load_resilience.py` | Small deterministic multi-process subset that runs in pytest and CI. |

`redis-server` is found from `--redis-server`, `REDIS_SERVER_BIN`, `PATH`, or
`/tmp/redis-*/src/redis-server`. The tools were verified with Redis 7.2.5.

### Load scenarios

| Scenario | Shape | What it checks |
|---|---|---|
| `normal` | 1 API process, 8 workers, 3 s, ample budget | Steady baseline throughput and latency. |
| `spike` | Warm 1 worker for 0.4 s, then 40 concurrent workers for 2 s, client budget 100 | Sudden spike; exactly 100 allowed, the rest `429`. |
| `sustained` | 1 API process, 16 workers, 5 s, ample budget | Sustained concurrency, tail latency, CPU. |
| `distinct_clients` | 200 fixed requests, 32 workers, unique `X-Forwarded-For` per request, global budget 100 | Shared global budget across many identities; bounded client keys. |
| `multi_worker` | 2 separate API processes, 24 workers, 120 fixed requests from one client, per-client budget 60 | Shared per-client budget across processes under concurrency. |
| `multi_worker_global` | 2 separate API processes, 16 workers, 80 distinct clients, global budget 40 | Shared global budget across processes under concurrency. |
| `boundary` | 1 worker, 15 sequential requests against limit 10 with a 2 s window, then 3 requests after the window | Exact boundary, `Retry-After`, and sliding-window reset. |
| `same_client` | 60 simultaneous requests from one client (barrier start), budget 20 | Atomic same-client race; exactly 20 allowed. |
| `mixed_share_compute` | 24 workers, 4 s, 50% compute / 25% share-create / 25% share-read, per-endpoint budgets | Mixed limiter roles, `429` headers across all paths, per-role metrics. |

Per-scenario output includes: requests/s, successful responses, `429` and `503`
rates, transport errors/timeouts, p50/p95/p99 latency, per-path status counts,
per-limit-role metrics, Redis server-side script time per call, Redis memory,
Redis `LATENCY` events, process CPU seconds/percent, RSS, and consistency
checks (expected allowed count, no unexpected 5xx, rejection headers/body,
metrics matching observed statuses, no leaked internal detail).

### Redis failure drills

| Drill | Setup |
|---|---|
| A | Redis is not running when the API starts. Requests fail closed; Redis is started later on the same port. |
| B | Redis is healthy, two requests succeed, then Redis is stopped. The next request would fit the 3-request client budget; it must return `503`, not `200`/`429`. |
| C | Redis answers, then `CLIENT PAUSE 700 ALL` makes it stop replying. A request with a 150 ms client timeout must return `503` quickly, the next must short-circuit through the open circuit, then recover. |
| D | Four failed requests over several retry cooldowns, then Redis returns. Recovery must be automatic. |
| E | A 3-request window is spent (3 x `200`, then `429`), Redis is restarted empty, and fresh requests must work with a new full budget. |
| F | An ACL user allows all commands except `EVAL`, `EVALSHA` and `SCRIPT`. The limiter must classify the error, fail closed, keep the password out of logs/responses, and recover after the ACL is fixed. |
| G | `DATALENS_RATE_LIMIT_MAX_CLIENTS=3`. Three clients are allowed, new clients get `429` (not `503`) with no new key; after window expiry a new client is allowed and keys expire. |
| recovery | Three cycles of normal traffic -> Redis stopped -> 11 requests fail closed -> Redis returns -> renewed traffic. |

Each drill also checks `Cache-Control: no-store`, `Retry-After`, generic body
text, no secret or infrastructure text in responses/logs, circuit metrics, and
that liveness/readiness/metrics endpoints keep the expected status.

## 4. Environment and benchmark configuration

Measured on 2026-12-29 in the sandbox VM:

| Item | Value |
|---|---|
| Platform | Linux 4.19.0-gvisor x86_64 (Ubuntu glibc 2.39) |
| CPU / RAM | 2 vCPU, 4 GiB RAM |
| Python | 3.12.3 |
| Redis | 7.2.5 (loopback, `--save "" --appendonly no`, `--latency-monitor-threshold 1`) |
| redis-py / FastAPI / uvicorn | 8.2.1 / 0.168.1 / 0.57.0 |
| Load generator | Python threads in the same VM as the API and Redis (`http.client` keep-alive per worker) |
| API processes | 1 for most scenarios, 2 for `multi_worker` and `multi_worker_global` |
| Trusted proxies | `DATALENS_TRUSTED_PROXIES=1`; client identity is the right-most `X-Forwarded-For` address |
| Analyze mode / share store | `inline` / `memory`; no database or Celery involved |

Because the load generator, API and Redis share 2 vCPUs, the throughput numbers
are a lower bound for a dedicated machine. They are also local measurements,
not production forecasts.

## 5. Measured load baseline

Full run: `python scripts/rate_limit_load_test.py --scenario all --output load-all.json`
(all checks passed). Latency is client-observed request time in milliseconds.

| Scenario / phase | Workers | Requests | RPS | OK | 429 | 503 | Errors | p50 | p95 | p99 |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| normal / normal_traffic (3 s) | 8 | 471 | 154.92 | 471 | 0 | 0 | 0 | 49.41 | 68.54 | 130.18 |
| spike / warm (0.4 s) | 1 | 59 | 145.99 | 59 | 0 | 0 | 0 | 5.37 | 6.91 | 84.73 |
| spike / spike (2 s) | 40 | 2470 | 1226.51 | 100 | 2370 | 0 | 0 | 16.73 | 86.54 | 288.48 |
| sustained / sustained_concurrency (5 s) | 16 | 747 | 147.27 | 747 | 0 | 0 | 0 | 104.63 | 156.18 | 197.88 |
| distinct_clients / many_clients (fixed) | 32 | 200 | 249.86 | 100 | 100 | 0 | 0 | 140.60 | 353.58 | 589.40 |
| multi_worker / same_client_across_processes (fixed, 2 processes) | 24 | 120 | 253.68 | 60 | 60 | 0 | 0 | 67.69 | 206.23 | 213.82 |
| multi_worker_global / global_across_processes (fixed, 2 processes) | 16 | 80 | 220.63 | 40 | 40 | 0 | 0 | 56.33 | 182.49 | 188.76 |
| boundary / at_and_over_limit (fixed) | 1 | 15 | 114.30 | 10 | 5 | 0 | 0 | 4.93 | 78.82 | 78.82 |
| boundary / after_window_reset (fixed, 2.3 s wait) | 1 | 3 | 174.52 | 3 | 0 | 0 | 0 | 5.95 | 5.96 | 5.96 |
| same_client / simultaneous_same_client (barrier) | 60 | 60 | 223.87 | 20 | 40 | 0 | 0 | 237.85 | 251.38 | 252.71 |
| mixed_share_compute / mixed (4 s) | 24 | 902 | 220.90 | 797 | 105 | 0 | 0 | 113.03 | 173.65 | 217.45 |

Mixed-path breakdown (same run): compute 452 allowed / 0 rejected; share-create
120 allowed / 105 rejected (limit 120); share-read 225 allowed / 0 rejected
(limit 300). Every `429` had `Retry-After`, `Cache-Control: no-store` and the
standard rejection message. There were no `503` responses, no 5xx responses and
no transport errors or timeouts in any load scenario.

Run-to-run variance: an earlier full run on the same VM measured sustained
compute at 169.98 RPS (p95 131.25 ms) versus 147.27 RPS (p95 156.18 ms) in the
final run. The deterministic fixed-total scenarios produced the expected
allowed/rejected counts in every run.

### CPU and memory

API process values are from the same final run. CPU percent is relative to one
core for that process over the scenario; the API, load generator and Redis share
the 2-vCPU VM.

| Scenario | API CPU seconds | API CPU % of one core | API RSS start -> end/peak (MB) | Redis memory before -> after (KB) | Redis CPU (s) |
|---|---:|---:|---|---|---:|
| normal | 4.25 | 139.6 | 401 -> 430 | 979 -> 1449 | 0.05 |
| spike | 2.37 | 97.6 | 403 -> 449 | 979 -> 1897 | 0.16 |
| sustained | 7.07 | 139.3 | 402 -> 441 | 979 -> 1691 | 0.13 |
| distinct_clients | 1.06 | 131.7 | 403 -> 469 | 979 -> 2082 | 0.04 |
| multi_worker (2 processes) | 0.36 + 0.36 | 75.1 each | 405 -> 445 / 402 -> 437 | 979 -> 1703 | 0.02 |
| multi_worker_global (2 processes) | 0.24 + 0.30 | 65.0 / 81.2 | 402 -> 421 / 398 -> 430 | 979 -> 1673 | 0.01 |
| boundary | 0.17 | 6.9 | 403 -> 419 | 979 -> 1238 | 0.00 |
| same_client | 0.27 | 99.3 | 404 -> 458 | 979 -> 2290 | 0.01 |
| mixed_share_compute | 5.53 | 135.2 | 399 -> 463 | 979 -> 1645 | 0.06 |

### Redis command latency and keys

- **Server-side (`INFO commandstats`):** average script call time was
  20.58-50.81 microseconds across scenarios (for example 50.81 microseconds over
  472 calls in normal; 49.12 microseconds over 905 calls in mixed). Redis
  recorded no `LATENCY` events at the 1 ms threshold.
- **In-process histogram (`rate_limit_redis_command_latency_seconds`, bucket
  approximation):** mean 3.71 ms (p95 9.22 ms) in normal; 10.95 ms (p95
  24.25 ms) in sustained; 16.78 ms for compute and 6.99 ms for share-read in
  mixed. This includes waiting inside the busy API process and is not a pure
  Redis server latency.
- **Keys:** normal/sustained/restart windows ended with 3 keys (global set,
  client index, one client set); `distinct_clients` ended with 102 keys (global,
  index, 100 accepted client sets); `multi_worker_global` ended with 42 keys
  (global, index, 40 accepted clients); mixed ended with 7 keys. All limiter
  keys carry a TTL of window + 1 s; rejected requests create no key.

## 6. Multi-process and distributed behavior evidence

`tests/test_rate_limit_load_resilience.py` (5 tests) and the `multi_worker*`
load scenarios verify real separate API processes sharing one Redis:

- **Concurrent shared per-client limit:** 24 simultaneous requests split across
  two API processes against client limit 8 produced exactly 8 x `200` and
  16 x `429` (not 16 allowed). Per-process metrics each counted only their own
  12 requests, while the shared Redis global set held 8 entries.
- **Concurrent shared global limit:** 30 distinct clients across two processes
  against global limit 10 produced exactly 10 x `200`, 20 x `429`, and 12
  Redis keys (global + index + 10 accepted clients); rejected clients got no key.
- **API process restart with Redis available:** after spending 2 of 3 requests
  through API process 1, stopping and restarting that process (same Redis, same
  prefix) allowed the 3rd request through the replacement process and refused
  the 4th through the other process with `429` and `Retry-After`.
- **Counter expiry and recovery:** with a 1 s window across two processes, two
  allowed requests and one `429` were followed by a `200` after the window
  elapsed; key PTTL stayed bounded at <= 2 s (window + 1 s).
- **Load scenarios:** `multi_worker` produced exactly 60 allowed / 60 rejected
  out of 120 requests across two processes (limit 60); `multi_worker_global`
  produced exactly 40 allowed / 40 rejected out of 80 distinct clients across
  two processes (global limit 40).
- **Redis available during API restart:** nothing was restarted in Redis during
  the API process restart test; the shared counters remained in Redis and the
  replacement process saw them immediately.

## 7. Redis failure drill results

Run: `python scripts/rate_limit_failure_drills.py --scenario all --output drills-all.json`.
All 8 drills passed (233 checks total).

| Drill | Observed status sequence | Key evidence |
|---|---|---|
| A. Redis down before startup | `503, 503, 200` | First request failed in 2.4 ms (connection refused); second short-circuited in 0.7 ms; liveness `200`, readiness `503`; 2 `rejected_503`, 1 open transition, 1 Redis failure; after Redis started, request recovered to `200` without restart. |
| B. Redis down after startup | `200, 200, 503, 503, 200` | Third request would have fit the 3-request budget; it returned `503`, so there was no memory fallback or unlimited allow. Liveness `200`, readiness `503`; connection failure counted once; recovery to `200` after Redis returned. |
| C. Redis slow / timeout | `200, 503, 503, 200` | Timed-out request returned `503` in 153 ms with a 150 ms client timeout; open-circuit request returned in 0.9 ms; timeout category counted once; recovered to `200` after the pause ended. |
| D. Recovery after outage | outage `503 x4`; recovery `200` on first probe | Multiple retry cooldowns elapsed while Redis was down; readiness `503` during outage, `200` after; automatic recovery without restart. |
| E. Redis restart loses counters | before `200,200,200,429`; after `200,200,429` | Keys dropped from 3 to 0 on restart; fresh budget of 3 allowed 3 requests then `429`; no stale `429`; no transient `503` (redis-py reconnected cleanly); 3 keys recreated with bounded TTL. |
| F. Script / command errors | `503, 503, 200` | ACL denied `EVAL`/`EVALSHA`/`SCRIPT`; error classified as `script`, generic `503` body, password/username/URL absent from logs and responses; both requests failed closed until ACL fixed, then `200` and readiness `200`. |
| G. Client index exhausted | `200 x3`, `429, 429`, existing client `200`, new client after expiry `200` | Capped at 5 keys (3 clients + index + global); refused clients created no key; `client_index_exhausted` metric = 2, no `503`; keys expired by 3.4 s; new client allowed with 3 bounded keys. |

Header/body checks in every drill: `503` had `Retry-After: 5`,
`Cache-Control: no-store`, and the generic `Rate limiting is temporarily
unavailable. Try again shortly.` detail; `429` had `Retry-After` in range,
`Cache-Control: no-store` and the standard rejection detail. No response body
contained `redis`, `127.0.0.1`, the Redis port, passwords, usernames, exception
names or tracebacks. Log checks for metrics token, Redis URL, limiter password
and client addresses all passed.

Expected fail-closed behavior was observed in A-F: unavailable, timed-out and
errored Redis produced `503` with no fallback. No unexpected application crash
or defect appeared in any drill after the `Cache-Control` fix below.

## 8. Recovery and stability cycles

Drill `recovery` ran three cycles of: 5 normal requests (`200`), Redis stopped,
first request `503` plus 10 more open-circuit requests (`503`), Redis started,
probe and 5 renewed requests (`200`).

| Cycle | 503 count | Open transitions | Redis failures recorded | Allowed count | Recovery probe | 10 open-circuit requests | Connected clients | Keys |
|---|---:|---:|---:|---:|---|---:|---:|---:|
| 1 | 11 | 1 | 1 | 5 | `[200]` | 6.6 ms total | 5 | 3 |
| 2 | 11 | 1 | 1 | 5 | `[200]` | 7.2 ms total | 5 | 3 |
| 3 | 11 | 1 | 1 | 5 | `[200]` | 7.1 ms total | 5 | 3 |

- The API stayed responsive (`/api/health` 200 and `/api/health/metrics` 200
  during every outage) and recovered automatically every cycle.
- Circuit breaker opened once per outage and closed again on the first probe.
- Only one Redis failure was recorded per outage while 11 requests were
  refused, and 10 open-circuit requests took about 7 ms total, so there was no
  per-request retry loop against the dead backend.
- Redis `connected_clients` stayed at 5 after each recovery and key count stayed
  at 3 with bounded TTLs, so no connection or key leak was observed.
- Metrics matched the observed requests within the documented per-process
  scope (this drill used one API process).

## 9. Defect found and fixed

**`GET /api/share/{token}` rate-limit `429` was missing `Cache-Control: no-store`.**
The mixed load scenario found 20 share-read `429` responses without
`Cache-Control: no-store`. The share-create and compute middleware `429`
responses and all `503` responses already had `no-store`; the share-read
handler (`app/main.py`, `_enforce_rate_limit`) only set `Retry-After`. Fixed by
adding `Cache-Control: no-store` to that `429` path. Regression assertions were
added to `tests/test_rate_limit.py` and `tests/test_distributed_rate_limit.py`.
After the fix, the mixed scenario and the full load/drill runs passed.

No other product defect was found. Harness-only issues encountered and fixed
during development (not product bugs): redis-py 8 returned `INFO` as a parsed
dict rather than a string, so the metrics parser accepts both forms; the
recovery drill originally measured its "normal allowed" delta from the wrong
baseline.

## 10. CI integration

- **Included in CI:** `tests/test_rate_limit_load_resilience.py` is collected
  by the existing backend pytest job in `.github/workflows/ci.yml`. That job
  already runs a Redis 7 service and sets `DATALENS_TEST_REDIS_URL` and
  `DATALENS_TEST_REDIS_REQUIRED=1`, so the tests run against real Redis and fail
  when Redis is missing. The new module ran in about 25 s locally; all five
  tests are deterministic fixed-count checks (no duration-based load and no
  throughput assertion).
- **Not in CI:** `scripts/rate_limit_load_test.py` and
  `scripts/rate_limit_failure_drills.py` are not named `test_*` and are not
  collected by pytest. They spawn dedicated Redis processes, stop/restart Redis,
  and measure timing/throughput; running them in ordinary CI would add minutes
  and timing-sensitive results. They are run manually in an isolated local
  environment, as documented here.
- No workflow file change was needed. No load test targets production or any
  external live service.

## 11. Limitations

- All results are local loopback measurements on a 2-vCPU shared VM with the
  load generator in the same VM. Do not treat them as production capacity,
  multi-host throughput or latency guarantees.
- The synthetic compute endpoint (`/api/hypothesis-test`) is small; larger
  analyses have different CPU and memory costs and were not load-tested here.
- Redis latency has two views: exact server-side average from `INFO
  commandstats`, and bucket-approximate in-process histogram percentiles that
  include waiting inside the API process. No per-command server-side percentile
  log was collected; the 1 ms latency-monitor threshold recorded no events.
- The Redis backend remains one Redis endpoint with no Sentinel, Cluster,
  replication or persistence. A Redis restart without data loses counters and
  temporarily restores a fresh budget (drill E). Recovery depends on Redis
  becoming reachable again; while it is down, protected endpoints fail closed.
- Metrics and circuit state are per API process and reset on restart, as
  documented in Phase 3/4. Load and recovery checks compare per-process metrics
  with observed requests for the requests that process served.
- The drills simulate outages by stopping the local Redis process, pausing
  clients (`CLIENT PAUSE`), restarting empty, and denying script commands via
  ACL. They do not simulate packet loss, DNS failure, TLS errors, Redis disk
  failure, replication failover or multi-host network partitions.
- Drill F's ACL denial produces a permission `ResponseError`; other malformed
  reply shapes are covered by existing unit tests, not by a real-Redis drill.
- CI runs only the deterministic subset. Full load and drill runs rely on
  manual execution and a local `redis-server` binary.
- Frontend tests, Playwright E2E, Docker image checks and PostgreSQL-only test
  modules were not run locally for this change because no frontend, deploy,
  container or database code changed; they are left to CI.

## 12. Reproduction commands

Run from the repository root. Start a local Redis 7 server for the pytest
subset (the load and drill scripts start their own dedicated Redis servers, but
accept `--redis-server PATH` or `REDIS_SERVER_BIN`):

```bash
# Local Redis 7 for the pytest subset (no persistence, loopback only)
redis-server --port 6379 --save "" --appendonly no

# Deterministic CI-style subset (skips without Redis locally; fails if required)
DATALENS_TEST_REDIS_URL=redis://127.0.0.1:6379/15 DATALENS_TEST_REDIS_REQUIRED=1 \
  python -m pytest tests/test_rate_limit_load_resilience.py -q

# Full load suite or one scenario
python scripts/rate_limit_load_test.py --scenario all --output load-all.json
python scripts/rate_limit_load_test.py --scenario normal --duration 3 --output load-normal.json
python scripts/rate_limit_load_test.py --scenario multi_worker --output load-mw.json
python scripts/rate_limit_load_test.py --scenario mixed_share_compute --output load-mixed.json

# Redis failure drills and recovery cycles
python scripts/rate_limit_failure_drills.py --scenario all --output drills-all.json
python scripts/rate_limit_failure_drills.py --scenario A --output drill-a.json
python scripts/rate_limit_failure_drills.py --scenario recovery --output drill-recovery.json

# Full backend suite used locally (PostgreSQL-only modules run in CI)
DATALENS_TEST_REDIS_URL=redis://127.0.0.1:6379/15 DATALENS_TEST_REDIS_REQUIRED=1 \
  python -m pytest tests/ -q --ignore=tests/test_migrations_postgres.py --ignore=tests/test_jobs_postgres.py
```

The load and drill scripts print a short table and exit non-zero when a hard
check fails. Their JSON reports contain the environment, configuration (without
URLs, tokens or credentials), measurements, metrics snapshots and check results.
Do not commit JSON reports that contain machine-specific paths or timings.
