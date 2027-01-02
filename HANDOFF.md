# DataLens — Project Handoff Summary

## Status as of 2026-11-06

**`CHANGELOG.md` is the authoritative history** (newest entry at the bottom, each with what, why and the bugs
found). The long "Recently added" section further down predates it; where they disagree, trust the changelog.

**Where things stand.** `main` on GitHub (`sudharshan141020/Data_Lens`) is green in CI: 372 backend tests (pytest),
443 frontend tests (Vitest, 29 files), 13 end-to-end tests (Playwright, real Chromium against the real server). Two
more Playwright specs exist but are opt-in (screenshots, demo GIF), and `live.spec.js` only runs against a deployed URL.

**Added since the sections below were written** (all in the changelog): frontend tests + CI; personal-data detection
with a share/export guard (dialog in the browser, **and enforced on the server** for share links);
"why did it change?" driver analysis; outlier-robustness check; A/B / hypothesis-test mode; "show the code" pandas
export; Period Comparison / Drivers / Robustness / Seasonality that **follow the filter bar**; deployment readiness
(configurable upload cap, health check, `npm run test:live`); MIT license, README header and demo GIF.
New backend modules: `sensitive_data.py`, `share_guard.py`, `drivers.py`, `robustness.py`, `hypothesis.py`,
`code_export.py`, `filtered_reports.py`. New endpoints: `/api/hypothesis-test`, `/api/export/code`,
`/api/filtered-reports`; `/api/share` now returns 409 for personal data unless `acknowledge_personal_data` is sent;
`/api/health` reports `max_file_mb`.

