# DataLens rate-limit operations runbook

Status date: 2026-12-26. Scope: the rate limiters in `app/rate_limit.py`, the
Redis backend from Phase 2, and the metrics and health endpoints from Phase 3.

## 1. Status and boundaries

| Area | Current status |
| --- | --- |
| Monitoring instrumentation | **Implemented** in the app: bounded in-process metrics, structured `app.rate_limit` logs, liveness, readiness, and a protected metrics snapshot endpoint. |
| Alert rules | **Documented** in this runbook. They are vendor-neutral and are not loaded into any monitoring system. |
| Alert delivery | **Not configured.** No alert provider, destination, pager, webhook, or notification channel exists in this repository. No alert is actively delivered. |
| Production Redis | **Not provisioned or approved** for the current Render deployment. The default backend stays `memory`. |
| Production metrics token | **Not set** unless the deployment operator configures it in the deployment secret store. |
| Operational owner | `RATE_LIMIT_OPERATIONS_OWNER_TBD` (explicit placeholder; no owner assigned yet). |

The rules below use the metric names and log events already implemented. They
do not add a Prometheus, OpenTelemetry, cloud monitoring, or paging dependency.
Use the query language and collector of the monitoring system chosen later.

## 2. Metrics endpoint access

`GET /api/health/metrics` is not public. It requires an operator bearer token:

```text
Authorization: Bearer <DATALENS_METRICS_TOKEN>
```

Setup:

1. Generate a random token with at least 32 characters. For example:
   `python -c "import secrets; print(secrets.token_urlsafe(32))"`.
2. Store it in the deployment secret store as `DATALENS_METRICS_TOKEN`. Never
   commit it or put it in `.env.example`, logs, tickets, or chat.
3. Let the monitoring collector read the secret and send the `Authorization`
   header from its own secret store.

Behavior:

- Correct token: `200`, JSON snapshot, `Cache-Control: no-store`.
- Missing or malformed `Authorization`, or a wrong token: `401`,
  `WWW-Authenticate: Bearer`, `Cache-Control: no-store`.
- Token unset or invalid: `503`, `Cache-Control: no-store`. The endpoint fails
  closed. The config loader rejects an invalid token at startup; a token that
  becomes invalid at runtime also disables the endpoint.
- `GET /api/health` and `GET /api/health/ready` stay public operational checks.
  They do not use the metrics token and do not spend rate-limit budgets.
- Supplied tokens and authorization headers are never logged or returned.

Rotate the token by updating the deployment secret and restarting the API
processes. During rotation, the old and new tokens are not accepted at the same
time; plan for a short gap or update all instances together.

## 3. Reading the signals

Metrics are in-process and cumulative for one API process. They reset on
restart and are not aggregated across workers. A collector must query every
worker and keep history. The metrics endpoint itself is read-only: it does not
create Redis keys, run limiter scripts, spend budgets, or change circuit state.

Signals used by these alerts:

- `rate_limit_requests_total{backend,limiter,outcome}` where `outcome` is
  `allowed`, `rejected_429`, or `rejected_503`.
- `rate_limit_redis_command_latency_seconds{backend,limiter}` as a cumulative
  histogram in seconds.
- `rate_limit_redis_failures_total{backend,limiter,category,operation}` where
  `category` is `connection`, `timeout`, `script`, `protocol`, or `redis_error`.
- `rate_limit_redis_initialization_failures_total{backend,limiter,category}`.
- `rate_limit_circuit_breaker_transitions_total{backend,limiter,transition}`
  where `transition` is `open`, `retry`, or `recovery`.
- `rate_limit_client_index_exhausted_total{backend,limiter}`.
- `GET /api/health/ready` with `limiter.operational`,
  `limiter.redis_reachable`, `limiter.circuit_breaker`, and
  `limiter.error_category`.
- Log events on logger `app.rate_limit`: `request_unavailable`,
  `redis_initialization_failed`, `redis_failure`, `circuit_breaker_transition`,
  `client_index_exhausted`, and `request_rejected`.

Do not add client addresses, client IDs, paths, headers, exception text, or
Redis URLs to labels. Do not log tokens or authorization headers.

## 4. General incident procedure

1. Confirm the symptom in the current metrics snapshot and logs. Remember that
   counters are per process.
