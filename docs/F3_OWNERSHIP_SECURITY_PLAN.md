# F-3 — Dataset and job ownership security

Status: **implemented and committed on the PR #7 branch, pushed for review, pending approval. Not merged, not deployed and not production-ready.**
Date: 2026-12-14
Last updated: 2026-12-15
Scope: `GET /api/datasets`, the job endpoints, the anonymous owner, and a
per-client identity that keeps the no-account experience.

---

## 0. Implementation status (2026-12-15)

The design in this document is implemented and committed on the PR #7 branch.
This section is the current status; sections 1-8 below keep the original
proposal as history.

- **Code:** `app/client_session.py` (session token, derived owner id, server
  expiry, cookie attributes and trusted-proxy HTTPS detection),
  owner-filtered `app/datasets.py`, owner-aware `app/jobs.py` writes and
  reads, and session handling in `app/main.py` for all protected endpoints.
- **Owner identity:** the owner id is `UUID(sha256("datalens-anon:" +
  token)[:32])`. The owner row must have the exact
  `anon-<owner_id>@anonymous.invalid` address and the
  `!anonymous-session-no-login` password hash. `ensure_owner()` fails closed
  for any existing row that does not meet both requirements.
- **Cookie:** `datalens_client`, `HttpOnly`, `SameSite=Lax`, host-only,
  `Path=/`, `Max-Age` equal to the remaining server-side lifetime, and `Secure`
  according to `DATALENS_COOKIE_SECURE` (`auto` default, `always`, `never`).
  In `auto` mode, `X-Forwarded-Proto` is trusted only when
  `DATALENS_TRUSTED_PROXIES` is met.
- **Expiration:** server-side from `User.created_at`, default 24 hours
  (`DATALENS_CLIENT_SESSION_HOURS`). Invalid values fall back to 24 hours.
- **Legacy policy:** fail closed. The optional `read` grace window was not
  implemented. Legacy `anonymous@datalens.local` rows stay inaccessible and
  are not deleted.
- **Inline mode:** still stateless. No cookie, no owner row, no dataset or job
  row.
- **Dead code removed:** `session_max_age()` had no production caller; the
  cookie lifetime comes from the remaining server-side expiry. Tests now check
  `session_expires_at()` instead.
- **Retention mismatch (defaults unchanged):** session lifetime 24 hours;
  published queued-job window 72 hours; finished-job object retention 24 hours
  after completion.
- **Tests (2026-12-15):** focused `tests/test_ownership.py`: **82 passed**.
  Full backend suite: **723 passed**, 29 existing pandas/`dateutil` warnings.
  The earlier baseline before five added ownership tests was 718 passed.
- **Not started:** Stage 4 anonymous-owner cleanup. F-2, F-4 and F-7 stay
  open; production Celery stays disabled.

---

## 1. Baseline vulnerability analysis (before F-3; fixed in this branch)

### 1.1 The current access boundary is one shared account

Every queued upload is owned by one database row:

- `app/jobs.py:204` `_anonymous_owner_id()` finds or creates a `User` with
  `email = "anonymous@datalens.local"` and `password_hash =
  "!anonymous-no-login"`.
- Every creation path calls it: `enqueue_analysis` (`app/jobs.py:340`, call at
  `:347`), `enqueue_multi` (`:390`), `enqueue_cleaned_csv` (`:433`) and
  `enqueue_report` (`:447`).
- The owner id goes into `Dataset.owner_id` and `AnalysisJob.owner_id`
  (`app/models.py:113`, `app/models.py:215`), and into the storage path
  (`app/storage.py:182`).

So one well-known row is the owner of **all** queued data from **all** users.
The rows and the storage paths are separated by job/dataset id, not by person.
`tests/test_jobs.py:142` (`test_every_queued_job_shares_the_one_anonymous_owner`)
asserts this shared boundary today. It must be inverted when this is fixed.

### 1.2 Exact affected endpoints

All of these are unauthenticated. None of them takes an owner from the request.

