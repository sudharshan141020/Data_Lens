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

#### Next move
1. Phase 4: move `/api/analyze` execution onto Celery jobs (`AnalysisJob` rows +
   `app/worker.py`), with the API returning a job id and the UI polling status.
2. Add the dataset upload path that writes bytes through `app/storage.py` and
   records `Dataset` rows.
3. Auth (Phase 7) owns `User.password_hash`; until then `owner_id` is null for
   share links created without an account.

### Relevant files
- `app/body_limit.py`: the already-correct body cap ("not multipart"); the object
  of the "text/plain bypass" check — no change needed.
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
- `app/migrate.py`: migration entry point, currently `python -m app.migrate init`
  (committed `79ecdf3`).
- `app/alembic.ini`: stubbed Alembic config for when versioned migrations come
  (committed `79ecdf3`).
- `app/worker.py`, `app/tasks.py`: Celery worker stub + placeholder task module
  (committed).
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
  HEAD adds the Phase 3 wiring on top of `79ecdf3` (Phase 3 persistence),
  `e9d80b5` (Phase 2),
  `7f768e1`, `a3b6b1c`, `a240baf`.
- `venv/` and `frontend/node_modules` are gitignored/lost on restore; rebuild
  with `python3 -m venv venv && venv/bin/pip install -q -r requirements-dev.txt`
  and frontend `npm ci`.
- Docker unavailable here: `docker compose build` fails with
  `permission denied ... docker.sock`. Compose correctness is verified by
  `docker compose config -q`, file structure, local Python imports and the
  existing tests, not by an actual `docker compose up`. CI's
  `Container image builds and runs (Docker)` job covers the build and an
  in-container smoke test on every push.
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
- 141 share/guard/rate/body/api tests pass after the Phase 3 wiring, and
  `tests/test_persistence.py` (11 tests) passes against SQLite.