2. Check `GET /api/health` first. A `200` means the API process is alive and
   does not prove Redis is healthy.
3. Check `GET /api/health/ready`. A `503` means the limiter is not ready to
   decide requests. Use only the safe fields in the response.
4. Check `app.rate_limit` logs for the fixed `event=...` fields. Do not ask for
   raw headers, cookies, bodies, or credentials.
5. Check Redis reachability, load, memory, and authentication through the
   deployment's approved operations path. Do not run `FLUSHALL`, `FLUSHDB`, or
   delete prefixes unless an approved incident procedure specifically requires
   it.
6. Keep the fail-closed policy. Protected endpoints return `503` with
   `Retry-After` when Redis cannot decide. Do not switch to an unlimited mode or
   change rate-limit thresholds without explicit approval.
7. Record the recovery check and the time it passed. Keep tokens and Redis
   credentials out of the incident record.

The alert owner for every rule below is
`RATE_LIMIT_OPERATIONS_OWNER_TBD` (placeholder; assign before production use).

## 5. Alert specification

### A1. Sustained HTTP 503 responses from the limiter

- **Monitor:** `rate_limit_requests_total{outcome="rejected_503"}` and log
  event `request_unavailable`. Also check `GET /api/health/ready`.
- **Warning threshold:** any increase of at least 1 in a 5-minute window.
- **Critical threshold:** 503 rate above 0.2 requests/second for 2 minutes, or
  above 5% of all limiter decisions over 5 minutes when there are at least 20
  decisions.
- **Evaluation window and recovery:** evaluate over 5 minutes for the warning
  and 2 minutes for the critical rate. Recover when there are no new 503s for
  10 minutes and readiness is `200` for 5 minutes.
- **Likely causes:** Redis down, unreachable, or slow; Redis authentication or
  ACL failure; network, DNS, TLS, or firewall fault; circuit breaker open;
  script or protocol error; bad Redis configuration.
- **Investigation:** check liveness and readiness, inspect `error_category` and
  `circuit_breaker` on readiness, inspect `rate_limit_redis_failures_total` by
  category, inspect `redis_failure` and `circuit_breaker_transition` logs, and
  verify Redis health from an approved operations path. Do not print the Redis
  URL or credentials while checking configuration.
- **Safe mitigation and recovery:** restore Redis or the network path, correct
  the approved configuration, and let the automatic retry and circuit cooldown
  recover. Do not disable fail-closed behavior. A temporary switch to the
  `memory` backend is a production decision with a behavior change: each process
  would enforce a separate budget. Use it only with explicit approval, then
  verify readiness and that 503s stop.
- **Owner:** `RATE_LIMIT_OPERATIONS_OWNER_TBD` (placeholder).

### A2. Circuit-breaker opening and failure to recover

- **Monitor:**
  `rate_limit_circuit_breaker_transitions_total{transition="open"}` and
  `{transition="recovery"}`, plus `circuit_breaker` and `operational` on
  readiness. Log event: `circuit_breaker_transition`.
- **Warning threshold:** any `open` transition in a 5-minute window.
- **Critical threshold:** an `open` transition with no `recovery` within 5
  minutes while readiness stays not ready, or 3 or more `open` transitions in a
  15-minute window (flapping).
- **Evaluation window and recovery:** evaluate over 5 minutes for the warning
  and 15 minutes for flapping. Recover when a `recovery` transition is seen and
  readiness stays `200` with circuit state `closed` for 10 minutes.
- **Likely causes:** Redis outage or timeout; script or protocol error; network
  instability; retry delay or timeout misconfiguration; Redis pause or
  overload; repeated recovery attempts hitting the same fault.
- **Investigation:** inspect the transition sequence (`open`, `retry`,
  `recovery`), the Redis failure category, readiness, and recent Redis or
  network events. Check whether one limiter role fails while others work.
  Confirm the retry delay is the intended value; do not change thresholds as a
  quick fix.
- **Safe mitigation and recovery:** fix the underlying Redis or network fault.
  The process retries after the configured retry delay and normally closes the
  circuit on success without a restart. Do not force the circuit closed or
  bypass the limiter. If the circuit keeps flapping, treat it as a continuing
  Redis fault and keep protected endpoints fail closed.
- **Owner:** `RATE_LIMIT_OPERATIONS_OWNER_TBD` (placeholder).