| # | Endpoint | Code | What it exposes or changes | Severity |
|---|---|---|---|---|
| 1 | `GET /api/datasets` | `app/main.py:1371` → `app/datasets.py:54` | Every live dataset row in the database: name, original filename, format, size, row/column counts, timestamps. This also hands out every `dataset_id`. | **High** |
| 2 | `GET /api/datasets/{dataset_id}` | `app/main.py:1381` → `app/datasets.py:74` | Any row by id, including a row whose file was already deleted. | High |
| 3 | `GET /api/jobs/{job_id}` | `app/main.py:1287` → `app/jobs.py:1048` | Full job row: status, stage, error, and on completion the **whole analysis result** (`jobs.job_state`, including KPIs, breakdowns, insights, `v2`). | **Critical** |
| 4 | `GET /api/jobs/{job_id}/download` | `app/main.py:1302` → `app/jobs.py:read_artifact` | The export artifact. For `export_cleaned_csv` this is the **cleaned copy of the user's uploaded data**. | **Critical** |
| 5 | `POST /api/jobs/{job_id}/cancel` | `app/main.py:1329` → `app/jobs.py:669` | Stops another user's running job and deletes its stored inputs. | Critical |
| 6 | `POST /api/jobs/{job_id}/retry` | `app/main.py:1347` → `app/jobs.py:715` | Re-queues another user's failed job and spends worker capacity on it. | High |

The docstring at `app/main.py:1289-1293` states the current model plainly:
job ids are uuid4 and unguessable, and that is the access model. That is a
bearer secret, not authorization. Section 1.4 explains why it is not enough.

### 1.3 Creation endpoints that write into the shared bucket

These are affected only on their queued (`DATALENS_ANALYZE_MODE=celery`)
branch. On the inline branch the result goes back to the caller and nothing is
stored.

| Endpoint | Line | Job helper |
|---|---|---|
| `POST /api/analyze` | `app/main.py:1113` | `jobs.enqueue_analysis` |
| `POST /api/compare` | `app/main.py:1166` | `jobs.enqueue_compare` |
| `POST /api/analyze-combined` | `app/main.py:1227` | `jobs.enqueue_combined` |
| `POST /api/analyze-joined` | `app/main.py:1281` | `jobs.enqueue_joined` |
| `POST /api/export/cleaned-csv` | `app/main.py:1615` | `jobs.enqueue_cleaned_csv` |
| `POST /api/export/pdf` | `app/main.py:1648` | `jobs.enqueue_report` |
| `POST /api/export/html` | `app/main.py:1680` | `jobs.enqueue_report` |
| `POST /api/export/code` | `app/main.py:1746` | `jobs.enqueue_report` |

Local `docker compose` defaults `DATALENS_ANALYZE_MODE` to `celery`
(`docker-compose.yml`), so this is the default for the compose stack. The
Render deployment does not set the variable, so it stays `inline` today.
**The bug is latent in production, but live in the compose stack.**

### 1.4 Why a UUID is not authorization

- `GET /api/datasets` gives out every dataset id to anyone. The unguessable-id
  argument is gone for datasets.
- A job id travels in the `202` body and the `Location` header
  (`app/main.py:_queued_response`). It also reaches browser history, logs and
  anything the client stores. Once it leaks, access is total.
- Cancel and retry need only the id. They do not need any prior poll.
- There is no job-list endpoint today, so job ids are not bulk-enumerable from
  datasets. That limits mass access, but it does not create an ownership
  check. Any single leaked id is enough.

### 1.5 What is not affected

- **Inline mode** (`inline`, the production default): no job or dataset row is
  written. `/api/analyze` and the exports return the result directly. No
  identity is needed and none should be created.
- **Share links** (`POST/GET/DELETE /api/share`): public by design, token in
  the URL, `share_guard.py` scans payloads, revoke needs a separate secret
  (`app/share_cache.py`, `app/share_store.py`). This change must not touch
  them. `ShareLink.owner_id` is nullable and is not used for access.
- **Stateless exports** on inline mode, filtered reports, hypothesis tests:
  the result goes back to the caller; nothing is stored.
- **Worker tasks**: they claim by job id only and run trusted code. They do not
  need the client identity.
- **Rate limiting**: `/api/jobs/*` and `/api/datasets` have no limiter today
  (only `/api/share` does). Owner checks reduce probing value, but they are not
  a rate limit. F-2 remains a separate issue for job creation.

### 1.6 Secondary findings from the audit

1. `POST /api/jobs/{id}/cancel` and `/retry` are state changes with no CSRF
   consideration today. Once a cookie carries identity, these become
   cookie-authenticated POSTs and need `SameSite` and (ideally) an `Origin`
   check. See section 2.5.