**Deploying.** `npm run build` writes to `frontend/dist`, **not** to `app/static`, which is what the server serves. After
a frontend change: `cd frontend; npm run build; cd ..; Remove-Item -Recurse -Force app\static; Copy-Item -Recurse frontend\dist app\static`,
then commit `app/static`. `render.yaml` sets the free plan, Python 3.12.7, a health check and `DATALENS_MAX_FILE_MB=10`
(measured: a 32 MB CSV peaks at ~620 MB, over the free plan's 512 MB). Check a deployment with
`$env:LIVE_URL = "https://..."; cd frontend; npm run test:live` (it detects a stale frontend and a missing cap setting).

**Open items.**
- Confirm Render redeployed from the latest push and run `npm run test:live` against it.
- README "Live demo" line is still a placeholder: put the Render address in.
- GitHub About box: description and topics (suggested text is in the 2026-11-02 changelog entry).
- Free plan: share links live in server memory, so a spin-down or redeploy ends them; at that date there was no login or rate limiting.
- Not recomputed under filters (still full data): segments, anomalies, cohorts, correlations, the changepoint marker.

**Starting a new chat.** The sandbox does not persist between chats. Upload the current project zip first (command below),
then ask for changes. Do not start editing from memory of an older version.

```powershell
cd D:\Data_Lens
$out = "$env:USERPROFILE\Desktop\datalens_full.zip"; Remove-Item $out -ErrorAction SilentlyContinue
$skip = '\\(node_modules|venv|\.venv|env|dist|build|\.git|__pycache__|\.pytest_cache|\.hypothesis|test-results|playwright-report)(\\|$)'
$root = (Get-Location).Path
$files = Get-ChildItem -Recurse -File -Force | Where-Object { $_.FullName.Substring($root.Length) -notmatch $skip -and $_.Extension -notin '.pyc','.zip' }
Add-Type -AssemblyName System.IO.Compression.FileSystem
$zip = [System.IO.Compression.ZipFile]::Open($out, 'Create')
foreach ($f in $files) { [void][System.IO.Compression.ZipFileExtensions]::CreateEntryFromFile($zip, $f.FullName, $f.FullName.Substring($root.Length + 1).Replace('\','/'), 'Optimal') }
$zip.Dispose(); "{0} files -> {1}" -f $files.Count, $out
```

## Phase work as of 2026-11-28 (read this before the 2026-11-06 status above)

The 2026-11-06 status block above is kept as history. Three phases have been worked since; `CHANGELOG.md` records the
product changes, while this section records the phase work, including the trailing-slash fix, which has no changelog
entry.

**Phase 1 — test cleanup (merged).** `575ec68a` is the merge commit for PR #1 from `freebuff/phase1` and was
`develop`'s head at that point, not the current `develop` HEAD.
It removed two tests that pinned behaviour the project has moved away from — the "four uploads run four analyses at
once" concurrency test and the "body is parsed and validated before the budget is spent" test — left the rest of the
rate-limit suite intact, added a share-cache regression test (a per-client eviction has to give its bytes back), and
ignored the test runner's `.logs/` directory. No application code changed.

**Phase 2 — share-create rate limiting (merged as PR #2).** Merge commit `651a0630` on `develop`, from branch
`phase/2-rate-limit` (based on `575ec68a`): implementation commit `67c87ed` ("Spend the share-create budget before
FastAPI reads the body"), with a documentation commit on top.

- **What the code does.** `app/rate_limit.py` gains `ShareCreateRateLimitMiddleware`, a pure-ASGI middleware that
  answers an over-budget `POST /api/share` itself, so nothing downstream — not the router and not the body-size cap —
  is called and the request body is never read, decoded or validated. `create_share_link` no longer calls the limiter;
  `GET /api/share/{token}` keeps its own limiter in the handler, because a lookup has no body to protect. The 429 body,
  `Retry-After` and the client key are unchanged: `rejection_detail` and `client_key_from_scope` are now shared by the
  handler and the middleware so they cannot drift apart.
- **Why the limiter runs before body parsing.** FastAPI reads, decodes and validates a model endpoint's body inside the
  route handler, after every middleware has run. With the limiter in the endpoint, a caller whose budget was long gone
  still got 422 for a malformed body and 413 for an oversized one — and both paid for the parse the limit exists to
  prevent, so the cheapest way to occupy a worker was to send bodies that never reached the limiter.
- **Middleware order.** In `app/main.py`, `BodySizeLimitMiddleware` is added first and
  `ShareCreateRateLimitMiddleware` second; Starlette builds the stack from the last-added inwards, so the limiter is
  the outermost of the two. Expected refusals therefore come out as 429 (budget) before 422 (validation) and before
  413 (size cap), and an oversized post is charged to the budget like any other.
- **Tests.** Focused (`tests/test_rate_limit.py`, `tests/test_body_limit.py`, `tests/test_share_cache.py`): 46 passed.
  Full backend suite at the time: 489 passed, 11 warnings — the pre-existing pandas/`dateutil` `UserWarning`s from
  `column_detector.py` and `semantic_roles.py` — and no failures, before PR #3's nine trailing-slash tests (see
  Current state).
- **Real-server verification (uvicorn 0.54.0, not just in-process ASGI).** The app was served with
  `python -m uvicorn app.main:app --host 127.0.0.1 --port 8099` and
  `DATALENS_SHARE_CREATE_LIMIT=3 DATALENS_RATE_WINDOW_SECONDS=5 DATALENS_MAX_BODY_MB=1`, and driven over TCP by
  httpx2 2.16.2, `curl`, and a raw socket. Under budget, a normal post answered 200 and an oversized one 413. Over
  budget, a normal, a malformed, an oversized, a 6 MB `Content-Length` and a 6 MB chunked post all answered
  `429` with `{"detail": "Too many requests. Try again in 5 seconds."}` and `retry-after: 5`. The refused 6 MB upload
  was answered after ~64 KB had been written, and the client then wrote the whole remaining body with no reset, no
  EPIPE and no hang (raw socket: 255 further 32 KB chunks after the reply); `curl` uploaded nothing and printed a
  clean 429; the server log showed no traceback, reset or broken pipe. After the window rolled over the same client
  was served again (200), the read endpoint stayed unaffected (200), and 10 simultaneous posts produced exactly
  3 × 200 and 7 × 429. **The earlier worry that refusing an uploading body would surface as a connection reset did not
  reproduce** — uvicorn drains the rest of the body instead of resetting — so no code was changed for it.
- **Status (historical).** Merged as PR #2, merge commit `651a0630`; nothing was deployed as part of the merge. The known
  limits are unchanged: the budget is per client key (see `DATALENS_TRUSTED_PROXIES`), in memory per process, so per
  worker; and a CORS or auth middleware added *later* in `app/main.py` would sit outside the limiter and would not
  decorate its 429s. The trailing-slash note that used to be in this bullet was wrong and is superseded by Phase 2B
  below: Starlette does not redirect `POST /api/share/` with a 307 — it answers 405 — and the slashed spelling now
  spends the same budget.

**Phase 2B — trailing-slash charging (merged as PR #3).** Merge commit `171c4986` on `develop`, from branch
`phase/2b-trailing-slash`, commit `5927d08` ("Charge trailing-slash share requests to the create budget").

- **What the code does.** `ShareCreateRateLimitMiddleware._applies` folds exactly one trailing slash into
  `SHARE_CREATE_PATH`, so `POST /api/share/` is charged to the same per-client window as `POST /api/share`.
  `/api/share//` is not normalised and is not charged, and no other path or method is rewritten.
- **What a slashed request still is.** Under budget it is passed through to the application and answers 405, exactly
  as before: the middleware does not redirect it and does not create a share link. Over budget, either spelling gets
  429 with the existing `Retry-After` and `{"detail": "Too many requests. Try again in ..."}` body.
- **Unchanged.** Ordering (429 before 422 and 413, body never read), the separate `GET /api/share/{token}` read
  limiter, and the process-local counter are as described under Phase 2.

**Current state (2026-11-28).** `develop` is at `171c4986` (PR #3 merge), `main` at `6b0ec830`. PR #2 and PR #3 are both
merged. The backend suite on `develop` `171c4986` passes 498 tests, 11 pre-existing pandas/`dateutil` warnings — the 489
recorded in the Phase 2 note is the count before PR #3's nine trailing-slash tests. The frontend suite passes 449 tests
(Vitest, 29 files). Both were run locally. The Playwright smoke test passed in CI for PR #3's head `5927d08`; it was not
run in the local Linux sandbox (missing browser system libraries), so that result is CI, not local.

**Merge into the feature branch (2026-11-30).** `origin/develop` (`e30bffe`, PR #4) was merged locally into
`freebuff/fa7e4c05bc3af02e76b2284c` as merge commit `3dff878` (parents `ffb91de` and `e30bffe`); nothing was pushed.
The merge keeps both lines: develop's rate-limit middleware and documentation, and this branch's share guard, async
jobs, datasets, secrets, and job-based compare/exports. Conflicts were limited to this file and
`tests/test_rate_limit.py`; the removed "body is parsed and validated before the budget is spent" test asserted the
ordering the middleware deliberately reversed, so develop's rewrite replaced it. Test counts after the merge: 625
backend (626 with the F-1 fix below), 454 frontend, 11 pre-existing pandas warnings.

## What it is
A universal, rule-based data analytics platform (originally "Sales Insights
Ledger," renamed to **DataLens**). Upload any CSV/Excel file → it detects
the domain (healthcare, sales, retail, education, HR, traffic, finance, or generic),
understands the data's structure, and produces a full analysis: dataset
profile, top-3 key analyses, a narrative "Story," findings, weak
points/recommendations, data quality report, and a correlation center.

**Critically: 100% rule-based, no LLM/AI API calls anywhere.** This was a
deliberate choice from the start — keeps it free to run and safe to deploy
publicly (no per-user API cost, no abuse risk). Do not suggest adding an LLM
call to "improve" insights — that would violate a core design constraint.

## Tech stack
- Backend: Python, FastAPI, pandas
- Frontend: React + Vite, Recharts for charts, lucide-react for icons
- Single process: FastAPI serves both the API and the built React app
  (no separate frontend/backend servers needed)
- Deployment: Render (free tier), auto-deploys from GitHub on push
- No database, no auth — everything processed in-memory per request

## Current visual design
**Light and dark themes**, switched by a toggle in the top bar (the page sets `data-theme="light"|"dark"` on the root
element). The earlier black-and-white-only theme is now just the dark one. All colour comes from CSS variables defined
in `frontend/src/index.css`: `--ink` (page background), `--surface`, `--surface-raised`, `--border`, `--border-soft`,
`--text`, `--text-muted`, `--text-faint`, `--teal` (the accent), `--on-accent` (text on an accent), `--red`, `--amber`,
`--shadow-raised`. **Use only these.** A variable that does not exist silently falls back to whatever default you wrote,
which is how a warning dialog once shipped dark-on-dark in the light theme. Check contrast in BOTH themes whenever UI changes
(`e2e/features.spec.js` has a WCAG contrast test for the personal-data warning).

## Architecture (backend, all in `app/`)
Built in phases, each a separate tested module — this layering matters,
don't collapse it:

1. **`semantic_roles.py`** — classifies every column into a semantic role
   (FINANCIAL_METRIC, PROFIT, DISCOUNT, DATE, CONDITION, HOSPITAL, CATEGORY,
   IDENTIFIER, etc.) via keyword matching + dtype/cardinality fallback.
2. **`domains.py`** — scores which domain (healthcare/sales/education/hr/
   traffic/finance/generic) the dataset belongs to, based on which semantic
   roles are present. Only counts genuinely distinctive roles (learned the
   hard way: generic roles like CATEGORY caused false positives).
3. **`understanding.py`** — `understand_dataset(df)` produces a
   `DatasetProfile`: domain, confidence, primary entity, measures (each
   tagged sum/avg aggregation), dimensions (each tagged chartable/not).
   This is the single source of truth everything downstream consumes.
4. **`analyzers/`** — plugin architecture. `base_analyzer.py` defines the
   interface (`choose_dashboard`, `generate_findings`, `detect_weak_points`,
   `generate_story`, etc.); one file per domain
   (`healthcare_analyzer.py`, `sales_analyzer.py`, etc.) each just sets a
   few class attributes (`headline_dimension_roles`, `key_kpis`) — no
   domain-specific logic scattered elsewhere. `registry.py` maps domain
   name → analyzer class. Adding a new domain = one new small file +
   one registry line.
5. **`analysis_planner.py`** — decides WHICH analyses to run and picks
   chart types (line/donut/horizontal_bar/scatter/heatmap/boxplot/treemap)
   via explicit rules. Also ranks importance and picks the diverse top-3
   for the dashboard. Also generates "chart reasoning" text (why this
   chart was chosen).
6. **`executor_v2.py`** — actually computes the chart data for each
   planned analysis spec.
7. **`insight_engine.py`** — positive findings ("X is the most common Y").
8. **`weak_points.py`** — problems, each with Problem/Impact/Priority/
   Suggested Action, written in **plain English on purpose** (no jargon
   like "margin," "concentration," "IQR" — explicitly requested).
9. **`story_engine.py`** — chains findings/weak points into a narrative
   arc (Trend → Breakdown → Driver → Recommendation). Not a new detection
   engine — pure narrator over existing data.
10. **`data_quality.py`** — missing values, duplicates, constant columns,
    outliers, quality score.
11. **`correlation_center.py`** — strongest positive/negative relationships,
    each with a real p-value (Pearson r + two-sided t-test) and a caveat
    when the sample is too small or the result isn't significant — a
    strong r on 12 rows gets flagged, not presented as a confident
    finding. Also runs a VIF (variance inflation factor) check across all
    measures to catch multicollinearity — redundant metrics that only
    look independent pairwise. Both are additive to the original
    pairwise-correlation logic; nothing about the original ranking/
    pick-strongest behavior changed, these just attach more context to it.
12. **`kpi.py`, `insights.py`, `column_detector.py`, `planner.py`,
    `executor.py`** — the ORIGINAL sales-specific pipeline, kept running
    alongside the newer domain-aware one for zero regression risk. Both
    coexist in `main.py`'s response (legacy fields + a `v2` key with
    everything new). Don't be surprised two systems exist — that was
    intentional, additive-not-destructive engineering.

## Frontend (`frontend/src/`)
Key components: `ExecutiveSummary`, `IntelligentDashboard` (top-3),
`StoryMode`, `AnalysisExplorerV2` (sectioned: Trends/Distributions/
Relationships/Correlations/Outliers), `FindingsPanel`, `WeakPointsPanel`,
`DataQualityCenter`, `CorrelationCenter`, `Sidebar` (multi-file sessions,
pin, combine), `AnalysisChartV2` (renders all 7 chart types).

## Known regression-prone spots (fixed once, could break again if edited)
- **pandas 3.x changed string dtype** away from `object` — always check
  `pd.api.types.is_string_dtype()`, not `dtype == object`.
- **Identifier columns** (sequential IDs like PassengerId) must be excluded
  from becoming "the metric" — a numeric column with near-100% unique
  values isn't a real measure.
- **CSS token semantics**: `--ink` means "page background," not literally
  ink-black — its actual color has flipped between themes (dark→light→
  dark again). Any hardcoded `color: var(--ink)` assuming a specific
  literal color is fragile — check contrast whenever the theme changes.
- **top-3 diversity logic** in `analysis_planner.py`'s `top_n()`: only
  enforces unique *subject* (column), not unique *type* — an earlier
  stricter version blocked legitimate second entity-distribution analyses.

- **CSS variables that do not exist** (see the design section): always use the real tokens.
- **JS unicode escapes in JSX text** (`\\u25B6`) render literally and build clean; a Vitest scan fails on them.
- **Regexes over user-controlled text must be linear.** An email regex that scans a long run of letters with no `@` is quadratic
  and can freeze the server from one request (it hung a test for five minutes). `share_guard.py` finds each `@` and examines a
  bounded window; keep it that way, and keep the timing tests.
- **Test names must be short.** pytest stores the current test name in an environment variable, Windows caps those at 32,767
  characters, Linux does not. A huge `parametrize` value passes in CI and breaks on a Windows machine. `tests/conftest.py` fails
  collection on any name over 1,000 characters; build big inputs inside the test.
- **Masking works by structure, not only by value.** A masked identifier column also appears as raw numbers in the at-risk list
  and in scatter charts; `maskV2` handles those places explicitly. A test on the real captured analysis guards it.
- **The frontend fixture must be regenerated** after any change to the `/api/analyze` response:
  `python scripts/regenerate_frontend_fixture.py`, then `npm test`. A stale fixture makes new features look "blocked".
- **A guard that only checks what was uploaded is the wrong guard.** The share check looks at what is being PUBLISHED.

## Deployment
- Live on Render, auto-deploys from GitHub on push to main
- Workflow: edit local files → test with `start.bat` → `git add . && git
  commit && git push` → Render redeploys automatically (check the Render
  dashboard's "Events" tab to confirm a deploy actually triggered)
- **`venv` breaks if the project folder is moved/renamed** — Windows bakes
  absolute paths into it. Delete and recreate `venv` after any move.

## What's NOT built yet (from the roadmap discussions)
- More domains beyond the current 9 (Agriculture, Sports, Customer Support)
- Auth + persistence + saved workspace — **flagged multiple times as a
  real product-direction decision**, not just a feature: current app is
  pitched as "nothing is stored," adding accounts/persisted uploads
  reverses that and brings real responsibilities (password hashing,
  per-user data isolation). Needs a deliberate yes/no, not a default.
- Performance/caching for very large datasets (100K+ rows) — the two
  actual bottlenecks found there are now fixed (see below); the
  filtering-disables-past-100K ceiling is a deliberate payload-size
  tradeoff, not a performance limitation, and hasn't been revisited.
- Sunburst charts, map visualizations (mentioned as "future" in specs)

## Recently added (worth knowing about if picking this back up)
- **Share links, and the limits around them** (`app/share_cache.py`,
  `app/rate_limit.py`, `app/body_limit.py`, `app/main.py`): `POST /api/share`
  keeps a snapshot in memory for 24 hours; `GET /api/share/{token}` returns it.
  Three things were added on top of the original feature:
  1. **Revocation.** Creation returns a `revoke_token` in addition to the URL
     token -- deliberately separate, because the URL is the part people paste
     around and so cannot be the credential for deleting it (stored only as a
     SHA-256 hash, compared with `hmac.compare_digest`).
     `DELETE /api/share/{token}` with `X-Share-Revoke` deletes the link; a wrong
     secret returns 403 and changes nothing. The frontend keeps that revoke
     token in memory, per session, for the tab that created the link, and the
     Export menu shows a **Revoke share link** item only while one is held --
     so a link can be deleted from the UI rather than only by hand. A reload or
     another device has no revoke token, and therefore no revoke item: the proof
     of creation was never in the URL (or in storage) to begin with.
  2. **Honest expiry.** Every token is `<random>_<expiry in base 36>`, so the
     expiry is readable from the token alone. That is what lets a miss answer
     410 "expired on <date>" (aged out), 404 "no longer available" (revoked, or
     lost with the process), or 404 "doesn't exist" (never ours), instead of one
     generic 404 for all three -- without keeping a tombstone for every dead link.
  3. **Limits.** Both share endpoints are rate-limited per client (sliding
     window, 30 creates / 120 reads a minute); `render.yaml` sets
     `DATALENS_TRUSTED_PROXIES=1` because Render's proxy is the socket peer, and
     without it every visitor would share one budget. Every non-upload request
     body is refused over 25MB *before* anything parses it (`app/body_limit.py`,
     `DATALENS_MAX_BODY_MB`; the endpoints' own size checks ran only after the
     whole body had been decoded). The gate is "not multipart", not "is JSON":
     FastAPI still buffers the body for a model endpoint when the caller declares
     `text/plain`, so a cap that watched only `application/json` could be skipped
     by changing one header. Uploads keep their own streaming cap. One subtlety
     worth keeping: the streamed refusal is raised as an `HTTPException`, because
     FastAPI rewrites any other exception raised while it reads a model body into
     a misleading 400 "There was an error parsing the body" -- a chunked 27MB
     `text/plain` post really did answer 400 before that, and 413 after. The cache
     also gives each address 15MB / 20 links of its own, evicting that address's
     oldest entries first, so one caller looping creates cannot push out everyone
     else's live links.
  What the UI does and does not do: it copies the URL and keeps `revoke_token` in
  memory for the tab, so **Revoke share link** works for a link created in that
  tab; links created elsewhere stay API-only (curl/scripts), which is the
  intended trade -- the key is the only proof of creation and is not persisted.
- **Marketing domain** (`analyzers/marketing_analyzer.py`): 9th domain,
  same additive plugin pattern -- new semantic roles (CAMPAIGN, CHANNEL,
  IMPRESSIONS, CLICKS, CTR, CONVERSION_RATE, CPC, ROAS, AD_SPEND). Verified
  with a synthetic campaign dataset: detects at full confidence, correct
  KPI vocabulary, and CTR/Conversion Rate/ROAS all correctly average
  rather than sum (a rate summed across rows would be meaningless).
- **Manufacturing domain** (`analyzers/manufacturing_analyzer.py`): 8th
  domain, same additive plugin pattern as Retail -- new semantic roles
  (DEFECT_RATE, DOWNTIME, UNITS_PRODUCED, MACHINE, SHIFT,
  PRODUCTION_LINE), one domains.py entry, one analyzer file, one registry
  line. Verified: a synthetic manufacturing dataset (production line,
  machine, shift, defect rate, downtime columns) detects as
  "manufacturing" at full confidence, with Defect Rate correctly averaged
  (not summed) in findings.
- **Bug fix found while building it, affecting Retail too**: `STORE`,
  `SUPPLIER`, and `WAREHOUSE` were referenced in RetailAnalyzer's
  `headline_dimension_roles` but were never actually added to
  `DIMENSION_ROLES` in `understanding.py` -- meaning columns with those
  roles could never become real dimensions, so the "Store Performance"
  breakdown could never have worked for any retail dataset since Retail
  was added. Fixed by adding STORE/SUPPLIER/WAREHOUSE (and the new
  MACHINE/SHIFT/PRODUCTION_LINE) to DIMENSION_ROLES. Also gave
  INVENTORY_LEVEL/REORDER_POINT/UNIT_COST/DEFECT_RATE/DOWNTIME/
  UNITS_PRODUCED explicit entries in MEASURE_ROLES with correct
  aggregations (e.g. UNIT_COST and DEFECT_RATE average rather than sum)
  instead of relying on the generic "sum" fallback default.
- **150K-row performance fix** (`column_detector.py`, `semantic_roles.py`):
  a 150K-row file took 4.59s end-to-end; profiled every pipeline stage
  individually to find out why rather than guessing. Two real causes,
  both in column-role detection, both fixed:
  1. `_is_usable_column()` (the completeness guard added earlier) was
     called inside nested role x hint x column loops with no memoization
     -- the same column's non-null count got redundantly recomputed
     potentially hundreds of times. Fixed by computing it once per column
     up front.
  2. The bigger one: `_dtype_fallback()`'s date-detection heuristic ran
     `pd.to_datetime()` over the *entire* column for every unmatched text
     column (e.g. Order ID, Customer ID), and dateutil's lenient parser is
     slow at scale even when it correctly concludes "not a date." Fixed
     by sampling up to 1000 values instead of scanning the full column --
     statistically just as reliable for a yes/no classification, ~30x
     faster in isolation (3.09s -> 0.10s for `detect_columns` alone).
  Net result: 4.59s -> ~2.5-2.8s end-to-end on the same 150K-row file,
  with identical output (verified the column mapping was byte-for-byte
  unchanged before/after). Smaller datasets improved too as a side
  benefit -- the ~10.5K stress-test dataset went from ~1.2s to ~0.8s.
- **Global search** (`frontend/src/searchUtils.js`,
  `frontend/src/components/SearchBar.jsx`): a single search box over
  findings, weak points, story beats, chart titles+reasoning, and
  correlation pairs, built as a flat client-side index from the same v2
  result already in memory -- no backend involvement. Simple substring
  matching, word-boundary matches ranked above mid-text ones. Clicking a
  result scrolls to and briefly highlights it; chart results are a special
  case since the Explorer only renders one analysis at a time (behind a
  section tab + dropdown) -- search drives that selection via a
  `jumpTarget` prop on `AnalysisExplorerV2` rather than a plain scroll.
  Verified against a real analysis result: 34 indexed entries across 5
  categories on the sales demo, spot-checked several queries by hand to
  confirm every match was genuine (including a few that looked surprising
  at a glance, e.g. a "region" search surfacing a Sales-vs-Profit scatter
  chart because its reasoning text mentions being grouped by Region).
- **Interactive filtering** (`app/filtering.py`, `frontend/src/filterUtils.js`,
  `frontend/src/components/FilterBar.jsx`): date range + per-dimension
  multi-select filters that live-update charts. Deliberately kept the
  backend fully stateless -- rather than a `/api/filter` endpoint with
  server-side session state, `/api/analyze` now also returns
  `filterable_data`, a compact row-level slice (date + measure + dimension
  columns only, never the whole raw file) that the frontend filters and
  re-aggregates entirely client-side, no further server round trips.
  Covers `trend` and `distribution_sum`/`distribution_count` chart types
  (the three most common); scatter/heatmap/boxplot/correlation-matrix
  aren't recomputed client-side and the UI says so explicitly rather than
  silently leaving them stale. Disables itself above 100K rows (see
  roadmap note above) and above 40 distinct values for a given dimension
  (not meaningfully filterable at that cardinality). Verified the
  client-side aggregation produces byte-for-byte identical numbers to the
  backend's own computation when no filter is applied, and reruns in
  ~14ms end-to-end on a 10.5K-row dataset with a two-dimension filter
  applied.
- **PDF export** (`app/pdf_report.py`, new `/api/export/pdf` endpoint):
  stateless by the same logic as filtering -- the frontend sends back the
  analysis JSON it already has, the backend just formats it into a PDF.
  Mirrors the Excel export's content (Overview, Story, Findings, Weak
  Points, Data Quality, Correlations, Multicollinearity). The frontend
  strips `filterable_data` before sending, since the PDF generator never
  reads it and it can be a substantial payload on large datasets.
- **Retail domain** (`analyzers/retail_analyzer.py`): 7th domain, added purely
  additively per the plugin architecture -- new semantic roles
  (INVENTORY_LEVEL, REORDER_POINT, SUPPLIER, STORE, WAREHOUSE, UNIT_COST) in
  `semantic_roles.py`, one new entry in `domains.py`'s DOMAIN_SIGNALS, one
  new analyzer file, one registry line. Deliberately kept distinct from
  "sales" (inventory/supply-chain signals vs. transaction/discount signals)
  so datasets with both sets of columns resolve to whichever has the
  stronger weighted signal rather than colliding. Verified: a synthetic
  retail dataset (stock level, reorder point, supplier, store columns)
  detects as "retail" at full confidence; the existing sales demo dataset
  still detects as "sales" -- no regression.
- **Correlation significance + multicollinearity** (`correlation_center.py`):
  every correlation now carries `n`, `p_value`, `significant`, `strength`,
  and a plain-English `caveat`. New `analyze_multicollinearity()` function
  computes VIF per measure via plain least-squares (no sklearn needed).
  Added `scipy` and explicit `numpy` to `requirements.txt`.
- **Excel export** (`frontend/src/exportReport.js`): entirely client-side
  via SheetJS (`xlsx` npm package) — multi-sheet workbook (Overview,
  Story, Findings, Weak Points, Data Quality, Correlations,
  Multicollinearity), triggered from a button in `App.jsx`. No backend
  endpoint involved, consistent with the no-persistence design. Note:
  `npm audit` flags `xlsx` with a known prototype-pollution/ReDoS
  advisory with no patch available — low risk here since it's only used
  to *write* files from our own data, never to parse untrusted uploads,
  but worth knowing if `npm audit` output looks alarming later.

## Working style established in this project (worth carrying forward)
- Big feature requests get built in explicit phases, tested end-to-end
  after each one, with real datasets (not just the happy path) — several
  real bugs were only caught this way (pandas dtype bug, PassengerId
  picked as "revenue," top-3 diversity bug, contrast bugs after theme
  changes). Keep testing thoroughly before declaring something done.
- Changes are additive when possible — old working pipelines aren't torn
  out until a replacement is proven solid.
- **Commit messages name the problem being solved, not just the change.** The
  subject says what was wrong (or what was possible that shouldn't have been),
  and the body says why this change closes it — "Cap every non-upload body ..."
  rather than "Update body_limit.py". Someone reading the GitHub history should
  be able to tell which problem a commit solved, and what would have happened
  without it, without opening the diff.
- This sandbox's filesystem does NOT persist between conversation
  sessions — if starting a new chat, you'll need to **re-upload your
  current project zip** (exclude `venv/` and `frontend/node_modules/`,
  those are huge and regenerate automatically) before any further backend
  or frontend edits can be made, same as had to happen this session.
- **Every change gets a `CHANGELOG.md` entry**, appended at the bottom: what, why, decisions, the bugs found along the way, limits,
  files. Date it from the system clock (`date +%F`), never an estimate. (Nine headings were once guessed and had to be corrected.)
- **Deliver one zip per change, containing only the files that changed**, extracted over the project root, and say how to verify
  it (the expected test counts). The user works in Windows PowerShell and pastes terminal output back; ask for it.
- **"Verified" means run.** Run all three suites before delivering. For any guard or check, also switch the protection OFF and
  confirm the test fails (a test that passes either way tests nothing; one such test was caught this way). Look at screenshots of
  UI work: tests did not catch unreadable text or a distorted chart.
- **Drive the real thing.** A real Chromium against the real server found bugs unit tests missed (a privacy leak in masking,
  unreadable text). If the sandbox cannot download Playwright's browser, an npm-packaged Chromium
  (`@sparticuz/chromium`) works with `PLAYWRIGHT_CHROMIUM_EXECUTABLE`.
- **Reuse, don't re-implement.** Filter-aware reports call the same Python functions the upload does, and are tested against
  running the whole pipeline on a pre-filtered file.
- **Be honest about limits** in the docs and the UI (what the guard cannot catch, which panels do not follow filters).
- If the sandbox resets mid-task, rebuild from the original upload plus the delivered zips (in order) and check the test counts
  match the last reported ones before continuing.


## Upgrade handoff (current state)

### Objective
Upgrade the existing DataLens repo (`sudharshan141020/Data_Lens`) from a
synchronous single-instance analytics app into a scalable, cloud-ready platform
(PostgreSQL, Redis/Celery, S3-compatible object storage, Docker/API/worker split)
while preserving the existing analytics features and tests; keep this file current;
commits named for the problem they solve.

### Requirements
- Commit messages must state which problem a commit solves; Codebuff attribution
  footer on commits.
- Commits/pushes to `main` authorized; repo-local identity
  `sudharshan141020 <sudharshan.n2005@gmail.com>`.
- Do not run `npx convex`; no browser tools unless asked.
- Frontend source change ⇒ `cd frontend && npm run build:static` and commit
  `app/static` in the same commit.
- Preserve existing frontend (React 19/Vite/Recharts) and all existing tests.
- Three architecture decisions: no Kubernetes (Docker enough), no 100 concurrent
  analyses by default (accept 100 jobs, queue, execute as measured resources
  allow), don't overload the MSI laptop (dev via Docker with low worker
  concurrency; million-row/100-user benchmarks on cloud staging only).
- Recommended stack: React+Vite, FastAPI, PostgreSQL, Celery, Redis broker,
  S3-compatible storage, Pandas+PyArrow (evaluate DuckDB), Docker+Compose,
  managed containers, future K8s only if justified.

### Decisions
- Body-size cap: report claimed a "text/plain body bypass"; investigation found
  it does **not** exist on current `main` (commit `a240baf` already widened the
  cap from JSON-only to "all non-multipart"; `a240baf` already fixed the
  400→413 stream refusal. So the vulnerability report's specific claim is closed;
  **no size-cap code change was made or needed.**
- Phase 2 review: trimmed one redundant comment line from `Dockerfile`, removed
  the unnecessary `frontend/Dockerfile` entirely (the API image serves the built
  frontend; a separate frontend image adds a build stage for no current benefit),
  and removed the worker's empty bind mount to `frontend/dist` (workers don't
  serve static assets). No other unnecessary scope was found.
- Phase 3 persistence story decided as: SQLAlchemy declarative models now
  (`app/models.py`), a small object-storage interface with local-disk + S3 paths
  (`app/storage.py`), and a migration entry point that is currently
  `python -m app.migrate init` (create_all from models) with Alembic stubbed in
  `app/alembic.ini` for the moment a second model revision needs versioned
  migrations. The share endpoints are **not** yet re-wired to use `ShareLink`;
  the in-memory share path still works unchanged until that wiring comes later.

### Work state

#### Completed
- Full repository audit of backend and frontend.
- Live reproduction on port 3000 showing 26MB and 30MB text/plain bodies both
  return 413; 30MB multipart upload returns 400; "Content-Length: 100" lie
  returns 400 from uvicorn. The text/plain bypass does not exist.
- Phase 2 Docker foundation committed as `e9d80b5` (10 files, 475 insertions):
  `Dockerfile`, `docker-compose.yml`, `.dockerignore`, `.env.example`,
  `app/database.py`, `app/worker.py`, `app/tasks.py`, updated `requirements.txt`
  (+SQLAlchemy, psycopg2-binary, celery, boto3) and `requirements-dev.txt` (+redis),
  plus the Phase 2 review cleanup (trimmed Dockerfile comment, removed
  `frontend/Dockerfile`, removed worker static-volume).
- Local verification of Phase 2: `app.database`, `app.worker`, `app.main` import
  cleanly with new deps; 53 share/rate/body-limit tests pass.
- Phase 3 persistence committed as `79ecdf3` (6 files, +728/-24):
  `app/models.py`, `app/storage.py`, `app/migrate.py`, `app/alembic.ini`,
  `docker-compose.yml` (worker restore), and deletion of `frontend/Dockerfile`.
- Verified: models import cleanly and produce the expected four tables; local
  storage backend reads/writes/deletes objects with correct content types and
  sizes; 53 existing tests still pass.

#### Phase 3 wiring
- Share endpoints now go through `app/share_store.py`, which keeps the same
  create/get/revoke contract and picks a backend from `DATALENS_SHARE_STORE`:
  - `memory` (the default): delegates to `app/share_cache.py` unchanged, so
    local runs, Render, and every existing share test behave exactly as before.
  - `database`: a `share_links` row plus the payload in object storage, with a
    reference (URI, size, SHA-256) on the row. docker compose sets this, so a
    link survives an API restart and any API instance can serve it.
- The per-caller quota is preserved in the database backend: `ShareLink` gained
  `creator_key_hash` (SHA-256 of the client key, not the address) and
  `size_bytes`, and eviction uses the same per-client-then-global policy.
- Fixed Phase 3 defects the new tests exposed:
  - `app/database.py` referenced a `SessionLocal`/`engine` that did not exist, so
    `session_scope`, `get_session` and the migration runner could not work. The
    engine/session factory are now real lazy accessors, and `reset_engine()`
    disposes the old engine so tests can point at SQLite.
  - `app/migrate.py` imported a symbol `app.database` never defined.
  - `Dataset` was missing the `jobs`/`share_links` relationship sides, so mapper
    configuration failed at the first query.
  - JSONB was used unconditionally, which made the models impossible to run on
    SQLite; `JSON_VALUE` uses JSONB on PostgreSQL and plain JSON elsewhere.
  - `func.lit()`/`func.true()` as server defaults were invalid SQL; replaced.
- Decision on migrations: keep `python -m app.migrate init` (`create_all` from
  models) for now. There is still no deployed schema to migrate between, and
  `create_all` is idempotent. Alembic stays stubbed in `app/alembic.ini` for the
  first revision that needs a versioned script; the columns added here are part
  of the initial schema, not a migration.
- Tests: `tests/test_persistence.py` (11 tests) exercises the database backend,
  migration runner and storage interface against SQLite plus a temp data
  directory. The share/guard/rate/body/api suites (141 tests) pass with the
  memory backend unchanged.

#### Phase 2/3 review (2026-11-23) — defects found and measures taken
Reviewed the Docker foundation, the persistence layer and the share store as
built, not as described. Full suite at the start of the review: 494 passed.
None of the findings were in the analytics pipeline; all were in the new
infrastructure layer.

Security
- **Local storage accepted escaping URIs.** `_local_path_for` joined the URI
  remainder under `DATALENS_DATA_DIR` without checking it, so
  `datalens:///etc/passwd` resolved to `/etc/passwd` and
  `datalens://../secrets` to `/app/data/../secrets`. A URI is persisted in a
  row and read back later, so a tampered or future user-supplied reference
  could read/delete arbitrary files as the container user. Now every local URI
  is resolved and must stay inside the data directory (absolute paths, `..` and
  empty keys are refused), and upload URIs sanitise the owner id as well as the
  filename.
- **S3 backend could be pointed at another bucket.** `store_object("shares", …)`
  treated `shares` as a *bucket name*, and `storage_uri_for_upload` produced
  `s3://<owner>/<dataset>/<file>`, so S3 mode wrote to buckets that do not
  exist (500 on every share) and would have read any bucket a stored URI
  named. The logical namespace is now a key prefix under the one configured
  bucket, and a URI naming a different bucket is refused.
- **Database password leaked into logs.** `python -m app.migrate init` printed
  the full connection URL, including the password, to stderr — i.e. into
  container logs. It now prints `redacted_db_url()`.
- **Compose exposed PostgreSQL and Redis on all interfaces** with a development
  password / no auth at all. Both are now published on `127.0.0.1` only.
- **`.dockerignore` did not exclude `.env`** (build context is the whole repo).
  Added `.env`, `.env.*` and local data directories, and fixed the ` Thumbs.db`
  typo that made that line a no-op.

Working
- **The schema was never created in the container stack.** Compose set
  `DATALENS_SHARE_STORE=database` but nothing ran the migration, so the first
  `POST /api/share` would answer 500 on a missing `share_links` table. Added a
  one-shot `migrate` service; `api` and `worker` wait for
  `service_completed_successfully` before starting.
- **The data volume was not writable by the non-root user.** `/app/data` did not
  exist in the image, so docker created the mounted named volume root-owned and
  uid 1000 could not write a share payload. The Dockerfile now creates
  `/app/data` before `chown` and `USER`.
- **The API served no frontend in Docker.** `main.py` defaults `STATIC_DIR` to
  `<app package>/static` (`/app/app/static`), while compose mounts the build at
  `/app/static`. Compose now sets `DATALENS_STATIC_DIR=/app/static`.
- **The worker could not see the API's objects.** It had no `api_data` volume
  and no `DATALENS_DATA_DIR`, so a Phase 4 job would read a dataset path that
  does not exist in its container. It now mounts the same volume read-write.
- **Redis was configured to evict broker data.** `allkeys-lru` under memory
  pressure silently drops queued Celery jobs. Switched to `noeviction`, so a
  full queue fails loudly instead.
- **A password with `@`, `:` or `/` produced an unparseable DB URL** (confirmed:
  `make_engine()` raised `ValueError: invalid literal for int()`). URL assembly
  now goes through `sqlalchemy.engine.URL`, which quotes credentials.
- **`app/storage.py` defined `object_exists`, `storage_info`, `_local_exists` and
  `_local_delete` twice.** The first copies were dead (shadowed by the later
  ones), which is how the two conventions in the file drifted apart. Removed.
- **Celery result backend was derived with `replace("/0", "/1")`**, which
  rewrites a port (`:63790`) and collides database 10 with database 1. It is
  parsed now; the worker also retries the broker on startup instead of exiting
  on a container start race.

Checks after the fixes: `tests/test_storage_security.py` (8 tests) added for the
path confinement, bucket handling, URL quoting and redacted output;
`tests/test_persistence.py` still passes (11); `docker compose config -q`
validates the Compose file, including the new dependency conditions and
`DATALENS_STATIC_DIR`. Still not verifiable here: an actual `docker compose
build/up` (no Docker daemon) and a real PostgreSQL server.

#### Phase 1 review (2026-11-23) — defects found and measures taken
Reviewed the Docker foundation as built (commit `e9d80b5` plus the later
cleanup), not as its commit message described it. No analytics code was
involved; every finding was in the container/queue foundation.

Security
- **The image's worker could never have talked to Redis.** The image installs
  `requirements.txt` only, which asked for plain `celery>=5.3`; the redis client
  was declared in `requirements-dev.txt`, i.e. present locally and in CI and
  absent from the deployed worker. kombu's Redis transport raises
  `ImportError('Missing redis library (pip install redis)')` on the first
  connection, so the worker container would have started, picked up a task and
  failed every one of them. `requirements.txt` now asks for `celery[redis]`
  (the documented install form) and the duplicate dev line is gone.
- **No authentication on the API is unchanged and still deliberate**: it is
  Phase 7's job, and the app is currently a public stateless demo. It is
  recorded here rather than "fixed", because adding accounts now would change
  the product's "nothing is stored" promise rather than close a bug.
- **Compose published the API on all interfaces** (`${DATALENS_API_PORT}:8000`).
  That is intentional for a UI you open in a browser; the database and Redis are
  the ones that must stay on loopback, and they do (Phase 2/3 review).

Working
- **The Compose stack served nothing but 404s.** `api` mounted
  `./frontend/dist` at `/app/static` and set `DATALENS_STATIC_DIR=/app/static`.
  But this project's build writes `frontend/dist` only transiently and copies it
  into the committed `app/static` (`frontend/scripts/copy-static.mjs`), and
  `frontend/dist` is both gitignored and `.dockerignore`d — a fresh clone has no
  such directory, so docker created an empty one and every page 404'd. The
  committed build is already in the image at `/app/app/static` via `COPY app/`;
  compose now points there and the host mount is gone (kept as a commented
  override for frontend iteration). This also removes the root-owned-empty-dir
  failure mode of mounting a path that does not exist.
- **Accepted jobs were lost on a broker restart.** Redis ran
  `--appendonly no` with no volume, so a restart (or `docker compose down`)
  dropped every queued analysis silently. Now `appendonly yes` with a
  `redis_data` volume, for the same reason the eviction policy is `noeviction`:
  a queue that fails loudly is better than one that forgets.
- **A worker was SIGKILLed 10 seconds into shutdown.** Compose's default stop
  timeout cut Celery off mid-analysis, and a task killed without warm shutdown
  is never handed back to the queue. `stop_grace_period: 60s` gives it time to
  finish or requeue.
- **`DATALENS_RUN_MODE` was set on both services and read by no code.** The
  API/worker split is the container command, not an environment variable;
  removed rather than left as a knob implying behaviour it does not have.
- **`python -m app.migrate init --verbose` was accepted and ignored**, although
  its help text promised "Log SQL". It now turns on engine echo before
  `create_all()`, verified by running it against SQLite and seeing the
  `CREATE TABLE` statements.
- **The `_read_upload` "buffers the whole file first" note in this file was
  stale.** The function already reads in chunks and raises as soon as the total
  passes the cap. Corrected rather than "fixed" again; the remaining truth is
  that Starlette spools the multipart body to disk first, so the cap bounds RAM.

Checks after the fixes: `docker compose config -q` validates the new static dir,
the `redis_data` volume, `stop_grace_period` and the removed `RUN_MODE`;
`python -m app.migrate init --verbose` against SQLite prints the DDL; the full
pytest suite still passes. The image itself still cannot be built in this
sandbox (no Docker daemon), so a new CI job — `Container image builds and runs`
— now builds it on every push and asserts, inside the container, that
`app.main`, `app.worker`, `app.migrate` and the `redis` client import, that
`/app/app/static/index.html` exists, that `/app/data` is writable, and that the
process is not uid 0. That job is the standing answer to "Docker is unverified
here"; it has not been executed from this workspace either.

#### Phase 4 (2026-11-23) — /api/analyze runs as an AnalysisJob
`/api/analyze` now has two execution modes, read per request from
`DATALENS_ANALYZE_MODE`:

- `inline` (the default): unchanged. The API computes and returns the analysis
  while the request waits. This is what the laptop, the Render deployment (no
  Redis) and the end-to-end CI run use, so no existing behaviour depends on the
  queue existing.
- `celery`: the upload is written to object storage under the anonymous owner and
  the job id, an `AnalysisJob` row is inserted (`queued`), and only then is the
  task published. The request answers **202** with `job_id` and a `Location`
  header. `GET /api/jobs/{id}` polls status, progress, stage, a user-safe error
  and — once completed — the full analysis payload.

Why a row and not the Celery result backend: the API and the worker are separate
processes, so the database is the only shared place a status can live; the result
backend also expires entries and carries no progress or stage to report. The
result itself is an object (URI + size + SHA-256 in `result_reference`), never a
column and never inside `config` — the same rule the share store follows.

Deliberate choices:
- **The task contains no analysis logic.** It claims the row, reads the stored
  upload, and calls `app.main._load_dataframe` / `_full_analyze_from_df` — the
  exact functions the inline path calls — so the two paths cannot drift apart.
- **A bad file is not retried.** The worker records the message the inline path
  would have returned as a 400 (status code included) and the job ends `failed`.
  Anything unexpected is recorded the same way *and* re-raised, so the queue logs
  a traceback while the polling client only ever sees a user-safe message.
- **`AnalysisJob.owner_id` is NOT NULL and auth is Phase 7**, so every queued job
  is owned by one `anonymous@datalens.local` account whose stored hash can never
  verify — no login can become it, and no schema change was needed.
- **Polling lives in the API client** (`frontend/src/api.js`: `analyzeFile`
  follows a 202 to completion and resolves with the analysis), so no component
  branches on the server's mode. `app/static` was rebuilt and committed with the
  source, as the project's build rule requires.
- docker compose sets the mode to `celery`; a deploy without a worker (Render)
  keeps the default and behaves exactly as before.

Verified: `tests/test_jobs.py` (25 tests) exercises the whole path with Celery
eager mode (no broker needed) — 202 + job id + `Location`, poll to `completed`,
result reference readable by SHA-256, the stored upload byte-identical to what
was posted, a rejected file surfacing the inline 400 message, a 404 for an
unknown id, one shared anonymous owner, inline still the default, the two
publish-failure cases, the stale-job sweep, retention, and the three reviews
below (a late message dropped after the sweep, a published job waiting behind a
busy queue not swept, finished objects pruned). Frontend suite: 453 passed,
including four tests for the 202/poll path. Full backend suite: 527 passed (532 after the dataset-row work).

##### Phase 4 review — a failed publish no longer strands a job
`enqueue_analysis` commits the upload and a `queued` row *before* publishing,
which is required (a worker can take the message instantly and must find both
already there). But when the publish failed — broker down, Redis refusing a
write, a dropped connection — the exception escaped as a 500 while the row
stayed `queued` and the upload stayed in storage. The client had no job id to
poll and no worker would ever claim the row, so every broker hiccup permanently
stranded a job and leaked its file.

A publish failure now:
- discards the row with a **conditional `DELETE ... WHERE status = 'queued'`**,
  removes the stored upload, and raises `QueueUnavailable`, which `/api/analyze`
  answers as **503** with `Retry-After: 5` and a user-safe message. Nothing was
  accepted, so the client can retry the same upload without creating a
  duplicate job. The broker's error text stays in the log.
- keeps the row and still answers **202** when a worker already claimed it
  (`processing`). A publish can report an error *after* the message reached the
  broker; deleting then would throw away work in progress, so the row is
  returned as accepted and the client polls it normally.
- deletes the row first and the object second. A worker that picks the message
  up in that window finds no row, `claim` raises `LookupError`, and the task
  drops without reading a file that is being removed.

##### Phase 4 review — a stranded job is swept, not left queued forever
No code can run in the window where an API process dies between committing the
job row and publishing it, and a worker killed with SIGKILL never writes
anything back. Both leave a row no process will ever touch again: `queued` with
no message in the broker, or `processing` with its worker gone. The client polls
forever and the upload is kept for a job that cannot run.

`jobs.sweep_stale_jobs()` is the recovery half:
- A `queued` job whose task never reached the broker is failed past
  **`DATALENS_STALE_QUEUED_MINUTES`** (default 60). Short is safe: no message
  exists, so nothing can run it — the API-crash and broker-refusal cases.
- A `queued` job that *was* published is failed only past
  **`DATALENS_STALE_PUBLISHED_QUEUED_HOURS`** (default 72). It is backlog, not a
  fault: see the busy-queue review below for the arithmetic.
- A `processing` job whose `started_at` is past
  **`DATALENS_STALE_PROCESSING_MINUTES`** (default 90) is failed. That is longer
  than `CELERY_TASK_TIME_LIMIT` (3600s), so a job still `processing` then cannot
  still be running.
- The row is failed with the same shape `fail()` writes (a user-safe message and
  `status_code: 504`, `completed_at`, `STAGES[FAILED]`), so polling returns a
  terminal state instead of `queued` forever.
- Each update is conditional — `UPDATE ... WHERE id = ? AND status = <the status
  just read>` — so a worker that claims the job during the sweep is not failed
  after the fact, and the upload is deleted only for a row this sweep actually
  failed. Deleting the object after the commit (and tolerating a missing object)
  makes overlapping sweeps harmless.
- It returns `{"failed": [ids], "uploads_removed": n}`; `jobs` logs the
  summary and the task just returns it.

It runs without a request via Celery beat: `app.worker` schedules
`app.tasks.sweep_stale_jobs` every **`DATALENS_JOB_SWEEP_SECONDS`** (default 300),
and docker compose starts a dedicated `beat` service (`--schedule=/tmp/...`
because the image runs as a non-root user with a read-only working directory).
Beat must be exactly one instance — a second one would enqueue duplicate sweeps
(which are harmless, but pointless). A deploy without beat keeps the old
behaviour; the API never runs the sweep itself, so a request cannot be slowed by
it.

**Which process reads which knob.** Beat only builds the schedule and enqueues
the task messages; the cutoffs and the retention window are read by the worker
as it executes them. So docker compose sets the two intervals
(`DATALENS_JOB_SWEEP_SECONDS`, `DATALENS_RETENTION_SWEEP_SECONDS`) on `beat` and
the four windows (`DATALENS_STALE_QUEUED_MINUTES`,
`DATALENS_STALE_PUBLISHED_QUEUED_HOURS`, `DATALENS_STALE_PROCESSING_MINUTES`,
`DATALENS_RETENTION_HOURS`) on `worker`. A window set only on `beat` is never
read — beat runs no task — so changing it there silently keeps the defaults.

Chosen messages: queued-unpublished → "This analysis never reached a worker…",
queued-published → "This analysis waited too long in the queue…", processing →
"The worker stopped responding while running this analysis…". All tell the user
the upload was not analysed and to upload again.

##### Phase 4 review — a busy queue is not a stranded queue
Two problems remained in the first sweep.

**A late message could resurrect a failed job.** `claim()` set `processing` on
whatever row it found, so a message that arrived after the sweep had failed a row
(a stale publish, a broker redelivery) restarted the job and read the upload the
sweep had deleted — turning a clean failure into a worker traceback and a
`processing` row again. Claim is now a conditional update on
`status = 'queued'`; any other status raises `LookupError`, which the task
already treats as "drop the message". That also stops a duplicate delivery from
re-running a completed analysis.

**The 60-minute queued cutoff could fail legitimate backlog.** This stack accepts
up to 100 jobs and runs them as resources allow; at two workers and a one-hour
task limit that is about **50 hours** of waiting, so a 60-minute age test would
fail healthy jobs and delete uploads for work still in the broker. The row alone
could not tell the difference — both cases are `queued` — so
`enqueue_analysis` now records `published: true` in the row's `config` once the
broker accepts the task. The sweep then applies:

| row | cutoff | why |
| --- | --- | --- |
| queued, never published | `DATALENS_STALE_QUEUED_MINUTES` (60m) | no message exists, nothing can run it |
| queued, published | `DATALENS_STALE_PUBLISHED_QUEUED_HOURS` (72h) | legitimate backlog; only a queue that stopped consuming reaches this |
| processing | `DATALENS_STALE_PROCESSING_MINUTES` (90m) | past the worker's 3600s hard limit it cannot still be running |

The marker is a second write because the row must exist *before* the publish. If
that write fails, the row looks unpublished and the short cutoff applies, so a
published job could be swept while waiting in that rare case; the alternative —
a short window for every queued row — loses accepted work routinely instead. The
claim guard makes the race harmless: a late message is dropped, never run
against a deleted upload.

Not swept: finished rows (retention owns them, below) — the stale sweep removes
only the upload of a row it failed, and a `failed` row keeps its
`error_info`/`config` for diagnosis. An API killed before the row commit leaves
no row at all, so there is nothing to sweep.

##### Phase 4 review — the two mechanisms, simplified
A pass over the sweep and the publish marker removed what was not carrying its
weight, without changing behaviour:
- the wrapper tasks no longer log what `jobs` already logs — every stale sweep
  and every prune was reported twice;
- the fake `queued_published` status key is a plain message constant, so the
  message table holds only real `JobStatus` values;
- the one-use `_published()` helper is the `PUBLISHED_CONFIG_KEY` constant that
  both the writer (`_mark_published`) and the reader (the sweep) use, so the key
  is spelled once;
- the two near-identical delete-and-tolerate loops are one `_delete_objects`
  helper shared by the sweep and retention.

The claim guard, the conditional updates and the publish marker stay: each one
closes a specific failure described above.

##### Phase 4 — retention for finished jobs
Every finished job kept its upload forever (the worker never removes it) and its
result under `results/...` forever, so storage grew with every analysis while
nothing would read those objects again. `jobs.prune_finished_jobs()` deletes
them once a job has been finished longer than **`DATALENS_RETENTION_HOURS`**
(default 24): the upload for completed, failed and cancelled rows, and the
result object for completed ones.

The row stays — it is the client's record and the poll's answer — and the same
write clears `config["upload_uri"]` and `result_reference`, so a later poll
cannot point at an object that is gone. Such a poll answers `completed` with
`result: null`, which `frontend/src/api.js` already reports as "finished, but its
result is no longer available"; a failed row keeps its `error_info`.

It is scheduled apart from the stale sweep — hourly by default
(`DATALENS_RETENTION_SWEEP_SECONDS`, read by beat; the window itself is read by
the worker, see above) because it scans finished rows, which
accumulate, while the sweep runs every five minutes over the small in-flight
set. Queued and processing rows are never touched; they still need their upload
and the sweep owns rows that stopped moving.

##### Phase 4 — every upload has a dataset row
`enqueue_analysis` stored the file and wrote only the job row, leaving `Dataset`
empty: the only record of an uploaded file was `config["upload_uri"]` buried in
a job, so nothing could list or own an upload.

The accepted upload now gets a `Dataset` row in the same commit as the job:
- `owner_id` (the same anonymous owner until Phase 7), `name` and
  `original_filename` (the filename the user sent), `file_format` (the
  lower-case extension — the worker, not this path, decides whether a format is
  supported, so an unsupported `.txt` is still recorded and fails its job
  later), `storage_uri` (the file the worker reads), `size_bytes`, and
  `metadata_["column_overrides"]`. `row_count`/`column_count` stay 0: the queue
  does not parse the file, and the worker does not report the shape back to this
  row yet.
- `AnalysisJob.dataset_id` points at it. Both rows go in one commit, so a queued
  job never names a dataset that does not exist.
- A publish the broker refuses deletes the dataset row with the job, before the
  file: nothing was accepted, and an upload with no job would be an orphan only
  retention could ever find.
- When the upload's file is deleted — by the stale sweep, or by retention after a
  finished job — the dataset's `deleted_at` is stamped in the same write.
  `storage_uri` stays (the column is NOT NULL) as the record of what was stored,
  so `deleted_at` is the signal that the file is gone.

The rows are readable over HTTP (`app/datasets.py`, metadata only — the storage
URI stays internal):
- `GET /api/datasets?limit=50` lists the live uploads newest first. A pruned
  row is left out, because its file is gone. `limit` is documented and bounded
  (1–200); out-of-range values are a 422 rather than a silent clamp.
- `GET /api/datasets/{dataset_id}` returns one row, including a pruned one, so
  an id the client already knows reports `deleted_at` instead of a misleading
  404. An id that names no row is a 404.

Until Phase 7 authentication all rows belong to the anonymous owner, so there is
no owner filter yet; the endpoints get one with real accounts. `row_count` and
`column_count` stay 0 for now: the queue does not parse the file and the worker
never reports the shape back.

Tests: `tests/test_jobs.py` covers the row's fields and file reference, the
unsupported-format upload, the refused publish, both deletion paths, the list
order and limit, fetch by id, and a pruned upload — **34 job tests**, full
backend suite **536 passed**. (Counts below include the compare/export work.)

Not in that phase, and picked up below: cancelling and retrying a job, and
moving `compare` / the exports onto job rows. Still open: an owner check on the
poll endpoint (job ids are uuid4 and unguessable, the same access model as share
tokens), and `analyze-combined` / `analyze-joined`, which still run inline even
in `celery` mode.

##### Datasets API review — state each rule once
`app/datasets.py` carried two things that were not earning their keep:
`dataset_state` fell back to `0` for columns that are NOT NULL and already
default to `0`, and `list_datasets` re-clamped `limit` although the endpoint's
`Query(ge=1, le=MAX_LIST_LIMIT)` already refuses out-of-range values with a 422.
The second was worse than redundant: it silently accepted a value the API
rejects, so one rule had two behaviours. Both are gone, and the list helper's
docstring now says the endpoint owns the bound. No response or query behaviour
changed.

##### Phase 4 — compare and every export run as jobs
`/api/compare` and the four export endpoints now follow `/api/analyze`: with
`DATALENS_ANALYZE_MODE=celery` they store their inputs, commit an
`AnalysisJob` row, publish it and answer **202** with a job id and `Location`;
in `inline` mode (the default) they answer exactly as before. The API client
polls to completion and resolves with the same value the inline path returns,
so no component branches on the server's mode.

- **Compare** stores both uploads as their own `Dataset` rows (listed and owned
  like any upload) and keeps both input URIs in `config["uploads"]`. Its poll
  returns the same `{result_a, result_b, diff}` object, and a file with no
  usable metric fails the job with the inline 400 message.
- **Cleaned CSV** stores the upload as a dataset, like an analysis.
- **PDF / HTML / code** store the client's analysis payload as a job input
  (under the `exports` namespace) because the payload is an analysis result,
  not a dataset, so it gets no `Dataset` row. `POST` with an empty `v2` is still
  a 400 before anything is queued.
- The rendering itself is shared, not copied: `_compare_sync`,
  `_cleaned_csv_export`, `_pdf_export`, `_html_export` and `_code_export` live
  in `app.main` and are called by both the endpoint and `run_compare` /
  `run_export` in `app.tasks`. That is the same reason `run_analysis` calls
  `_load_dataframe` / `_full_analyze_from_df`: the queued and inline paths
  cannot drift apart.
- **`GET /api/jobs/{id}/download`** streams a completed export's artifact. The
  poll names `download_url` and `content_type` instead of embedding a file; a
  cleaned CSV's `X-Clean-Summary` travels with the download, not the poll. An
  unknown id is 404, a non-export or unfinished job is 409, and a pruned
  artifact is 410 rather than "never existed".
- **Recovery covers the new shapes.** `jobs._job_inputs` reads either
  `config["uploads"]` (one or two inputs) or a legacy single `upload_uri`, so
  the stale sweep deletes *every* input of a stranded comparison, the dataset
  of each is marked `deleted_at`, and retention removes an export's payload and
  artifact together. A refused publish discards all of that job's datasets and
  files in one pass.

Verified: `tests/test_jobs.py` grew to **43 tests** — a queued comparison and
its two datasets, the inline failure message, a refused compare publish, the
cleaned CSV and each report export end-to-end (poll → download, content type,
sweep and retention of a multi-input job, unused export rows). Full backend
suite **545 passed**; frontend suite **453 passed**; `app/static` rebuilt from
the updated `frontend/src/api.js`.

##### Secrets — a validated master key and an encrypted store
Nothing in the repository was an API key: credentials came from the environment,
share revoke tokens and quota keys were stored only as SHA-256 hashes, and
`DATALENS_SECRET_KEY` was an unused `change-me-in-production` placeholder. The
remaining gap was that the placeholder was committed twice and nothing validated
it, so the first stored credential would have been sealed under a guessable key.

- `app/secrets.py` (new) reads `DATALENS_SECRET_KEY` on every call and refuses
  an empty, placeholder or too-short value: base64/hex must decode to at least
  32 bytes, or a passphrase must be at least 32 characters, and HKDF-SHA256
  derives the 32-byte AES key. Values are sealed with AES-256-GCM under a fresh
  12-byte nonce; the envelope is `v1.<base64url(nonce||ciphertext||tag)>`.
- `SecretEntry` (`secret_values`) stores only that envelope. The entry name is
  authenticated as associated data, so a ciphertext copied to another row does
  not open. A missing key, tampered value, wrong key or renamed row raises
  (`SecretKeyError` / `SecretFormatError` / `SecretDecryptionError`) instead of
  returning None or empty: an expired key must not look like an unset secret.
- `python -m app.secrets set NAME` reads the value from stdin (no echo on a TTY,
  never argv), and `list` / `delete` manage rows. No command prints a value.
- API startup validates the key only when it is set: a deployment that stores no
  secrets still boots, but a placeholder fails at boot instead of at the first
  write. `docker-compose.yml` now uses `${DATALENS_SECRET_KEY:?...}` for api and
  worker, so compose refuses to start without one, and `.env.example` explains
  how to generate it instead of shipping a placeholder.
- `cryptography>=42` added to `requirements.txt` (`requirements-dev.txt` already
  chains it).

Not done deliberately: changing the key makes existing rows unreadable (there is
no rotation/re-encrypt path yet), and the local-dev PostgreSQL password still
has a committed default because compose publishes it on 127.0.0.1 only.

A review pass over the module afterwards removed the two things that were not
carrying their weight, with no behaviour change: `is_sealed` had no caller, and
the `configured()` predicate existed only to be called once from
`validate_configured`, which now tests the variable itself. The three
key-format tests became one parametrized test, and the determinism test went:
every round trip already calls `master_key()` twice and would fail if the
derivation varied.

Verified: `tests/test_secrets.py` (37 tests: key rejection, nonce freshness,
tamper/wrong-key/context/name binding, store CRUD, ciphertext-only rows, table
creation). Full backend suite **592 passed**; the CLI was exercised end to end
(`migrate init` -> `set` from stdin -> `list` -> read back -> `delete`).

##### Phase 4 — cancelling and retrying a job
A queued job could not be stopped: its upload stayed until the stale sweep, its
poll had no terminal answer, and a failed job could only be re-uploaded from
scratch although its file was still stored.

- **`POST /api/jobs/{id}/cancel`** (200 with the poll payload) stops a `queued`
  or `processing` row. The conditional update is what makes the race safe: a
  worker that claims the row a moment earlier leaves it cancellable, one that
  finishes first leaves it terminal. The same write marks every dataset
  `deleted_at` — exactly what the sweep does, so no row promises a file that is
  gone — and the stored inputs are deleted afterwards. An unknown id is 404; a
  finished job is 409, so cancelling a completed job cannot delete the result
  the client came for.
- **The worker cannot resurrect a cancelled job.** `complete` and `fail` now
  update only a row that is still `processing`; when a result arrives for a row
  that is no longer processing, the object `complete` just stored is deleted
  instead of leaking. A message still in the broker for a cancelled job is
  dropped by `claim`, as for any row that is no longer queued. The API client
  already treats `cancelled` as terminal, so **no frontend change was needed**
  (and `app/static` was not rebuilt).
- **`POST /api/jobs/{id}/retry`** (202 + `Location`) queues a failed job again:
  the same row is reset (queued, progress 0, no error or result, `retry_count +`
  1) and published. One row, one owner, one upload — a copied row would name the
  same upload, and whichever row retention pruned first would delete the other's
  input. Only a failed job can be retried (409), and only while every input
  still exists (409 once retention or the sweep removed the file; a cancelled
  job lost its upload with it, so it is refused too).
- **A refused retry publish is undone.** The reset and the publish cannot share a
  transaction because the worker needs the committed row, so a broker error
  restores the previous `error_info`, `completed_at`, `retry_count` and config
  under a `WHERE status = queued` guard and answers the usual 503 with
  `Retry-After: 5`. If a worker already claimed the retry, the message did land
  and the row is left running.

Verified: `tests/test_jobs.py` grew to **53 tests** — cancelling a queued job
(its upload and dataset), a two-input job, a late message, a processing job
whose worker still tries to finish, a finished job, an unknown id, plus retry
success, a refused publish, an expired upload, and the wrong-state 404/409s.
Full backend suite **592 passed**.

##### Phase 4 review — the poll outlives the task, the job row outlives the poll
The API client gave up after **15 minutes** (`JOB_POLL_TIMEOUT_MS`) and threw "The job is taking longer than expected.
Please try again." A worker's hard limit is **3600 s** (`CELERY_TASK_TIME_LIMIT`) and an accepted job can wait behind
others until the published-queue cutoff (**72 h**), so the browser could report a failure for an analysis that was
still running — and the user never saw the result that arrived.

`frontend/src/api.js` now has no client-side deadline. `pollJob` keeps polling until the server reports a terminal
state: `completed`, `failed` (a worker error, or a stale row the sweep failed with its user-safe message and status
504), or `cancelled`. The row is the only authority on failure, which is what keeps a genuine task failure and a stale
job distinguishable from a poll that merely outlived the old window. The wait between polls backs off from the
server's `poll_after_seconds` hint to at most **30 s**, so a one-hour job is about 120 requests rather than 3,600.
Inline mode is untouched, and no API contract, response field or privacy rule changed.

Tests: `frontend/src/api.test.js` polls a job for 20 minutes at 30 s intervals and resolves with its real result
(full frontend suite **454 passed**); `tests/test_jobs.py` keeps a 16-minute-old `processing` row `processing` through
a sweep and a poll (54 job tests, full backend suite **626 passed**, 11 pre-existing pandas warnings). `app/static`
was rebuilt from the changed source.

Known limitation: without Celery beat, a job stranded before publish is never swept, so a client that no longer times
out will poll it indefinitely; beat (part of `docker-compose.yml`) is what turns that into a terminal 504.

##### Phase 4 review follow-up — a polling hiccup is not a failed job
`pollJob` treated any poll that did not produce a job row as a verdict: `fetch` rejecting (offline, DNS, a reset
connection), an HTTP 5xx from a proxy or a restarting API, and a body that was not the row (an HTML error page) all
threw out of the loop, so the UI reported the analysis as failed while its row was still `processing`. The gap
existed before, but removing the deadline made long waits ordinary rather than rare.

Those three are now retried on the same backoff: up to **5 consecutive** failures, after which the client stops with
"This job may still be running, but its status could not be checked. Reload the page to check again." A valid
`queued`/`processing` row resets the count. An ordinary 4xx is still answered at once from its `detail`, and a
terminal `failed`/`cancelled` row still ends the loop with the worker's message. There is still no client deadline,
and a polling problem is never converted into a server-side job failure.

The interval is also bounded from below now: the hint is used only when it is a positive finite number (missing,
zero, negative, string, `NaN`, `Infinity` → 1 s) and is clamped to **500 ms … 30 s**; growth stays ×1.5 with the 30 s
ceiling, so a `0` or malformed hint cannot become a tight loop.

Verified: `frontend/src/api.test.js` grew from 47 to **61 tests** under fake timers — a dropped connection, a 5xx and
an HTML body each recovering to a real result; five failures in a row producing the new message and stopping (the
request count stops growing); a good poll resetting the count; a `0` hint and `undefined` / `-5` / `0.001` / `"1"` /
`Infinity` / `NaN` hints each waiting at least 500 ms; the measured 10 s → 15 s → 22.5 s → 30 s schedule; and a 4xx
reported immediately. Full frontend suite **468 passed**. `app/static` was rebuilt with `npm run build:static`
(`index-_DJCsTjv.js`); no backend, API contract or lifecycle change.

##### F-1 follow-up — leaving the analyzing view stops the polling
`pollJob` polled until the server reported a terminal state, which is right, but nothing stopped it when the person
left the analyzing view: opening another session, going home (Escape or the logo) or closing the tab kept the browser
asking about a job nobody was looking at.

`pollJob(jobId, failureMessage, { signal })` now takes an `AbortSignal`. An already-aborted signal sends no request
at all; one that fires later cancels the request in flight (`fetch(url, { signal })`) and the wait before the next
poll (an interruptible `pollDelay` that always clears its timer). Both end in an `AbortError`, which is deliberately
not a polling failure: it never touches the five-failure counter, and the UI never shows the "may still be running"
message for it.

`frontend/src/components/AnalyzingView.jsx` (new) is the loading view, and it owns that lifecycle: its unmount is
"the view was left", and the callbacks are read through a ref so a re-render with new function identities cannot
abort anything. `App` keeps one `AbortController` per session in `analysisRuns`; the upload hands its signal to
`analyzeFile`, which reports the job id through `onJobQueued` as soon as the server accepts it (202), so a session
left mid-poll can be picked up again. Showing that session calls the new `resumeAnalysisJob(jobId, { signal })`, and
a live run is never doubled. Removing a loading session from the sidebar stops its run as well (`handleRemove`),
since that session has no view left and can never be shown again. Aborting stops only this browser's GETs — no
cancellation request is sent, the job keeps running, and its row stays the only authority on the outcome.

The upload POST itself is not abortable: the server may already have accepted it, and its response carries the job id
a resume needs. Combine, join and export requests are unchanged (they have no resume path); a queued
comparison, which is the one multi-file flow that gets a job id, was given the same path afterwards (next section).
Unchanged:
five consecutive transient failures, the reset on a readable row, immediate 4xx, terminal states, no client deadline,
×1.5 backoff, the 500 ms/30 s bounds, and the user-safe message.

Tested: `frontend/src/api.test.js` (61 → **66**) adds aborting during a request in flight (one poll, then nothing for
ten more minutes), aborting during a pending 30 s wait (no extra request, timer count back to 0), an already-aborted
signal (no job request, job id still reported), resuming the same job from its id, and a genuine five-failure run with
a signal attached still ending with the existing message. `AnalyzingView.test.jsx` (**6 tests**) covers the lifecycle:
unmount asks for polling to stop, a stored job id resumes, and a re-render with fresh callbacks neither aborts nor
restarts. `App.test.jsx` (15 → **18**) drives the real component: a 202 upload polls, Escape unmounts the view, the
request count stops growing, and the session is still "Analyzing…" rather than an error; removing a loading session
stops only its own requests; and switching between two loading sessions polls only the one on screen, then resumes
the stored job once on return. Full frontend suite **483 passed**. `app/static` was rebuilt
(`index-BU_6FA7k.js`); no backend, API contract or job-lifecycle change.

##### Queued comparisons take the same path (combine and join followed later)
Audited the other three multi-file flows against the same lifecycle. Only one of them is asynchronous:
`/api/compare` answers `202` in `celery` mode (`jobs.enqueue_compare`) and its job row is an ordinary analysis row
(`job_type="compare"`, not an export type), so `job_state` returns the whole compare payload under `result` — exactly
the `/api/jobs/{id}` contract `resumeAnalysisJob` already reads. `/api/analyze-combined` and `/api/analyze-joined`
never queue (`main.py`: no `202` branch, `_analyze_combined_sync` / `_analyze_joined_sync` run in the threadpool), so
they have no job id and nothing to stop: introducing a controller there would only add machinery for a request that
must finish anyway.

`compareFiles(fileA, fileB, { signal, onJobQueued })` now takes the same options as `analyzeFile`, reports the job id
as soon as the server accepts it, and hands the signal to `pollJob`. `App.handleCompare` therefore uses the existing
`trackAnalysis` / `rememberJob` pair instead of its own `.then/.catch`, so leaving the comparing view aborts only
this browser's GETs, removing the session stops its run, returning resumes the stored job through `resumeAnalysis`
(one run per session, guarded by `analysisRuns`), and an `AbortError` is never shown as a failed comparison. No new
controller map, no new API, no change to `pollJob` itself; the comparison's own failure and missing-result messages
are unchanged.

Tested: `api.test.js` (66 → **71**) — a queued comparison follows its job id to `/api/jobs/{id}` and returns its
result, reports the id before the first poll, sends no poll when the signal was already aborted, stops on a
mid-poll abort without the comparison failure message, still falls back to "The files could not be compared." for a
failed row with no message, and is resumed by `resumeAnalysisJob` like any other analysis. `App.test.jsx` (18 →
**21**) adds a queued-compare scenario: leaving the comparing view stops the requests and leaves the session
"Analyzing…", returning resumes the same job once (bounded request growth), and removing it while loading stops
polling. All three fail with the source change reverted (3 failed / 18 skipped). Full frontend suite **491 passed**;
no test for combine or join was added, because those calls never poll.

##### Combine and join run as jobs too (backend)
`enqueue_compare`'s body became `jobs.enqueue_multi(job_type, files)`, and `enqueue_compare`, `enqueue_combined` and
`enqueue_joined` are thin wrappers around it, so comparison behaviour could not drift. The helper stores one dataset
per input under the job's owner, keeps the first input in the single `dataset_id` column, lists every input in
`config["uploads"]` in request order, commits the job and datasets together, and publishes with the existing
`_publish` — a refused publish deletes every row and object, exactly as for compare. `_enqueue` maps
`analyze_combined` to `run_combined` and `analyze_joined` to `run_joined`; retrying a failed row republishes the same
job type with the inputs it still holds, and a missing input is the existing 409.

`run_combined` and `run_joined` copy the `run_compare` lifecycle: claim (a second message is dropped), read each
stored input, call the existing `_analyze_combined_sync` / `_analyze_joined_sync` so no analysis logic is
duplicated, then `jobs.complete` with the sanitised payload. An expected `HTTPException` is recorded through
`jobs.fail` with its status and message; anything else uses the generic user-safe message and re-raises for the
queue log. Both endpoints keep every guard on the request path (two-file minimum, `MAX_COMBINED_FILES`, the combined
total-byte cap, the joined exactly-two check and the per-file cap) and only then branch on `jobs.analyze_mode()`:
`celery` enqueues and returns the existing 202 envelope (`job_state` under `result` once completed), inline runs the
same function and returns the unchanged 200 payload. The analysis payload itself is unchanged, including
`source_files` for combine and `join_info` for join. A missing filename now falls back to `upload.csv`, fixing the
`Path(None)` failure the Phase A audit found in the combined path.

Tested: `tests/test_jobs.py` (43 → **69**) covers dispatch, dataset/owner/order per input, the unchanged compare
enqueue path, both completed payload contracts, a preserved 400 join message, the generic 500 path, duplicate
messages, publish-failure cleanup, cancel, retention, the stale sweep, retry (same type and inputs), the
missing-input conflict, and the filename fallback. Full backend suite **641 passed**. No frontend change.

**Production gate:** this does not make `celery` mode ready to switch on. F-2 (no cap on outstanding jobs) remains
open, F-4/F-7 are unchanged, and production Celery stays disabled pending approval. F-3 ownership isolation is
implemented later on this branch (see the F-3 section at the end of this file).

##### Combine and join keep their queued jobs in the browser (Phase C, complete)
`analyzeCombined(files, { signal, onJobQueued })` and `analyzeJoined(a, b, { signal, onJobQueued })` now behave like
`compareFiles`: an inline `200` returns the same payload as before, and a `202` reports the job id through
`onJobQueued` before the first poll, then reads `/api/jobs/{id}` through the existing `pollJob` with the caller's
signal. The combined and joined failure messages, missing-result messages and result payloads are unchanged, so one
frontend still serves both inline and `celery` modes.

`App.handleCombine` and `App.handleJoin` dropped their own `.then/.catch` for the shared lifecycle: `rememberJob`
stores the id on the session, and `trackAnalysis` adds the one controller per session to the existing `analysisRuns`
map. `AnalyzingView` already calls `stopAnalysisPolling` on unmount and `resumeAnalysis` when a stored id is shown
again, so leaving either view stops only this browser's GETs (the job keeps running), removing the session stops its
run, returning resumes the same job through `resumeAnalysisJob`, a second mount on a live run does nothing, and an
`AbortError` is never shown as a failed session. No cancellation request is sent to the backend, and no second
controller map, poller or lifecycle was added.

Tested: `frontend/src/api.test.js` (71 → **81**) and `frontend/src/App.test.jsx` (21 → **31**) cover, for both
flows, inline `200` with no poll, a `202` that reports the id before the first poll and follows it to the result,
an already-aborted signal (no poll, id still reported), a mid-poll abort without the flow's failure message, a
failed row keeping its existing message, leaving/returning/removing/repeated-resume, switching to another session,
and inline `200` still rendering its dashboard. Full frontend suite **511 passed**. `npm run build:static`
succeeded; `app/static/index.html` now points at `index-C-0O7LlE.js` (the old `index-BK3JH_Yk.js` is gone), the CSS
file is unchanged (`index-D10C31By.css`), and a second build was byte-identical under `sha256sum`.

Phase C is complete. Phase D is still a final documentation/build review; the static build and these notes are
already updated. Production `celery` rollout is still gated by F-2 and approval — F-3 ownership is implemented on
this branch (see below), and frontend support is not approval.

#### Next move
1. Phase 4 remainder: finished rows themselves are still never deleted; deleting
   old rows (not just their objects) is a later policy. Frontend combine/join now
   keep a queued job's id, stop polling when its view is left and resume it on
   return (Phase C, complete); Phase D remains a final docs/build wrap-up.
2. Auth (Phase 7) owns `User.password_hash`, should replace the anonymous
   session owner on datasets and jobs; F-3 now gives every queued session its
   own anonymous owner and owner-checks the dataset and job endpoints (see the
   F-3 section at the end of this file). Share links created without an account
   still have a null `owner_id`.
3. Secret store follow-ups: a key-rotation path that re-seals every row under a
   new key, and per-owner secret names once authentication gives a secret a user
   to belong to.
4. Remaining production gates: no cap on the number of outstanding jobs a
   client can create (F-2); a queued job's object is written before its row is
   committed (F-4); and `create_all` still cannot add a column to an existing
   table, so models need Alembic before the next schema change (F-7). F-3
   ownership isolation is implemented on this branch (see the F-3 section at the
   end of this file).

### Relevant files
- `app/secrets.py` (new): master-key validation and AES-256-GCM sealing, the
  `SecretEntry` store helpers, and the `python -m app.secrets` CLI.
- `app/models.py`: `SecretEntry` (`secret_values`), the ciphertext-only row.
- `app/main.py`: lifespan startup calls `secrets.validate_configured()`.
- `docker-compose.yml`, `.env.example`: the master key is required by compose and
  has no committed default.
- `app/body_limit.py`: the already-correct body cap ("not multipart"); the object
  of the "text/plain bypass" check — no change needed.
- `app/jobs.py` (new): the analysis-job lifecycle — the mode switch, storing the
  upload with the `Dataset` row that names it, inserting both rows, discarding a
  job (and dataset) the broker refused, recording a
  successful publish in the row's config, the worker-side claim/complete/fail
  helpers (`claim` accepts only a queued row; `complete`/`fail` only a
  `processing` one), `cancel_job` and `retry_job`, `sweep_stale_jobs` (fail
  abandoned rows and delete their uploads), `prune_finished_jobs` (delete a
  finished job's upload and result after retention), and the polling payload
  (including "completed but the result object is gone").
- `app/datasets.py` (new): the read side of those dataset rows — `list_datasets`
  (live rows, newest first, bounded limit) and `get_dataset` (one row, deleted or
  not), with `dataset_state` shaping the API response.
- `app/main.py`: also serves `GET /api/datasets`, `GET /api/datasets/{dataset_id}`
  (declared in `DatasetListResponse` / `DatasetStateResponse`), and
  `POST /api/jobs/{id}/cancel` / `POST /api/jobs/{id}/retry`.
- `app/tasks.py`: `run_analysis`, the thin task that claims a job and runs the
  inline functions against the stored upload; `sweep_stale_jobs` and
  `prune_finished_jobs`, the thin periodic wrappers around the matching `jobs`
  functions. No analysis logic lives here.
- `tests/test_jobs.py` (new): the queued contract and the job rows, using Celery
  eager mode so the suite needs no broker or worker container.
- `frontend/src/api.js`: `analyzeFile` follows a 202 to `/api/jobs/{id}` until
  the job completes, so the UI never branches on the execution mode.
- `app/main.py`: `_read_upload` already reads in chunks and raises as soon as a
  chunk takes the total past the cap, so an oversized upload is refused after at
  most one chunk past the limit. (The earlier "buffers the whole file first"
  note here was stale; corrected during the Phase 1 review. Starlette still
  spools the multipart body to disk before the endpoint runs, so the cap bounds
  RAM, not disk — real streaming belongs with the object-storage upload path.)
- `Dockerfile`, `docker-compose.yml`, `.dockerignore`, `.env.example`: Phase 2
  (committed `e9d80b5`), the Phase 2 review cleanup (trimmed Dockerfile comment,
  removed `frontend/Dockerfile`, removed worker static-volume), and the Phase 1
  review fixes (static dir served from the image, `celery[redis]`, durable
  broker, worker stop grace period).
- `app/database.py`: SQLAlchemy engine/session/base + `DATALENS_DB_URL` assembler
  + lazy engine + `session_scope` + `reset_engine` for tests (committed, Phase 3
  ready).
- `app/models.py`: User, Dataset, AnalysisJob, ShareLink + JobStatus/JobType and
  STAGES (committed `79ecdf3`).
- `app/storage.py`: local-disk + S3 object-storage interface (committed `79ecdf3`).
- `app/migrate.py`: Alembic-backed CLI (`upgrade`, `current`, `history`,
  `check`, `stamp`).
- Root `alembic.ini` and `migrations/`: Alembic config, environment and
  `versions/0001_baseline.py`; the old `app/alembic.ini` stub was removed in
  F-7 Stage 1.
- `app/worker.py`: the Celery app (broker/backend, timeouts, retry-on-startup),
  the beat schedule for the stale sweep and the retention pass, plus
  `health_check`. `app/tasks.py`
  holds the real `run_analysis` and `sweep_stale_jobs` tasks now, not the Phase 1
  placeholder.
- `requirements.txt`, `requirements-dev.txt`: new deps added (committed).
- `app/share_store.py`: the share endpoints' storage switch. Memory by default;
  `DATALENS_SHARE_STORE=database` persists `ShareLink` rows plus payload objects.
- `app/share_cache.py`: the in-memory backend `share_store` delegates to by
  default; still the source of the token/expiry/revoke format.
- `app/share_guard.py`: personal-data guard run before any share is stored.
- `tests/test_persistence.py`: database backend, migration runner and storage
  interface, against SQLite + a temporary `DATALENS_DATA_DIR`.
- `HANDOFF.md`: this file.

### Important context
- Workspace
  `/workspace/chats/fa7e4c05bc3af02e76b2284c`,
  branch `freebuff/fa7e4c05bc3af02e76b2284c`.
  HEAD is the synchronized F-3 branch (PR #7) after merging
  `origin/pr7-split/04-frontend-queued-jobs`; the five-PR stack is pushed to
  `origin` for review, with no PR merged and no deployment.
- `venv/` and `frontend/node_modules` are gitignored/lost on restore; rebuild
  with `python3 -m venv venv && venv/bin/pip install -q -r requirements-dev.txt`
  and frontend `npm ci`.
- Docker unavailable here: `docker compose build` fails with
  `permission denied ... docker.sock`. Compose correctness is verified by
  `docker compose config -q`, file structure, local Python imports and the
  existing tests, not by an actual `docker compose up`. CI's
  `Container image builds and runs (Docker)` job covers the build and an
  in-container smoke test on every push.
- Analysis execution: `DATALENS_ANALYZE_MODE` is `inline` by default (laptop,
  Render, the e2e CI run) and `celery` in docker compose. The queued path is
  tested with Celery eager mode, so `pytest` needs no broker.
- Uvicorn was started on 0.0.0.0:3000 during the body-cap reproduction and killed
  after; `.logs/server.pid` / `.logs/server.log` are untracked scratch.
- Exact live-curl evidence to keep:
  `dd if=/dev/zero bs=1M count=26 | curl -X POST http://127.0.0.1:3000/api/share
  -H "Content-Type: text/plain" --data-binary @- → 413` with body
  `"This request is over the 25 MB limit for request bodies..."`.

### Verified reproduction evidence (keep current)
- 26MB text/plain body → **413**, body
  `"This request is over the 25 MB limit for request bodies..."`.
- 30MB text/plain body → **413**.
- 30MB multipart upload → 400.
- `Content-Length: 100` lie on a streamed body → 400 from uvicorn.
- Post-merge full-suite check: **626 backend tests** pass (11 pre-existing
  pandas/`dateutil` warnings) and **454 frontend tests** pass;
  `tests/test_jobs.py` (54 tests) runs with Celery eager mode and
  `tests/test_persistence.py` (11 tests) against SQLite.

## F-3 ownership isolation (2026-12-15)

**Status:** implemented and committed on `freebuff/fa7e4c05bc3af02e76b2284c`
(PR #7), pushed for review. Not merged, not deployed, pending approval. Not a
production-readiness claim.

### Current behavior
- Queued mode (`DATALENS_ANALYZE_MODE=celery`) gives each browser an anonymous
  session cookie named `datalens_client` on its first queued write. The cookie
  is `HttpOnly`, `SameSite=Lax`, host-only and `Secure` on HTTPS. The token is
  never stored; `app/client_session.py` derives a UUID owner id from
  `sha256("datalens-anon:" + token)` and creates a `User` row with the exact
  `anon-<owner_id>@anonymous.invalid` email and the non-verifiable
  `!anonymous-session-no-login` password hash.
- `ensure_owner()` reuses an existing row only when both the exact anonymous
  email and the non-verifiable password hash match. Any other row with that id
  raises and fails closed.
- Server-side expiry uses `User.created_at` and
  `DATALENS_CLIENT_SESSION_HOURS` (default 24). Replaying an expired token does
  not restore access; a new queued write mints a new session and owner.
- `DATALENS_COOKIE_SECURE` is `auto` (default), `always` or `never`.
  `auto` trusts `X-Forwarded-Proto` only through the declared
  `DATALENS_TRUSTED_PROXIES` count (the outermost trusted proxy value, `-N`
  from the right). Invalid modes fall back to `auto`; invalid session hours
  fall back to 24.
- Owner checks cover `GET /api/datasets`, `GET /api/datasets/{dataset_id}`,
  `GET /api/jobs/{job_id}`, `GET /api/jobs/{job_id}/download`,
  `POST /api/jobs/{job_id}/cancel` and `POST /api/jobs/{job_id}/retry`.
  Missing, foreign, malformed or expired sessions get the same `404` as a
  real miss. Cancel and retry include the owner in the write predicate.
- Legacy rows under `anonymous@datalens.local` fail closed and stay
  inaccessible; they are not deleted.
- Inline mode stays stateless: no cookie, no owner row, no dataset or job row.
- `session_max_age()` was removed because it had no production caller; cookie
  lifetime comes from the remaining server-side expiry.

### Retention limits (defaults not changed)
- Session lifetime: 24 hours.
- Published queued-job window: 72 hours (`DATALENS_STALE_PUBLISHED_QUEUED_HOURS`).
- Finished-job object retention: 24 hours after completion
  (`DATALENS_RETENTION_HOURS`).

### Verified tests (2026-12-15)
- Focused `tests/test_ownership.py`: **82 passed**, 4 warnings.
- Full backend suite: **723 passed**, 29 existing pandas/`dateutil` warnings in
  222.38 s. The pre-review baseline was 718 passed; this review added five
  ownership tests.

### Remaining gates and limits
- F-2 (no cap on outstanding jobs), F-4 (object written before row commit) and
  F-7 (no Alembic migrations) remain open. Production Celery stays disabled.
- No server-side token revocation.
- Anonymous `User`, dataset and job rows are not pruned (Stage 4 not started).
- An orphan anonymous `User` row can remain if a queued publish fails after the
  owner row is written.
- CSRF protection relies on `SameSite=Lax`; no `Origin`/`Sec-Fetch-Site` check.

### Files
- `app/client_session.py` (new), `app/datasets.py`, `app/jobs.py`,
  `app/main.py`, `tests/test_ownership.py` (new), `tests/test_jobs.py`,
  `.env.example`, `README.md`, `HANDOFF.md`, `CHANGELOG.md`,
  `PROJECT_STATUS.md`, `DECISIONS.md`, `KNOWN_ISSUES.md`,
  `docs/F3_OWNERSHIP_SECURITY_PLAN.md`.

## F-7 Stage 1 — Alembic foundation (2026-12-19)

Implemented on branch `f7-stage1-alembic-foundation` (PR open, not merged;
Stage 2 not started):

- Config moved to the repo root: `alembic.ini`, `migrations/env.py`,
  `migrations/script.py.mako`, `migrations/versions/0001_baseline.py`. The old
  `app/alembic.ini` stub (broken black hook, missing script directory) was
  removed. The Docker image copies `migrations/` and `alembic.ini`.
- `migrations/env.py` reads the URL through `app.database.db_url()` and uses
  `Base.metadata`; no credential is stored in `alembic.ini`. SQLite
  batch mode is configured for future `ALTER` revisions, SQLite foreign keys
  are enabled on the migration connection, and the JSON/JSONB variant matches
  `app.models.JSON_VALUE`.
- `0001_baseline` creates the five existing tables explicitly (users,
  datasets, analysis_jobs, share_links, secret_values), preserving foreign
  keys, indexes, unique indexes, nullability, server defaults and delete
  actions. It does not add `client_sessions` or any legacy repair. Its
  downgrade drops all five tables and is for disposable databases only; the
  CLI never calls it.
- `python -m app.migrate` now provides `upgrade [revision]`, `current`,
  `history`, `check`, `stamp <revision>`. `upgrade` refuses an existing
  database with no `alembic_version` table. `stamp` compares tables, columns,
  types, nullability, defaults, primary keys, indexes (uniqueness, column
  order, direction, NULL ordering, collation, predicates and dialect options),
  CHECK constraints, unique rules (with dialect options) and foreign keys
  (constrained columns, referenced schema/table/columns, delete/update
  actions, match, deferrability and initial ordering) against
  `Base.metadata`; it fails closed for expression or uninspectable
  indexes/constraints and requires the head revision before writing anything.
  Compose's one-shot `migrate` service now runs `upgrade head`.
- Review fixes (2026-12-19): `stamp`/`check` now compare CHECK constraints
  and index semantics, reject unexpected indexes and unique constraints, and
  fail closed when an index or constraint cannot be inspected. `upgrade`,
  `current`, `check` and `stamp` create config and engine inside controlled
  error handling, redact passwords, return non-zero without Python tracebacks,
  and dispose created engines. Tests cover subprocess password-redaction
  failures and the missing drift cases; the legacy fixture is documented as a
  drift simulation, not an exact pre-`691d48f` schema.
- PostgreSQL reflection hardening (2026-12-21): index signatures use reflected
  `column_sorting` for ASC/DESC and NULLS FIRST/LAST, with identity checks for
  `.desc()`/`.asc()`. PostgreSQL index-column collations are read from
  `pg_catalog` (`indcollation`) and compared with each column's declared/
  default collation. Dialect options normalize nested dicts with sorted keys
  and PostgreSQL defaults (`postgresql_using="btree"`, empty
  `postgresql_include`, `postgresql_nulls_not_distinct=False`) while keeping
  non-default options. Unique constraints compare dialect options, and
  backing unique-constraint indexes do not cause duplicate-index failures.
  Foreign-key reflection is wrapped in fail-closed warning handling and
  compares constrained columns, referenced schema/table/columns, ondelete,
  onupdate, match, deferrable and initially; default schema values are
  normalized. Expression indexes and uninspectable details fail closed.
- Dedicated PostgreSQL 16 CI (2026-12-21): `.github/workflows/ci.yml` adds
  `migrations-postgres` with a `postgres:16` service, explicit health wait,
  `DATALENS_TEST_POSTGRES_REQUIRED=1`, JUnit verification (zero skips,
  failures and errors), and artifact upload. `tests/test_migrations_postgres.py`
  creates a disposable `datalens_test_<uuid>` database per test and drops only
  that database. The backend job excludes only that module and still runs the
  SQLite tests. Live CI on PostgreSQL 16.16 passed all 11 tests; the backend
  job passed 762 tests with 29 existing warnings; frontend, E2E and Docker
  passed.
- `create_all()` stays for the existing test fixtures. API, worker and Celery
  startup still do not run migrations; production Celery stays disabled.
- Existing-database findings: no database file or `DATALENS_DB_*` target was
  available in this workspace, so no real existing database was inspected or
  changed. Commit history shows pre-`691d48f` schemas lack
  `share_links.creator_key_hash`, `share_links.size_bytes`, the
  `ix_share_links_expires_at` index and `secret_values`; `users.is_active` existed
  before `691d48f`. Such a schema fails stamp verification and needs a separate
  repair decision later; it is not part of the baseline.

Verified tests (2026-12-21): live PostgreSQL 16.16
`tests/test_migrations_postgres.py` **11 passed**, JUnit `tests=11 failures=0
errors=0 skipped=0`; `tests/test_migrations.py` **39 passed**, 0 warnings;
backend CI job **762 passed**, 29 existing warnings (PostgreSQL-only module
excluded); frontend, E2E and Docker checks passed.

Remaining F-7 work: existing-database adoption/stamping, legacy drift repair
decision, deploy-time pre-check gating, and the first real schema change
(`client_sessions`) as separately approved Stage 2 work.

## F-7 Stage 2A — existing-database adoption and Compose startup (2026-12-21)

Implemented on branch `f7-stage2a-adoption-gate` (not merged; Stage 2B not
started):

- `app/migrate.py`: added `adopt <revision>` (with `stamp` kept as a
  compatibility alias). Adoption replays the migration chain up to the named
  revision into expected metadata, runs the full strict schema comparison
  against that revision, and stamps only on an exact match. It preserves all
  rows and objects and writes only `alembic_version`. The previous head-only
  stamp restriction is removed, so `0001_baseline` remains verifiable when a
  later revision exists. Unsupported replay operations fail closed.
- `upgrade head` still refuses existing unversioned databases by default. The
  opt-in `DATALENS_MIGRATE_ADOPT_REVISION` setting names a revision; when set,
  `upgrade` runs the same verified adoption before applying upgrades. Empty by
  default; it never bypasses verification and skips fresh/versioned databases.
- `docker-compose.yml`: the one-shot `migrate` service still runs
  `upgrade head`; it now passes `DATALENS_MIGRATE_ADOPT_REVISION` (default
  empty). Fresh volumes create the schema. Existing volumes need explicit
  adoption after a backup, either with
  `docker compose run --rm migrate python -m app.migrate adopt 0001_baseline`
  or the opt-in one-start setting. API, worker and beat still wait for migrate
  and never run migrations themselves.
- Historical compatibility: `79ecdf3` had `users.is_active` and lacked
  `secret_values`, `share_links.creator_key_hash`, `share_links.size_bytes`,
  `ix_share_links_expires_at` and `ix_share_links_creator_key_hash`;
  `691d48f` still lacked `secret_values`; `803e2e8` onward match the baseline
  only when live verification finds no differences. Drifted schemas are
  refused with exact differences and need a separate reviewed repair plan.
- Added `docs/DB_ADOPTION_AND_DEPLOY.md` and tests for fresh/opt-in Compose
  startup, explicit adoption, data preservation, drift refusal, historical
  legacy shapes, later revisions, repeated adoption and password redaction
  on SQLite and PostgreSQL 16. No new schema revision, `client_sessions`,
  repair migration, production database change, Render change or Celery
  enablement.

## F-7 Stage 2A — read-only schema verify command (2026-12-25)

Implemented on branch `f7-stage2a-adoption-gate` (PR #14, not merged; Stage 2B
not started):

- `app/migrate.py`: added `verify <revision>`. It reuses the existing
  named-revision replay and strict `schema_differences` comparison from
  adoption, so it compares against the requested revision's schema rather
  than always the latest models. Invalid or unreplayable revisions and
  inspection errors fail closed with non-zero exit codes and redacted
  passwords.
- Strict read-only path: SQLite uses URI `mode=ro` plus `PRAGMA query_only=ON`
  on every connection; PostgreSQL uses `default_transaction_read_only=on`.
  Verify confirms read-only state before comparing and fails closed if it
  cannot. It never calls `stamp`, `upgrade`, `downgrade` or repair, never
  writes `alembic_version`, and never creates, drops or changes schema
  objects or application data.
- Tests cover SQLite and live PostgreSQL 16: exact baseline match, missing and
  unexpected tables/columns, index direction/collation/predicate drift,
  CHECK/unique/foreign-key constraint drift, invalid and unreplayable
  revisions, password redaction, read-only enforcement and fail-closed
  checks, existing data and `alembic_version` preservation, and named-revision
  comparison when later revisions exist.
- `.github/workflows/ci.yml`: PostgreSQL 16 job inventory now requires 25
  tests and at least 9 verify tests, with zero skips/failures/errors.
- Updated CLI documentation and examples in `README.md`,
  `docs/DB_ADOPTION_AND_DEPLOY.md` and `docs/LEGACY_DB_REPAIR_PLANS.md`, plus
  `DECISIONS.md` (ADR-005) and `KNOWN_ISSUES.md`. No repair migration or SQL
  execution, no adoption safety or Compose default change, no production
  database connection, no Stage 2B, no `client_sessions`, no retention
  change, no production Celery enablement and no Render change.

**Tests.** `tests/test_migrations.py`: 66 passed locally (12 new verify tests).
PostgreSQL 16 CI job: 25 passed; JUnit `tests=25 verify_tests=9 failures=0
errors=0 skipped=0`. Backend CI job: 789 passed, 29 warnings (excludes
PostgreSQL-only module). Frontend, E2E and Docker CI checks passed.

**Files:** `app/migrate.py`, `tests/test_migrations.py`,
`tests/test_migrations_postgres.py`, `.github/workflows/ci.yml`, `README.md`,
`docs/DB_ADOPTION_AND_DEPLOY.md`, `docs/LEGACY_DB_REPAIR_PLANS.md`,
`DECISIONS.md`, `KNOWN_ISSUES.md`, `PROJECT_STATUS.md`, `HANDOFF.md`,
`CHANGELOG.md`.

## F-7 Stage 2A — legacy database read-only verification checklist (2026-12-25)

- Added `docs/LEGACY_DB_READ_ONLY_VERIFICATION.md`, an operator-run checklist
  for `python -m app.migrate verify 0001_baseline`. It covers target
  confirmation without credentials, verified backup, engine/version record,
  read-only verify run, exact output and exit-code capture, classification
  (matching, known legacy drift, unexpected drift), evidence for a separate
  repair review and confirmation that nothing was stamped or changed.
- Includes SQLite and PostgreSQL examples, safe SQLite file identification and
  checks, and PostgreSQL password handling without shell history or log
  exposure. It explicitly forbids `adopt`, `stamp`, `upgrade`, repair SQL and
  destructive commands inside the checklist.
- Linked from `README.md` and `docs/DB_ADOPTION_AND_DEPLOY.md`. Documentation
  only: no application, migration, test, Compose or CI change, no database
  connection or change, no repair SQL or migration, no Stage 2B and no PR #14
  merge.
- Documentation commit `a7650a7` CI run `51746971881` passed all 5 jobs.

**Files:** `docs/LEGACY_DB_READ_ONLY_VERIFICATION.md`, `README.md`,
`docs/DB_ADOPTION_AND_DEPLOY.md`, `PROJECT_STATUS.md`, `HANDOFF.md`,
`CHANGELOG.md`.

## Security and availability audit priorities (2026-12-25)

Branch `fix/audit-priority-security`. It started from `develop`
`a2b774fe347aeea63e1bce2eeffd6bc02e54fa6c` while PR #14 was open. PR #14 merged
during the work, so `develop` `89610d3` (the PR #14 merge) was merged into the
feature branch without rebasing or force-pushing. PR #15 is open for review.
Existing recovery artifacts were preserved byte-for-byte.

- **Compute rate limits.** One `TieredSlidingWindowLimiter` (per client plus
  global) covers `/api/analyze`, `/api/compare`, `/api/analyze-combined`,
  `/api/analyze-joined`, `/api/export/cleaned-csv`, `/api/export/pdf`,
  `/api/export/html`, `/api/export/code`, `/api/filtered-reports` and
  `/api/hypothesis-test`. It runs in `ComputeRateLimitMiddleware`, outside
  `BodySizeLimitMiddleware`, so an over-budget request is answered `429` with
  `Retry-After` and `Cache-Control: no-store` without the body being read.
  Defaults: 30 per client, 120 global, per 60 seconds
  (`DATALENS_COMPUTE_CLIENT_LIMIT`, `DATALENS_COMPUTE_GLOBAL_LIMIT`,
  `DATALENS_COMPUTE_RATE_WINDOW_SECONDS`). Client identity uses the existing
  trusted-proxy-aware `client_key_from_scope`: `X-Forwarded-For` is ignored
  unless `DATALENS_TRUSTED_PROXIES` is positive, and then the right-side value
  appended by the trusted proxy is used. The client table is bounded by
  `MAX_TRACKED_CLIENTS`. The limiter is in memory per process; multiple workers
  each keep separate per-client and global budgets. It is not distributed.
- **F-4 ordering.** `app/jobs.py` commits the admission check, dataset rows and
  job row first, writes objects next, and publishes the task last for single,
  multi-input, cleaned-CSV and report export jobs. `app/storage.py` has
  `object_uri_for`/`write_object` so a report row can name its URI before the
  object exists. A storage or publish failure removes the rows, any written
  objects and a newly created owner row.
- **F-2 admission cap.** Queued and processing jobs are counted globally
  (default 100) and per owner (default 10), configurable with
  `DATALENS_MAX_OUTSTANDING_JOBS_GLOBAL` and
  `DATALENS_MAX_OUTSTANDING_JOBS_PER_OWNER`. Retries take a slot too. The
  admission check and insert/reset share one transaction guarded by
  `pg_advisory_xact_lock` on PostgreSQL (SQLite uses a process lock plus
  `BEGIN IMMEDIATE`). Over-cap writes answer `429` with `Retry-After` and leave
  no job row, dataset row, object, cookie or new owner row. The owner row is
  created in the admission transaction via `client_session.ensure_owner_in_session`
  instead of before the enqueue.
- **Combined upload memory.** `/api/analyze-combined` checks file count before
  reading and uses `_read_combined_uploads` to enforce the per-file cap and the
  cumulative cap while streaming. Each read asks only for the bytes left before
  a cap plus one, so an oversized combined request stops part-way. Existing
  single-upload behavior and response contracts are preserved (the cumulative
  message no longer prints an exact total because the true total is not read).
- **CI.** The PostgreSQL 16 job runs `tests/test_migrations_postgres.py` and
  `tests/test_jobs_postgres.py`; its inventory check still requires 25+ total
  tests and 9+ verify tests. The SQLite backend job ignores both PostgreSQL-only
  modules.
- **Tests on the merged tree.** Full backend suite: **842 passed**, 29 existing
  warnings (excluding both PostgreSQL-only modules). Local PostgreSQL 16.2:
  **29 passed** (`tests/test_migrations_postgres.py` 25,
  `tests/test_jobs_postgres.py` 4) using a disposable database per test. The
  four job tests cover global admission, per-owner admission, fresh uploads
  racing retries, and retry refusal over the cap. Focused compute rate-limit,
  job-admission and combined-upload suites also passed. Frontend, E2E and Docker
  checks were not run because no frontend, deploy or container files changed
  (only CI workflow config).
- **Unchanged.** No production database was contacted, no Render or live
  service was called, Celery was not enabled, and `render.yaml`, deployment
  settings, secrets, retention defaults and Stage 2B/`client_sessions` were not
  changed.

Remaining risks: the rate limiter is per process and resets on restart; the
admission cap is a short `Retry-After` refusal, not a completion-time estimate;
and a local database holds no rate-limit state shared with other workers.

## Phase 2 — Distributed shared rate limiting (2026-12-26)

Branch `feat/distributed-rate-limiting` from `develop` `1df81fa`. The PR #15
in-memory limiter is preserved as the default `memory` backend. No production
Redis was added or contacted, and Render, production secrets, databases and
deployment settings were not changed.

- **Shared backend.** `app/rate_limit.py` adds `RedisSlidingWindowLimiter` for
  share create/read and `RedisTieredSlidingWindowLimiter` for compute per-client
  plus global budgets. Each check runs one Lua script atomically: prune expired
  sorted-set members using Redis `TIME`, check the client and global limits,
  record the request only if both allow it, update the bounded client index and
  refresh TTLs. Refused requests record nothing. Keys for one limiter share a
  hash tag under `DATALENS_RATE_LIMIT_KEY_PREFIX`; `reset()` deletes only that
  namespace and never runs `FLUSHDB`.
- **Configuration.** `DATALENS_RATE_LIMIT_BACKEND=memory` (default) or `redis`;
  `DATALENS_RATE_LIMIT_REDIS_URL` is required for Redis and accepts `redis://`,
  `rediss://` and `unix://`; `DATALENS_RATE_LIMIT_KEY_PREFIX` (default
  `datalens:ratelimit`); `DATALENS_RATE_LIMIT_MAX_CLIENTS` (default 10000);
  `DATALENS_RATE_LIMIT_REDIS_TIMEOUT_SECONDS` (0.5),
  `DATALENS_RATE_LIMIT_REDIS_RETRY_SECONDS` (1.0) and
  `DATALENS_RATE_LIMIT_UNAVAILABLE_RETRY_AFTER_SECONDS` (5). Existing share and
  compute budgets/window settings and trusted-proxy handling are unchanged.
  Invalid backend, missing or malformed URL, bad prefix or bad Redis timing
  raises `RateLimitConfigurationError` at startup. Error messages name the
  setting and never print its value or credentials.
- **Failure policy.** Redis unavailable, timed out, returning an invalid reply
  or failing script execution causes `RateLimitUnavailable`; middleware returns
  `503` with `Retry-After` and `Cache-Control: no-store` before reading the body,
  and the sync share-read handler returns the same `503`. The detail is the
  generic `UNAVAILABLE_DETAIL`, with no host, port, URL, credential or exception
  text. There is no memory fallback and no unlimited mode. A per-process circuit
  breaker stays open for the retry delay after a failure, then probes Redis
  again automatically. `app/main.py` uses async limiter checks in middleware and
  closes Redis clients on lifespan shutdown.
- **Deployment/config files.** `requirements.txt` lists `redis>=5.0` explicitly.
  `.env.example` defaults to memory and documents every Redis setting. Local
  `docker-compose.yml` defaults the API to Redis database 2 (Celery broker is 0,
  result backend is 1); setting `DATALENS_RATE_LIMIT_BACKEND=memory` restores
  the local single-process baseline. `render.yaml` is untouched, so Render keeps
  the memory backend until an approved production Redis service and settings
  change exist. The SQLite backend CI job adds a Redis 7 service and sets
  `DATALENS_TEST_REDIS_URL=redis://localhost:6379/15` and
  `DATALENS_TEST_REDIS_REQUIRED=1`; the PostgreSQL CI job is unchanged.
- **Evidence.** Local Redis 7.2.5 on loopback. New
  `tests/test_distributed_rate_limit.py` has 28 real-Redis tests: shared
  per-client and global counters across limiter instances, concurrent atomic
  increments, window reset and TTL expiry, bounded client index, trusted-proxy
  handling, share limiter/middleware/read path, fail-closed 503 with hidden
  details, timeout via real `CLIENT PAUSE` and automatic recovery, invalid and
  missing configuration (including subprocess import failure without secret
  leakage), and two real uvicorn API processes sharing one Redis. Focused
  distributed plus existing share/compute rate-limit suites: **85 passed**.
  Full backend suite with real Redis: **870 passed**, 29 existing warnings.
  PostgreSQL job tests were not affected and were not rerun. Frontend and E2E
  were not run (no frontend code changed). Docker/Compose CLI validation was not
  run because Docker is not available in this workspace; `docker-compose.yml`,
  `.github/workflows/ci.yml` and `render.yaml` parsed successfully with PyYAML.
- **Files:** `app/rate_limit.py`, `app/main.py`, `requirements.txt`,
  `docker-compose.yml`, `.env.example`, `.github/workflows/ci.yml`,
  `tests/test_distributed_rate_limit.py` (new), `README.md`,
  `PROJECT_STATUS.md`, `KNOWN_ISSUES.md`, `DECISIONS.md`, `HANDOFF.md`,
  `CHANGELOG.md`.

Remaining limits: memory stays the default when Redis is not configured; Redis
backend makes protected endpoints depend on Redis availability (fail-closed
503); a single Redis endpoint is used with no Sentinel/cluster or persistence
change, so Redis restart/data loss resets sliding windows; enabling Redis in
production needs approval for a Redis service and deployment setting change.

### PR #16 follow-up — atomic Redis limiter initialization (2026-12-26)

- **Root cause.** `_ensure_clients` assigned `_sync_client` and `_async_client`
  before Lua script registration and the Redis error tuple were complete. A
  concurrent caller that read the fast path could observe missing scripts or an
  empty error tuple, and a failure during registration could leave partial
  clients published.
- **Fix.** Construct and validate both Redis clients, both script registrations
  and the error types privately, then publish one immutable `_RedisClientState`
  under `_state_lock`. A failed build closes any created clients and leaves
  `_clients_state` unset, so the next call retries cleanly. Read-only properties
  keep the old private attribute names for introspection without exposing
  partial state. Close/aclose clear the whole state together.
- **Tests.** Added real-Redis deterministic cold-start tests in
  `tests/test_distributed_rate_limit.py`: concurrent sync and async callers use
  barriers/events to contend during script registration; no caller proceeds until
  both scripts are registered and complete state is published; initialization is
  counted once; failed initialization closes partial clients and a retry works.
  Focused rate-limit suites: **85 passed** (28 distributed + 57 existing). Full
  backend suite: **870 passed**, 29 existing warnings. No Render, production,
  Celery or retention changes.

## Phase 3 — Rate-limit observability and operational monitoring (2026-12-26)

Branch `feat/rate-limit-observability` stacked on `feat/distributed-rate-limiting`
(head `12f1e84`, which already contains latest `develop` `1df81fa`). The new PR
targets `develop` and is not merged. No Render configuration, production Redis,
secrets, databases, Celery, retention or rate-limit thresholds were changed.

- **Metrics.** `app/rate_limit.py` adds `RateLimitMetrics` (thread-safe,
  in-process, fixed low-cardinality labels). Metrics: `rate_limit_requests_total`
  (`backend`, `limiter`, `outcome` `allowed|rejected_429|rejected_503`),
  `rate_limit_redis_command_latency_seconds` (`backend`, `limiter`),
  `rate_limit_redis_failures_total` (`category`, `operation`),
  `rate_limit_redis_initialization_failures_total` (`category`),
  `rate_limit_circuit_breaker_transitions_total` (`transition`
  `open|retry|recovery`) and `rate_limit_client_index_exhausted_total`. Request
  outcomes are counted in the limiter `check`/`acheck` paths; Redis 503s are
  counted where the middleware and share-read handler map `RateLimitUnavailable`.
  The Lua scripts now return a third reason code (budget vs client-index full)
  without changing the two-element wait behavior or client response.
- **Logging.** Logger `app.rate_limit` emits structured `key=value` lines with
  fixed fields only: `event`, `backend`, `limiter`, safe `error_category`,
  `reason`, `operation`, `transition`. Events: `request_rejected` (429),
  `request_unavailable` (503), `redis_failure`, `redis_initialization_failed`,
  `client_index_exhausted`, `circuit_breaker_transition`. Successful requests are
  not logged. No IP, client key, cookie, authorization header, body, path, Redis
  URL, credential or exception message is logged.
- **Health.** `GET /api/health` is unchanged liveness (`status`, `max_file_mb`)
  and never touches Redis. New `GET /api/health/ready` reports backend, Redis
  reachability, circuit breaker state, safe error category and operational flag;
  `200` for memory or healthy Redis, `503` when Redis is unreachable or the
  circuit is open. It uses a read-only `PING` with no script, no budget spend and
  no circuit mutation. New `GET /api/health/metrics` returns `metrics_snapshot()`.
  Health routes are GET and do not consume rate-limit budgets. A half-open
  circuit whose cooldown elapsed reports ready when the ping succeeds, so a
  readiness probe cannot block the recovery traffic it depends on.
- **Tests.** New `tests/test_rate_limit_observability.py`: 12 tests (memory and
  real Redis) for allowed/429/503 metrics, Redis latency, connection/timeout/
  script failure categories, circuit open/retry/recovery, real `CLIENT PAUSE`
  recovery, initialization failure retry, client-index exhaustion, bounded
  cardinality, log/diagnostic secrecy, and readiness during outages. Focused
  suite (observability + distributed + share/compute rate limit): **97 passed**.
  Full backend suite with local Redis 7.2.5: **882 passed**, 29 existing
  warnings (PostgreSQL-only modules excluded and not rerun). `tests/conftest.py`
  resets in-process metrics between tests. Frontend/E2E/Docker not run (no
  frontend, deploy or container changes; Render untouched).
- **Files:** `app/rate_limit.py`, `app/main.py`,
  `tests/test_rate_limit_observability.py` (new), `tests/conftest.py`,
  `README.md`, `PROJECT_STATUS.md`, `KNOWN_ISSUES.md`, `DECISIONS.md`,
  `HANDOFF.md`, `CHANGELOG.md`.

Remaining limits: metrics and logs are per process and reset on restart; no
Prometheus scraping or cross-worker aggregation; production Render keeps the
memory backend until a production Redis service is approved; enabling Redis in
production or adding a monitoring stack needs separate approval.

## Phase 4 — Operational safety for rate limiting (2026-12-26)

Branch `feat/rate-limit-operational-safety` from `develop` `924ff8f` (after
PR #16 and PR #17 merged). No Render, production Redis, secret, database,
Celery, retention or rate-limit threshold change was made.

- **Metrics endpoint access.** `GET /api/health/metrics` requires
  `Authorization: Bearer <token>` using `DATALENS_METRICS_TOKEN` (32 to 512
  visible ASCII characters, no spaces; store it in the deployment secret store).
  The token is validated at startup, not stored in `RateLimitConfig`, never
  logged, and compared with `hmac.compare_digest`. Unset or invalid token gives
  `503`; missing, malformed, or wrong authorization gives `401` with
  `WWW-Authenticate: Bearer`; authorized calls get `200` and
  `Cache-Control: no-store`. `/api/health` and `/api/health/ready` remain public
  and budget-free. Metrics access is read-only and does not create Redis keys or
  mutate circuit state.
- **Configuration validation.** `app/rate_limit.py` validates backend, Redis URL
  shape when present, key prefix, maximum clients, Redis timeout/retry settings,
  Retry-After, share/compute windows and thresholds, trusted proxies, and the
  metrics token. Bad values raise `RateLimitConfigurationError` at startup and
  errors name the setting without printing values, URLs, or secrets. Windows
  require at least 1 second; counts and capacities are positive integers;
  trusted proxies is a non-negative integer. The default `memory` backend is
  unchanged. A valid Redis URL with `memory` stays accepted because local
  Compose keeps it available for an opt-out; a malformed URL is rejected.
  Redis runtime fail-closed behavior is unchanged.
- **Alerts and runbook.** `docs/RATE_LIMIT_OPERATIONS_RUNBOOK.md` documents six
  vendor-neutral alerts (sustained 503, circuit open/failure to recover, Redis
  init failures, Redis command latency, client-index exhaustion, Redis
  connection failures) with thresholds, windows, recovery, causes,
  investigation, safe mitigation, and owner placeholder
  `RATE_LIMIT_OPERATIONS_OWNER_TBD`. Instrumentation is implemented; alert rules
  are documented; **no alert delivery, provider, or destination is configured**.
  A real collector, token secret, named owner and production Redis approval are
  still needed before alerting can be called operational.
- **Files:** `app/rate_limit.py`, `app/main.py`,
  `tests/test_rate_limit_operational_safety.py` (new), `tests/conftest.py`,
  `tests/test_rate_limit_observability.py`, `.env.example`, `README.md`,
  `PROJECT_STATUS.md`, `KNOWN_ISSUES.md`, `DECISIONS.md`,
  `docs/RATE_LIMIT_OPERATIONS_RUNBOOK.md` (new), `HANDOFF.md`, `CHANGELOG.md`.
- **Evidence.** New operational-safety tests: 61 passed. Focused suites (new +
  observability + distributed + share/compute): **158 passed** with real Redis
  7.2.5 on loopback. Full backend suite: **943 passed**, 29 existing warnings
  (PostgreSQL-only modules excluded and not rerun).

Remaining limits: metrics remain per process with no collector or history; the
metrics token is a single shared operator token with no per-user identity or
audit; alert rules are not loaded into any provider and no alerts are delivered;
production Redis and its secrets are still unapproved and unconfigured.

## Phase 5 — Load testing, concurrency and Redis failure drills (2026-12-29)

Branch `feat/rate-limit-load-resilience` from `develop` `45d5e07` (PR #16, #17
and #18 merged). No Render, production Redis, secret, database, Celery,
retention, deployment or rate-limit threshold change was made.

- **New tools:** `scripts/load_harness.py` (loopback Redis/API process helpers,
  synthetic payloads, proc/Redis metrics), `scripts/rate_limit_load_test.py`
  (scenarios: normal, spike, sustained, distinct_clients, multi_worker,
  multi_worker_global, boundary, same_client, mixed_share_compute; JSON report),
  and `scripts/rate_limit_failure_drills.py` (drills A-G and three recovery
  cycles, JSON report). Neither script is collected by pytest.
- **New CI subset:** `tests/test_rate_limit_load_resilience.py` (5 deterministic
  tests, ~25 s) runs in the existing backend CI job against its Redis 7 service:
  concurrent shared per-client and global budgets across two API processes, API
  process restart with Redis kept up, counter expiry/recovery, and fail-closed
  startup with unreachable Redis. Load and drill scripts stay out of CI.
- **Bug fixed:** `GET /api/share/{token}` rate-limit `429` was missing
  `Cache-Control: no-store`. Fixed in `app/main.py` `_enforce_rate_limit`;
  regression assertions added in `tests/test_rate_limit.py` and
  `tests/test_distributed_rate_limit.py`. Found by the mixed load scenario.
- **Measured local baseline:** on the 2-vCPU sandbox VM (Python 3.12.3, Redis
  7.2.5, load generator in the same VM), one API process gave ~147-170 req/s on
  the small synthetic compute endpoint at 8-16 workers (~1.3-1.4 CPU cores,
  ~399-469 MB RSS per process). Spike rejections reached ~1,227 req/s. Redis
  server-side script time was 20.6-50.8 microseconds/call, no latency event
  above 1 ms. These are local figures, not production capacity claims.
- **Drills:** all 8 passed (233 checks). Fail-closed `503` with `Retry-After`
  and `Cache-Control: no-store` and generic bodies for Redis down before/after
  startup, pause/timeout and ACL-denied script commands; automatic recovery;
  empty restart resets counters; client-index cap returns `429` with bounded
  keys; three recovery cycles kept `connected_clients` at 5 and 3 keys, with
  one circuit-open transition and one Redis failure per outage.
- **Evidence:** new module 5 passed; full backend suite with real Redis 7.2.5:
  **948 passed**, 29 existing warnings (PostgreSQL-only modules excluded and
  not rerun). All 9 load scenarios and all drills passed locally.
- **Docs:** `docs/RATE_LIMIT_LOAD_AND_FAILURE_TESTS.md` (new) has commands,
  baseline tables, drill evidence, CI evaluation and limitations; README,
  PROJECT_STATUS, KNOWN_ISSUES, DECISIONS (ADR-009) and CHANGELOG updated.

Remaining limits: local measurements only; no production Redis, Render or
alerting changes; single Redis endpoint without Sentinel/Cluster/persistence;
metrics per process; CI excludes timing-based loads and destructive drills.

## Phase 7 — Storage, database and job-lifecycle hardening (2027-01-01)

Branch `feat/phase7-storage-db-job-hardening` from latest `develop`
`ad62400c8deba7fbec3db3d934ed8e21d4729f8c`. PRs #16-#19 remain merged. The
historical baseline backend CI failure was reproduced as passing locally (all
SQLite and real-Redis suites pass); CI on the new PR is the final check.

- **H-6:** `app/storage.py` validates the URL/endpoint and fails fast in API,
  worker, migration CLI and Alembic entry points. No silent local fallback for
  non-empty invalid configuration. Errors never include URLs or credentials.
  Tests: `tests/test_storage_configuration.py` (unset/empty/valid/malformed/
  unsupported/bucket/prefix/endpoint, API/worker/migration startup, backend
  consistency). Real S3 integration was not run; no provider bucket was used.
- **H-5:** `app/database.py` adds validated PostgreSQL connect/pool/server
  timeouts while preserving SQLite options. `app/main.py` readiness now checks
  only required dependencies per mode: inline+memory needs none; database
  share store needs PostgreSQL+storage; celery needs PostgreSQL+storage+broker;
  Redis limiter is required only when selected. Liveness stays dependency-free.
  Tests: `tests/test_database_readiness.py` plus real PostgreSQL checks in
  `tests/test_jobs_postgres.py` (CI).
- **M-1:** `app/jobs.py` stores `attempt_queued_at` in job config, resets it
  transactionally on retry, preserves `created_at`, and uses it for queued
  stale age (published and unpublished cutoffs unchanged). Legacy rows fall
  back to `created_at`. Tests in `tests/test_jobs.py` and
  `tests/test_jobs_postgres.py` cover fresh retry survival, genuinely stale
  retry sweep, repeated retries, unpublished retry, legacy fallback and normal
  cleanup.
- **Docs:** `.env.example`, README, PROJECT_STATUS, KNOWN_ISSUES, HANDOFF,
  CHANGELOG updated. Remaining Phase 6 findings remain open; this is not a
  production-readiness claim.

Remaining limits: no automated backup/restore, Render topology change, durable
retention/outbox work, queue redesign, accounts, share-quota or upload memory
work, frontend changes, migration concurrency lock or deployment change. Real
S3/S3-compatible provider store/read/delete remains unverified.

## Phase 8 — Transactional share store and quota safety (2027-01-02)

Branch `feat/phase8-transactional-share-store` from merged PR #20 (`develop`
`7c790493cabd5b7271542dfc636863a6deb1839b`). Scope is Phase 6 finding M-2 only.

- **Reproduced failures before the fix:** two concurrent SQLite creates with
  `MAX_ENTRIES=1` committed 2 rows; a create that evicted a row and then failed
  commit left the old committed row pointing at a deleted object.
- **Design:** `app/share_store.py` serializes share creation/prune/eviction/
  insert with one transaction-scoped PostgreSQL advisory lock
  (`SHARE_LOCK_KEY`, separate from job admission). SQLite keeps a process lock
  plus `BEGIN IMMEDIATE`. Existing per-client then global oldest-expiring-first
  quota semantics are unchanged. Get/revoke cleanup mutations use the same
  lock. Database rows are changed first and object URIs are collected; physical
  deletion runs only after commit. Deletion checks that no other non-revoked
  committed share references the URI. Failed insert/quota/rollback removes the
  new unreferenced object; ambiguous commit failure leaves the new object in
  place. Deletion/reference-check failures are swallowed, committed state stays
  intact, and there is no durable cleanup record or automatic retry; repeated
  helper calls are safe/idempotent.
- **Tests:** `tests/test_share_store_transactions.py` (new, SQLite unit and
  concurrency tests for rollback, deletion order/failure, shared references,
  expired links and quota races), `tests/test_share_store_postgres.py` (new,
  real PostgreSQL 16 rollback/deletion and separate-process quota tests).
  `.github/workflows/ci.yml` now runs the new PostgreSQL test file in the
  PostgreSQL 16 job. Existing share endpoint/cache/persistence tests remain
  passing.
- **Limits:** cleanup is best effort; an orphan object can remain after a
  deletion failure with no automatic retry. SQLite locking is for
  single-process development/tests. Real S3 provider deletion was not tested;
  no production S3 or database was touched. No quota/retention default,
  outbox, queue, Celery, auth, frontend, Render or deployment change was made.
  This is not a production-readiness claim.

## Phase 8.1 — Share-store review hardening (2027-01-02)

Same branch `feat/phase8-transactional-share-store` and PR #21; no new PR.

- **Review result:** no new correctness bug found in the Phase 8 transaction
  boundaries or post-commit ordering. Simplifications: `_locked_share_session`
  yields only the session and takes an optional commit-state object; SQLite
  lock release is in a nested `finally` so a session close failure cannot leak
  it; `_uri_is_referenced` uses one targeted JSON-URI SQL query instead of
  loading all rows; `get_share` reads object storage after its database
  session closes.
- **Tests added:** SQLite concurrent revocation + creation, expiration cleanup
  with eviction, shared reference surviving eviction, reference-check failure,
  and commit-success-then-error; strengthened commit-failure tests to assert
  the new object is kept; PostgreSQL 16 rollback preserving committed objects,
  deletion failure preserving committed state, and multi-process revocation +
  creation.
- **Limits unchanged:** post-commit cleanup is best effort with no durable
  retry/outbox; the reference check runs after the lock is released but the API
  never reuses a share object URI; SQLite locking is single-process; real S3
  deletion was not tested. No quota/retention default, queue, auth, frontend,
  Render or deployment change.