### A3. Redis initialization failures

- **Monitor:**
  `rate_limit_redis_initialization_failures_total{category}` and log event
  `redis_initialization_failed`. Also watch startup failure from config
  validation and a readiness `503` after a recent deploy or config change.
- **Warning threshold:** any runtime initialization failure in a 10-minute
  window.
- **Critical threshold:** 2 or more initialization failures in a 5-minute
  window, or any initialization failure together with 503 responses or
  readiness not ready for 2 minutes.
- **Evaluation window and recovery:** evaluate over 10 minutes for the warning
  and 5 minutes for the critical count. Recover when there are no new
  initialization failures for 15 minutes and a Redis-backed limiter check or
  readiness probe succeeds.
- **Likely causes:** missing `redis` package; invalid or missing Redis URL;
  wrong credentials or ACL; DNS or network failure during client creation;
  Lua script registration failure; invalid startup setting.
- **Investigation:** inspect the safe `category` field, the API startup log,
  and the deployment configuration diff. Verify the package is installed and
  the Redis endpoint is reachable through the approved path. Check errors from
  startup validation; they name the setting and never print its value. Never
  paste Redis URLs, passwords, or tokens into the incident record.
- **Safe mitigation and recovery:** correct the configuration or dependency and
  deploy normally. Failed initialization leaves no partial client state, so
  the next request can retry safely. Restart only after correcting the cause;
  do not mask the failure with an unlimited limiter.
- **Owner:** `RATE_LIMIT_OPERATIONS_OWNER_TBD` (placeholder).

### A4. Redis command latency degradation

- **Monitor:** histogram
  `rate_limit_redis_command_latency_seconds` and
  `rate_limit_redis_failures_total{category="timeout"}`.
- **Warning threshold:** p95 latency above 0.10 seconds (100 ms) over 5 minutes
  when there are at least 20 samples. At low traffic, use the cumulative count
  above the 0.10-second bucket instead, with the same minimum sample count.
- **Critical threshold:** p95 latency above 0.25 seconds (250 ms) over 2 minutes
  when there are at least 10 samples, or any timeout failure in a 5-minute
  window. The default Redis timeout is 0.5 seconds, so these thresholds warn
  before commands start timing out.
- **Evaluation window and recovery:** evaluate over 5 minutes for the warning
  and 2 minutes for the critical latency. Recover when p95 is at or below
  0.10 seconds and there are no timeout failures for 10 minutes.
- **Likely causes:** Redis CPU or memory pressure; eviction or persistence
  stalls; slow or blocking commands from another workload; network latency or
  packet loss; too many API clients; a Redis `CLIENT PAUSE` or maintenance
  pause.
- **Investigation:** compare the histogram with the normal baseline, inspect
  Redis slowlog, CPU, memory, evictions, persistence, and client counts from the
  approved operations path, and check for network or host contention. Confirm
  whether only the rate-limit Redis database or the shared Redis service is
  affected.
- **Safe mitigation and recovery:** reduce Redis load, fix the network path, or
  scale Redis through an approved change. Do not raise the command timeout
  blindly: a larger timeout holds API workers longer and can still fail closed.
  Keep fail-closed behavior intact and recheck timeout failures and readiness.
- **Owner:** `RATE_LIMIT_OPERATIONS_OWNER_TBD` (placeholder).

### A5. Client-index capacity exhaustion

- **Monitor:** `rate_limit_client_index_exhausted_total` and log event
  `client_index_exhausted`. The matching rejection log has
  `reason=client_index_exhausted`.
- **Warning threshold:** any increase of at least 1 in a 15-minute window.
- **Critical threshold:** 5 or more increases in a 5-minute window, or
  client-index exhaustion above 10% of all 429 responses over 10 minutes when
  there are at least 20 rejections.
- **Evaluation window and recovery:** evaluate over 15 minutes for the warning
  and 5 minutes for the critical count. Recover when there is no new exhaustion
  for the longer of 10 minutes or one configured limiter window plus 1 minute,
  and new clients can be admitted. With the default 60-second window, 10 minutes
  is enough for expired index entries to clear.
- **Likely causes:** an address-rotation or abuse attempt creating many new
  client keys; `DATALENS_RATE_LIMIT_MAX_CLIENTS` set too low for legitimate
  traffic; a long configured window; new traffic from many sources; index
  entries waiting for their TTL to expire.