2. `GET /api/datasets/{id}` still answers for a dataset whose file retention
   has removed (`deleted_at` set). That is an intentional contract
   (`test_a_pruned_upload_is_hidden_from_the_list_but_still_fetchable`), but it
   widens metadata exposure; an owner check must cover it too.
3. `_anonymous_owner_id()` creates a `User` row on first write. The shape
   already supports per-session owners without a schema change, but the column
   is a foreign key to `users`, so each session needs a `User` row. That is the
   main design constraint (section 2.2).
4. `Dataset` and `AnalysisJob` rows are never deleted, only their objects
   (`prune_finished_jobs`). New per-session `User` rows therefore would grow
   without bound unless a cleanup job is added (section 5, stage 4).

---

## 2. Recommended design

### 2.1 Summary

Give each browser an **anonymous session cookie** that is unguessable,
`HttpOnly`, short-lived, and tied to no personal data. Derive a per-session
owner id from a hash of that token and use the existing
`Dataset.owner_id` / `AnalysisJob.owner_id` columns for isolation. No account,
no registration, no new table, no schema change.

This keeps the no-account experience: a user uploads, gets a job, and polls it
in the same browser without signing in. A different browser, curl without the
cookie, or any other person gets `404` for that job and sees only its own
datasets.

### 2.2 Why a cookie and not an IP, a header, or a new table

| Option | Verdict | Reason |
|---|---|---|
| Socket IP / `X-Forwarded-For` | **Rejected** | NAT puts many people on one owner; mobile IPs change mid-job; the address is personal data; `X-Forwarded-For` is caller-controlled unless a trusted proxy count is set (see `app/rate_limit.py`). |
| Client-generated id in `localStorage` | **Rejected** | It is a persistent identifier the user cannot see or clear with normal cookie controls. The requirement forbids silent persistent tracking. |
| New `client_sessions` table + nullable `session_id` columns | Deferred | Cleanest long-term model, but it is a schema change, and `create_all` cannot add a column (F-7). It also needs Alembic first. Revisit with real accounts in Phase 7. |
| Per-session `User` row + derived id | **Recommended now** | Uses the existing NOT NULL foreign keys and the existing `owner_id` indexes. No migration. The row is an internal owner key, not a person. |
| Full accounts / Phase 7 | Out of scope | Mandatory registration would break the product rule in `DECISIONS.md`. The design leaves room to attach a real `User` later. |

### 2.3 Token and owner derivation

New module `app/client_session.py`:

```
COOKIE_NAME = "datalens_client"
token       = secrets.token_urlsafe(32)          # 256 bits, 43 URL-safe chars
token_hash  = sha256(("datalens-anon:" + token).encode()).hexdigest()
owner_id    = str(uuid.UUID(hex=token_hash[:32]))
```

- The token is never written to the database, logs or responses.
- The owner id is one-way derived from the token. A database dump does not
  let anyone reconstruct a token.
- The `User` row:
  - `id = owner_id`
  - `email = f"anon-{owner_id}@anonymous.invalid"` (`.invalid` is reserved by
    RFC 2606 and cannot receive mail)
  - `password_hash = "!anonymous-session-no-login"` (a never-valid marker),
    so no login can ever succeed
- Create the row lazily on the **first write** of a session, not on a read and
  not for inline analyses.
- Handle the first-use race: two parallel exports can both try to insert.
  Catch the unique-email `IntegrityError`, roll back, and re-select.

Validation: accept only a 43-character URL-safe value. Anything else is "no
session", not a 500 and not a new identity.

### 2.4 Cookie attributes

```
Set-Cookie: datalens_client=<token>; Path=/; Max-Age=86400;
            HttpOnly; SameSite=Lax[; Secure]
```

- `HttpOnly`: page JavaScript cannot read it, so an XSS bug cannot exfiltrate
  the identity by reading the cookie.
- `SameSite=Lax`: a cross-site POST (a form on another site) does not send it.
  That protects cancel/retry without a CSRF token.
- `Max-Age`: defaults to the retention window (`DATALENS_RETENTION_HOURS`,
  24 h). After the data is pruned there is nothing left to own, so the
  identifier dies with the data. Make it configurable with
  `DATALENS_CLIENT_SESSION_HOURS` and document that it must not exceed the
  retention window.
- `Secure`: set when the request is HTTPS. Use `DATALENS_COOKIE_SECURE=auto`
  (default), `always`, or `never` so local HTTP compose still works.
- No `Domain`: the cookie is host-only.
- No cookie is set on `/`, on static files, on `/api/health`, on share
  endpoints, or on any inline-mode request. A visitor who only runs inline
  analyses gets no cookie at all.

### 2.5 CSRF and cross-origin behavior

- State-changing endpoints are `POST /api/analyze*`, `POST /api/export/*`,
  `POST /api/jobs/{id}/cancel` and `/retry`. `SameSite=Lax` already blocks
  cross-site POSTs.
- Defense in depth (stage 3): reject a state-changing request whose
  `Origin`/`Referer` is present and not same-origin, and whose
  `Sec-Fetch-Site` is `cross-site`. Do not reject a missing `Origin`
  (non-browser API clients do not send it).
- `GET /api/jobs/{id}` and `/download` are read-only. A cross-site top-level
  navigation could send the cookie, but the attacker page cannot read the
  response (same-origin policy) and the app has no CORS middleware. Do not add
  permissive CORS.
- The frontend already fetches same-origin (`API_BASE = ''`) and uses the
  browser default `credentials: 'same-origin'`, so no `api.js` change is
  needed. `VITE_API_BASE` cross-origin dev is already not functional (no CORS
  in `app/main.py`); document that cookies require same-origin, and if CORS is
  ever added it must use an explicit origin and `credentials: 'include'`, never
  `*`.

### 2.6 Endpoint behavior after the change

| Case | New answer |
|---|---|
| No cookie on `GET /api/datasets` | `200 {"datasets": []}` (same shape; no cookie is minted) |
| No, foreign or malformed cookie on `GET /api/datasets/{id}` | `404 "No such dataset."` (same text as a real miss) |
| Foreign or missing session on `GET /api/jobs/{id}` | `404 "No such analysis job."` |
| Foreign session on cancel/retry | `404 "No such analysis job."`; **the row must not change** |
| Owner session | Existing behavior and payloads, byte-for-byte |
| Foreign session on `/download` | `404`, before storage is read |
| `202` from a queued upload | Same body and `Location`; adds `Set-Cookie` when the session is new |

Use `404` rather than `403` for a foreign id, so the API does not confirm that
the id exists.

### 2.7 Storage and worker

- `storage_uri_for_upload` already namespaces by `owner_id`
  (`app/storage.py:182`). A per-session owner therefore gives each session its
  own storage subtree. No storage change.
- The worker keeps claiming by job id. It is trusted and does not need the
  cookie.
- `_discard_unpublished`, `_mark_published`, sweep, retention and
  `prune_finished_jobs` are internal and stay keyed by job id.

### 2.8 Limit enforcement lives in SQL, not only in Python

Pre-check-then-write is a race. Every owner-sensitive write must include the
owner in its `WHERE` clause:

```
UPDATE analysis_jobs
   SET status = 'cancelled', ...
 WHERE id = :job_id
   AND owner_id = :owner_id
   AND status IN ('queued', 'processing')
```

`get_job(job_id, owner_id)` should compare after the read for GETs. For cancel
and retry, a zero-row update must become the same `404` as a missing row.
`datasets.list_datasets(owner_id, limit)` and
`datasets.get_dataset(dataset_id, owner_id)` add `Dataset.owner_id` to the
query.

### 2.9 Privacy implications

- The cookie is a **pseudonymous session key**, not a user account. It carries
  no name, email, address, device fingerprint or analytics id.
- Nothing links it to a person. The database stores only a hash-derived owner
  id and an unreachable `.invalid` address.
- It is required only when the server stores owner data (queued mode). The
  default inline mode still stores nothing and sets no cookie.
- It is not readable by JavaScript, not shared across sites, and expires with
  the data retention window.
- It is not used for advertising, analytics or profiling. Do not add such a
  use without a new decision record.
- This must be documented in `DECISIONS.md` and the privacy notes, not
  introduced silently.

---

## 3. Migration and backward compatibility

### 3.1 Schema

**No schema change.** Reuse `users`, `datasets.owner_id`, `analysis_jobs.owner_id`.
That avoids the F-7 blocker (`create_all` cannot add columns).