- **Investigation:** inspect counts by limiter role and backend, check 429
  outcomes and whether global or per-client budgets are also full, review
  recent traffic or deploy changes, and check the configured maximum and window
  without logging client identifiers. Look for high request volume or rotating
  source patterns at the approved edge or proxy layer.
- **Safe mitigation and recovery:** apply approved abuse controls at the edge or
  proxy, wait for old windows to expire, or raise the client cap only after a
  capacity review. A larger cap increases Redis key storage, and a shorter
  window changes rate-limit behavior: both need explicit approval. Do not log
  client addresses or IDs to investigate.
- **Owner:** `RATE_LIMIT_OPERATIONS_OWNER_TBD` (placeholder).

### A6. Redis connection failures

- **Monitor:** `rate_limit_redis_failures_total{category="connection"}` and log
  event `redis_failure`. Also check `rate_limit_redis_failures_total` for
  `redis_error` and `protocol`, because authentication or reply errors can be
  classified there depending on the client error.
- **Warning threshold:** any connection failure in a 5-minute window.
- **Critical threshold:** connection failure rate above 0.1 per second for 2
  minutes, or connection failures continuing beyond the retry delay for 5
  minutes, or connection failures together with readiness `503` or sustained
  503 responses.
- **Evaluation window and recovery:** evaluate over 5 minutes for the warning
  and 2 minutes for the critical rate. Recover when there are no connection
  failures for 10 minutes, readiness is `200`, and the circuit reports `closed`
  or has logged `recovery`.
- **Likely causes:** Redis stopped or restarted; wrong host or port; DNS
  failure; TLS or firewall change; network outage; authentication or ACL
  failure; Redis connection limit; invalid Redis URL.
- **Investigation:** check readiness and liveness, inspect the failure
  categories and `operation` field (`script` or `reset`), verify Redis health
  and reachability through the approved operations path, and check the API
  network path. Review configuration changes without printing the URL or
  credentials.
- **Safe mitigation and recovery:** restore Redis reachability, fix DNS,
  network, TLS, or approved credentials, and let the automatic retry path
  recover. Do not fall back to memory counters or allow unlimited traffic
  without an explicit production decision. Verify with readiness and a
  successful protected request.
- **Owner:** `RATE_LIMIT_OPERATIONS_OWNER_TBD` (placeholder).

## 6. Alert delivery and production requirements

The alert rules above are **documentation only** until all of these exist:

1. An approved monitoring provider and collector that can read
   `GET /api/health/metrics` from every API process with the operator token.
2. A place to store metric history and evaluate the warning and critical
   conditions over the windows above.
3. A real alert destination (for example, the chosen incident tool or pager)
   configured and tested with a non-production test alert.
4. A named operational owner to replace
   `RATE_LIMIT_OPERATIONS_OWNER_TBD`, with escalation and response hours.
5. Production Redis approval and provisioning, if the Redis backend is to be
   enabled. The current Render deployment keeps the `memory` backend.
6. A deployment secret named `DATALENS_METRICS_TOKEN`, set through the
   deployment secret store. Do not add it to `render.yaml` or commit it.
7. A test that confirms a missing token returns `503`, a wrong token returns
   `401`, and the correct token returns `200` in the target environment.
8. Review of the thresholds against real traffic. Changing rate-limit budgets
   or windows still needs separate approval.

Until these steps are complete, there is no active alert delivery. Do not claim
otherwise in an incident review or status report.

## 7. Safe operational rules

- Never log or share `DATALENS_METRICS_TOKEN`, authorization headers, Redis
  URLs, Redis passwords, cookies, client identifiers, or request bodies.
- Do not disable the metrics token to make collection easier. Use an approved
  collector secret.
- Do not change rate-limit thresholds, windows, client caps, or the fail-closed
  policy without explicit approval.
- Do not run destructive Redis commands such as `FLUSHALL` or `FLUSHDB`.
- Do not treat a `429` alone as an incident. A `429` is normal budget
  enforcement; investigate only with the relevant capacity or client-index
  signals above.
- After recovery, confirm readiness, the absence of new failure metrics, and
  that normal protected requests succeed. Record the check time and result.