### 3.2 Existing rows under the shared anonymous owner

All rows created before this change belong to `anonymous@datalens.local`. They
cannot be attributed to a browser. Recommended policy:

**Default: fail closed.** The shared owner is not derivable from any session,
so old job and dataset ids return `404` after the deploy. Their objects are
still removed by the existing sweep and retention, and the existing dataset
rows stay as inert records. Nothing is exposed.

**Optional grace window, only if queued mode is live during the migration:**
- Environment `DATALENS_LEGACY_ANON_ACCESS=off` (default) or `read`.
- `read` allows `GET /api/jobs/{id}` and `/api/datasets` to include the shared
  owner's rows for at most one retention window. Cancel and retry stay denied.
- This deliberately re-exposes the current boundary for that window. It must be
  time-boxed and removed. It is off by default.

Do not implement "first caller adopts the row": that turns a GET into a write
and lets a prefetcher or crawler claim a job.

### 3.3 API contract

- Response bodies and field names do not change.
- New responses: `Set-Cookie` on a queued `202`. Cookies are transparent to the
  existing frontend.
- Changed status codes: a foreign or cookie-less id now returns `404` where it
  used to return `200`. That is the intended security fix. Document it in
  `CHANGELOG.md` and the API notes.
- **API clients that used queued mode without a cookie must now keep one**
  (`curl -c jar -b jar`, or a cookie-aware client). If the client drops the
  cookie, the upload is accepted but the client cannot poll it; the job is
  cleaned up by retention. State this in the docs.
- Inline mode is unchanged: no cookie, no owner row, same bodies, same status.
- The static frontend build does not change.

### 3.4 Share links

Unchanged. They stay public by token, keep the `share_guard` scan and the
separate revoke secret, and do not require a cookie. Do not attach
`ShareLink.owner_id` to the new session in this milestone. That is a later,
separate decision (private links would need their own access check and tests).

### 3.5 Rollback

- Keep the cookie code in one module.
- If the write path is rolled back before any per-session rows exist, old
  behavior returns. After per-session rows exist, a rollback would strand them
  under owners a shared session cannot reach. Plan rollback as
  "forward-fix or keep the read path owner-aware", not as a code revert alone.

---

## 4. Tests needed

### 4.1 Cross-user access denial (the core)

Use two `TestClient(app)` instances. Each has its own cookie jar, which is
exactly the boundary under test. Add `tests/test_ownership.py` (or extend
`tests/test_jobs.py`).

1. **Job read:** A uploads. B calls `GET /api/jobs/{A_job}` → `404`; A gets
   `200` and its result.
2. **Artifact:** A runs a cleaned-CSV export. B calls
   `GET /api/jobs/{A_job}/download` → `404`; A gets the CSV bytes.
3. **Cancel:** A has a queued row. B calls `POST .../cancel` → `404`, and the
   row is still `queued` with its upload present. A can still cancel it.
4. **Retry:** A has a failed row. B calls `POST .../retry` → `404`,
   `retry_count` and status unchanged. A can retry.
5. **Dataset list:** A uploads twice, B uploads once. A's list has only A's
   two rows, newest first; B's list has only B's row.
6. **Dataset detail:** B calls `GET /api/datasets/{A_dataset}` → `404`. A gets
   its metadata. Repeat for a dataset whose `deleted_at` is set.
7. **No cookie:** a fresh client gets `200 {"datasets": []}` from the list and
   `404` from every id endpoint. No `Set-Cookie` is added by any read.
8. **Missing/blank/malformed cookie value:** treated as no session, never a
   `500`, and never a new identity.

### 4.2 Identity lifecycle

9. A queued `202` sets `datalens_client`, with `HttpOnly`, `SameSite=Lax`,
   `Path=/`, and `Max-Age` equal to the configured session window. `Secure` is
   absent over the test HTTP scheme and present when configured `always`.
10. The same cookie in a second request resolves to the same owner: A polls a
    job created by an earlier A request.
11. Two different sessions get two different `User` rows and two different
    owner ids.
12. One session that creates five uploads still has one `User` row.
13. The token is not written to the database: read every text column of
    `users`, `datasets`, `analysis_jobs` and `share_links` and assert it does
    not appear. The plaintext token must also not appear in logs or responses.
14. Concurrent first use of one token creates exactly one `User` row (call the
    ensure-owner helper from two threads, or simulate the unique-constraint
    race).
15. Inline mode creates no cookie, no `User` row, no dataset and no job.
16. A `202` without a cookie (simulated by dropping it) leaves a job whose
    poll returns `404`; the stale sweep and retention still remove it. This
    documents the fail-closed behavior.

### 4.3 Legacy and compatibility

17. With `DATALENS_LEGACY_ANON_ACCESS=off`, a row under
    `anonymous@datalens.local` returns `404` to every session.
18. With `=read`, that row is readable but cannot be cancelled or retried.
19. The existing payload tests (`JobStateResponse`, `DatasetListResponse`,
    `DatasetStateResponse`, `202` body and `Location`) pass unchanged.
20. `share_guard`, share create/read/revoke and share rate-limit tests pass
    unchanged. Add one test that a share link still opens **without** a
    `datalens_client` cookie.

### 4.4 Frontend

No `api.js` change is expected, because cookies are browser-managed and the
fetch is same-origin. Run the existing frontend suite unchanged
(`npm test`). jsdom fetch mocks do not model cookies, so this proves the
polling contract did not move. Do not add a frontend test unless `api.js`
changes.

### 4.5 Manual check (after approval, not now)

Run the compose stack with celery on. Upload in two separate browser profiles.
Confirm each profile lists only its own datasets; confirm profile B gets `404`
on profile A's job URL; confirm a share link opens in a third profile with no
cookie; restart the API and confirm the cookie still works (stateless
derivation, shared database).

---

## 5. Staged implementation plan

### Stage 0 — Approval (historical)

- Original proposal stage: no code, no commit, no deploy.
- Decisions taken for implementation: legacy policy `off` (fail closed), cookie
  name `datalens_client`, and `SameSite=Lax`. Superseded by the implementation
  status in section 0.

### Stage 1 — Session module (no endpoint change)

- Add `app/client_session.py`: token mint, validation, hash-derived owner id,
  `resolve(request)`, `ensure_owner(owner_id)`, and `set_cookie(response)`.
- Add unit tests for derivation, validation, one-row guarantee and the token
  never being persisted.
- Risk: low. Nothing calls it yet.

### Stage 2 — Writes and the cookie

- Change `jobs.enqueue_analysis`, `enqueue_multi`, `enqueue_cleaned_csv` and
  `enqueue_report` to take an explicit `owner_id` argument.
- In the celery branch of the eight creation endpoints: resolve the cookie or
  mint a new one, pass the owner id, and set the cookie on the `202` response.
- Keep `_anonymous_owner_id()` for tests/legacy tooling, but remove it from
  the request path.
- Test: `202` sets one cookie; two clients get two owners and two `User` rows.
- Risk: a cookie-blocked client gets a job it cannot poll. Accepted and
  documented; retention cleans it up.
- Acceptance: every new queued row has a per-session owner; inline mode is
  untouched.

### Stage 3 — Reads and destructive actions

- `jobs.get_job(job_id, owner_id)`, `cancel_job(job_id, owner_id)`,
  `retry_job(job_id, owner_id)`; owner in the `WHERE` for the two writes.
- `datasets.list_datasets(owner_id, limit)` and
  `get_dataset(dataset_id, owner_id)`.
- Pass the resolved owner from all six endpoint handlers.
- Add the cross-user denial tests, the no-cookie tests, and the
  legacy-policy tests.
- Optional CSRF defense in depth: `Origin`/`Sec-Fetch-Site` check on
  state-changing POSTs.
- Risk: existing API clients without cookies break (intended); in-flight jobs
  at deploy time become unreachable unless the legacy `read` window is on.
- Acceptance: all cross-user tests return `404` and no row changes; owner
  requests return the unchanged payloads.

### Stage 4 — Cleanup of anonymous owners (not started)

- Add `prune_anonymous_owners(now)` to the housekeeping schedule or
  `prune_finished_jobs`: delete `anon-*@anonymous.invalid` users only when all
  their jobs are terminal and past retention and all their datasets are
  `deleted_at` set (or have no rows), then remove their rows.
- Caveat: a session user usually still has dataset rows after retention
  (rows are never deleted today). Decide explicitly whether the cleanup also
  deletes those expired dataset/job rows for anonymous owners. Deleting them is
  consistent with "temporary data must expire" in `DECISIONS.md`, but it is a
  separate retention change and needs its own tests.
- Risk: deleting a user cascades to rows if the database enforces foreign
  keys. Require the "nothing live" condition and test it. Do not delete a user
  with an in-flight job.

### Stage 5 — Documentation and gate review (docs updated 2026-12-15; approval pending)

- `CHANGELOG.md`: the new cookie, the foreign-id `404` change, the API-client
  note, and the legacy policy.
- `HANDOFF.md`: F-3 status, the design, and the remaining F-2/F-4/F-7 gates.
- `DECISIONS.md`: the anonymous session decision and its privacy rules.
- `PROJECT_STATUS.md`: mark ownership isolation with the verified tests.
- `KNOWN_ISSUES.md`: close F-3 only after the deployed behavior is verified;
  record the residual orphan-on-cookie-blocked-client case.
- Do **not** enable Celery in production as part of this work. F-2 (no cap on
  outstanding jobs), F-4 (object written before row commit) and F-7 (no
  Alembic) stay open.

---

## 6. Risks and mitigations

| Risk | Impact | Mitigation |
|---|---|---|
| Client blocks the cookie | Upload succeeds, poll returns `404`; an orphan is cleaned by retention | Document; the frontend is same-origin, so this is rare. Do not silently issue a second identity on reads. |
| Cookie theft | Full access to that session's temporary data | `HttpOnly`, `SameSite`, `Secure` on HTTPS, 24 h lifetime, no CORS, no long-term identifier. |
| In-flight jobs at deploy | Old job ids stop working | Default is fail-closed because production celery is off. Use the time-boxed `read` legacy window only if queued mode is live. |
| First-use race | Duplicate owner rows / `IntegrityError` | Unique email + rollback/re-select; test it. |
| Cookie set on every visit | Accidental tracking | Mint only on a write that stores data; never on reads, static files or inline mode. |
| Cross-origin frontend | Cookie not sent, polls fail | Same-origin is the supported deployment. Document that `VITE_API_BASE` cross-origin needs explicit CORS and `credentials`. |
| User-table growth | Unbounded `users` rows | Stage 4 cleanup, plus the retention decision above. |
| Mistakes in the SQL predicate | Cross-user cancel/retry | Owner in the `WHERE`; zero rows → `404`; denial tests assert the row is unchanged. |
| Rollback after rows exist | Stranded per-session rows | Treat as forward-fix; the read path must stay owner-aware. |

---

## 7. Acceptance criteria

1. Two browser sessions cannot read, cancel, retry or download each other's
   jobs, and cannot list or fetch each other's datasets. Every denial is a
   `404` with the same message as a real miss.
2. No new job or dataset row uses the shared `anonymous@datalens.local`
   owner. Every queued write has a per-session owner.
3. The owner is enforced in the database query for cancel and retry, not only
   in a Python pre-check.
4. Inline mode sets no cookie and creates no `User`, `Dataset` or
   `AnalysisJob` row.
5. No plaintext session token is stored in the database, logs or responses;
   no IP, user agent or fingerprint is stored.
6. The cookie is `HttpOnly`, `SameSite`, host-only, and expires within the
   data retention window.
7. Existing response shapes, the `202` envelope, `Location`, and share-link
   behavior are unchanged; the existing backend and frontend suites pass.
8. New denial tests cover all six endpoints, the no-cookie case, the malformed
   cookie case and both legacy policies.
9. `share_guard.py` and the share endpoints are not changed, and a share link
   still opens without a session cookie.
10. Celery stays disabled in production, and F-2, F-4 and F-7 stay recorded as
    open gates.

---

## 8. Open questions for approval

1. **Legacy rows:** fail closed (recommended, production celery is off), or a
   24 h `read`-only grace window because the compose stack uses celery?
2. **Cookie name:** `datalens_client` (recommended), or the `__Host-` prefix in
   HTTPS deployments (stronger, but a different name on HTTP)?
3. **`SameSite`:** `Lax` (recommended) or `Strict`? `Strict` can drop the
   cookie on the first navigation from an external link, which does not matter
   for the API but is worth confirming.
4. **Anonymous owner cleanup:** is deleting expired anonymous jobs and dataset
   rows acceptable as part of Stage 4, or should that stay a separate
   retention decision?
