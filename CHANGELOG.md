# DataLens — Change Log

Plain-language running log of what changed, and why, in the order it
happened — oldest at the top, newest at the bottom. Meant to be
readable on its own: enough to remind you what changed in each update,
and enough detail to explain any of it to an interviewer without
having to re-open the code first. Each entry also lists the files it
touched.

**How this file works going forward:** every time we finish an update,
a new dated entry gets appended to the bottom — never rewritten or
replaced. If you want to know "what did we do on date X," it's a
scroll down, not a git-blame.

**Where the history below comes from:** everything up to and including
the "From an earlier chat, continued (session 3)" section was pulled
directly out of three old chat sessions where this project was
actually built — not reconstructed from general memory of the project,
but assembled by going back through those conversations themselves
(including a second pass over tool-call history to catch anything a
first summary missed). It's grouped the way those chats described
their own work (phases, feature names) rather than by exact calendar
date, since exact dates for that period weren't tracked at the time.
A few bullets note explicitly where a detail is slightly less certain
(early edits described from surrounding context rather than a full
re-read) — flagged inline rather than presented as more precise than
it is.

Everything from "2026-09-25 — Readable chart legends" onward is a real
per-update log written at the time of the change, with exact file
lists — no reconstruction involved.

If more old chats turn up later, their history gets merged in above
this note, in the right chronological spot, the same way.

---

## From an earlier chat (session 1) — the project's actual origin

> Reconstructed from an old chat's own description of itself. The project started as two folders (`sales-insights-backend/`, `sales-insights-frontend/`), got merged into `sales-insights-app/`, and after a sandbox reset mid-chat came back as `datalens/`. File paths below are relative (`app/…`, `frontend/src/…`).

### Phase 0: the original Business Dashboard project (Excel, SQL, Power BI)
- [superstore.csv] — Downloaded the standard Sample Superstore dataset (9,994 rows) from a GitHub mirror — you had no data to build the dashboard on.
- [Superstore_Cleaned.xlsx, clean_data.py] — Converted dates to real Excel dates and added live-formula columns (Order Year, Order Month, Ship Days, Profit Margin %). Also added a "Data Quality Log" sheet — this was the data-cleaning step of the project.
- [clean_data.py] — Fixed an itertuples attribute-name crash on columns with spaces — the script failed on the first run.
- [Superstore_Cleaned.xlsx] — Recalculated formulas with recalc.py (about 40k cells, 0 errors) — so the cached values were populated.
- [Superstore_Cleaned.xlsx / Data Quality Log sheet] — Documented that the file was already clean (no duplicates, nulls or negatives) instead of inventing fixes — a fake cleaning step would look bad to a reviewer.
- [superstore.db, build_db.py] — Loaded the cleaned data into SQLite with indexes — this was the SQL layer.
- [queries.sql] — Added five KPI queries: MoM retention, region×category profitability, Pareto customers, discount bands, YoY by region — to produce real insights instead of bar charts.
- [run_queries.py] — Fixed a bug where every statement was filtered out because each chunk started with a comment — the query runner printed nothing.
- [powerbi_build_guide.md] — Wrote the Power BI data model, DAX measures and 3-page layout — Power BI Desktop is Windows-only, so I couldn't produce a .pbix from the sandbox.

### Phase 1: Pivot to a web tool (backend first)
- [sales-insights-backend/app/column_detector.py] — Added column role detection by name hints plus a dtype fallback — so the tool works on CSVs it has never seen.
- [app/kpi.py] — Added KPI, monthly-trend and breakdown computation driven by the detected mapping — nothing hardcoded to Superstore's column names.
- [app/insights.py] — Added rule-based detectors (trend, segment concentration, margin risk with discount-band analysis, customer concentration), ranked by score — this was the "auto-insight" engine, deliberately free of paid APIs.
- [app/main.py, requirements.txt, README.md] — Added the FastAPI app with /analyze and /health — this is the backend entry point.
- [app/column_detector.py] — Replaced per-column matching with a two-pass exact-then-substring matcher — testing showed "Country" was being chosen as Region over the real "Region" column.
- [requirements.txt] — Loosened the pinned versions (fastapi/pandas/uvicorn/python-multipart) — pandas==2.2.2 tried to compile from source on your Python 3.14 and failed, which also left uvicorn uninstalled.
- [app/main.py] — Added an encoding fallback (utf-8 → utf-8-sig → latin1 → cp1252) — your CSV threw "'utf-8' codec can't decode byte 0xa0".

### Phase 2: Frontend v1 ("Ledger" dark theme)
- [frontend/src/index.css] — Created the dark "ink" design tokens with Space Grotesk, Inter and JetBrains Mono — the look came from the tool's own idea (ranked findings).
- [frontend/src/api.js] — Added the fetch wrapper for the upload endpoint — so the UI could call the backend.
- [components/UploadZone.jsx] — Added a drag-and-drop upload zone — the entry point of the app.
- [components/ColumnMapping.jsx] — Added a "confirm the read" screen — so a bad auto-detection is caught before it produces a misleading dashboard.
- [components/KpiStrip.jsx, TrendChart.jsx, BreakdownChart.jsx] — Added KPI cards, a revenue/profit line chart, and category/region bars that turn red when margin is negative — the first dashboard.
- [components/InsightsPanel.jsx] — Added insight cards with a signal-strength bar sized to each finding's score — makes the ranking visible.
- [App.jsx, App.css, .env, README.md, index.html] — Added the upload → mapping → dashboard flow and the base styles — the full v1 UI.

### Phase 3: One app, Excel support, one-click launch
- [app/main.py] — Made FastAPI serve the built React app from app/static/ and moved the API to /api/analyze and /api/health — so there is one process and no CORS, and one server to launch.
- [app/main.py] — Added _load_dataframe supporting .csv, .tsv, .xlsx and .xls — you asked for Excel and other analyst formats.
- [requirements.txt] — Added openpyxl and xlrd — needed to read Excel files.
- [frontend/src/api.js, components/UploadZone.jsx] — Switched to same-origin /api/... calls and to accepting .csv/.tsv/.xlsx/.xls — matches the merged backend.
- [run.py] — Added a launcher that starts uvicorn and opens the browser automatically — you wanted no manual redirecting.
- [start.bat] — Added a double-click launcher that creates the venv and installs requirements on first run — so there's no PowerShell typing.
- [README.md, frontend/] — Wrote setup and rebuild instructions and copied the frontend source into frontend/ — so future edits could be rebuilt into app/static/.

### Phase 4: Detection bugs, deployment, recommendations
- [app/column_detector.py] — Made quantity detection win before the loose discount heuristic, made percent-step detection stricter, and only assigned Profit from a leftover numeric column if it can go negative — your screenshot showed UnitPrice labelled Profit and ItemsInCart labelled Discount.
- [Procfile, render.yaml, .gitignore] — Added Render deployment config and ignore rules — so friends could open a public link.
- [app/insights.py] — Added a recommendation field to every detector (trend, concentration, margin, discount, customer) using the real numbers — you wanted "where to improve" advice without a paid API or public-abuse risk.
- [components/InsightsPanel.jsx, App.css] — Rendered a "Suggestion —" block under each finding — to show the new recommendations.

### Phase 5: Sessions, pin, combine
- [components/UploadZone.jsx] — Made it accept multiple files at once — you wanted several uploads together.
- [components/Sidebar.jsx] — Added a session list (status dot, revenue preview, remove button) — each file became its own analysis, like separate chats.
- [components/MappingSummary.jsx] — Replaced the blocking mapping screen with a collapsible panel that flags "N inferred — worth a check" — bulk uploads can't wait on a confirmation screen.
- [components/ColumnMapping.jsx] — Deleted it — superseded by MappingSummary.
- [App.jsx] — Rewrote it around a sessions array with per-file loading/error/ready state and independent async analysis — so one bad file doesn't block the others.
- [App.css] — Added the sidebar, session-item and status-dot styles — the sessions UI.
- [app/kpi.py] — Added combine_dataframes, which concatenates rows and renames columns to canonical roles — so combined stats are recomputed on merged rows, not averaged across dashboards (verified: combined revenue equals the sum of both files).
- [app/main.py] — Added POST /api/analyze-combined, with _load_and_detect and _analyze_df helpers — this powers the "combine files" feature.
- [app/main.py] — Fixed a decorator/signature I mangled during that edit — it would have broken the endpoint.
- [frontend/src/api.js] — Added analyzeCombined — the frontend call for that endpoint.
- [components/Sidebar.jsx, App.jsx, App.css] — Added the ▲ pin toggle (pinned sessions sort to the top) and a combine mode with checkboxes and a "Combine selected (N)" button — these were the pin and combine requests.
- [components/MappingSummary.jsx, App.css] — Added a "merged" badge for combined sessions and stopped counting merged roles as "inferred" — so combined results don't show false warnings.

### Phase 6: Landing page overhaul
- [components/UploadZone.jsx] — Redesigned it with a cloud icon, "Browse Files" button, a formats line and drag glow/icon-grow animation — the landing-page suggestions (upload area, drag animation).
- [components/WorkflowSteps.jsx] — Added an Upload → Analyze → Insights → Dashboard strip — explains the flow at a glance.
- [components/TopBar.jsx] — Added About (a real popover) and GitHub links, first with a placeholder URL — the suggested top-right links.
- [frontend/public/demo-sales-data.csv, frontend/src/api.js] — Added a bundled 600-row demo dataset with real baked-in findings and loadDemoFile() — so recruiters can try it in one click.
- [frontend/src/api.js] — Rewrote the file after a bad edit broke analyzeCombined's signature — I caught it on reading the file back.
- [App.jsx, App.css] — Added the hero copy, "Try Demo Dataset" button, trust list and tech-stack line — you asked for a stronger value pitch.
- [frontend/src/index.css] — Lowered the grid line opacity — you wanted the upload card to stand out more.

### Phase 7: Making it universal (not just sales)
- [app/insights.py] — Reworded the insights to use the real column names, and added three domain-agnostic detectors: correlation, outlier and missing data — labels like "Revenue" were wrong on non-sales files.
- [app/kpi.py] — Added row_count, column_count and data_completeness_pct to every response — so any dataset gets baseline KPIs.
- [app/main.py] — Added a _categorical_only_analysis fallback instead of a 422 when there's no numeric column — files like a roster shouldn't fail.
- [app/main.py] — Removed count-as-currency chart data from that fallback after finding it picked the Name column and would have shown "$1" — a misleading chart.
- [components/KpiStrip.jsx] — Made the labels dynamic ("Total Fare", "Records", "Data completeness"), showing $ only when the column name looks like currency — Titanic showed "Total Revenue".
- [components/TrendChart.jsx, components/BreakdownChart.jsx] — Made titles, legend and tooltip use the real metric name — same reason.
- [App.jsx, components/InsightsPanel.jsx, components/UploadZone.jsx, components/TopBar.jsx] — Made the copy domain-neutral and added labels for the new insight types — "Drop sales files" was wrong for general data.

### Phase 8: Titanic and healthcare complaints
- [app/column_detector.py] — Added detection of numeric identifier columns (sequential or near-unique) and treated binary 0/1 flags as categorical, not "quantity" — PassengerId was chosen as Revenue purely because its sum was largest.
- [app/kpi.py] — Added breakdown_by_column and all_breakdowns, which scan every meaningful categorical column — only one "category" and one "region" were being analysed, so healthcare's columns were ignored.
- [app/kpi.py] — Removed leftover duplicate lines from the old breakdown_by body — my edit left a syntax hazard.
- [app/insights.py] — Made the concentration and margin detectors scan all categorical columns and pass extra_categoricals to every detector — the same "only category/region" problem.
- [app/main.py] — Returned a dynamic breakdowns list instead of by_category/by_region and passed extra_categoricals through — feeds the new dropdown.
- [components/BreakdownExplorer.jsx, components/BreakdownChart.jsx (hideHeader), App.jsx, App.css] — Added a dropdown built from whatever categorical columns the file has — a friend's "dynamic dropdown" review and your request.
- [app/column_detector.py] — Replaced dtype == object with pd.api.types.is_string_dtype() in two places — pandas 3.x uses a new str dtype, so every string column was silently treated as unmapped.

### Phase 9: Domain-aware rebuild, old plan (Phases 1–4)
- [app/semantic_roles.py] — Added a domain-agnostic column classifier (keyword dictionaries plus a dtype fallback, roles such as CONDITION, HOSPITAL, INSURANCE, SUBJECT, SCORE) — the first layer of your domain-aware architecture.
- [app/domains.py] — Added domain scoring over semantic roles (healthcare, sales, education, hr, finance, traffic, generic) — the second layer.
- [app/domains.py] — Removed CATEGORY, QUANTITY and FINANCIAL_METRIC from the scoring weights and added a minimum threshold — Titanic was falsely detected as "sales".
- [app/planner.py] — Added a planner that produced count-distribution, sum/avg-distribution, trend and histogram analyses per domain — so charts follow the data's entities, not just the money column.
- [app/planner.py] — Added a numeric-dtype check before planning histograms — a "Grade" column of letters was being planned as a histogram.
- [app/planner.py] — Added a fallback list of headline metrics (CANDIDATE_METRIC_ROLES) — traffic data had no analysis for congestion, accidents or speed.
- [app/planner.py] — Added an AGGREGATION_BY_ROLE map (money is summed, scores and speeds are averaged) — a summed test score is meaningless.
- [app/executor.py] — Added an executor that turns specs into chart-ready {label, value} data — one renderer can then draw every analysis type.
- [app/main.py] — Added _semantic_layer, which returns domain, domain_confidence and analyses alongside the old KPI/insight pipeline — additive, to avoid regressing what already worked.
- [components/AnalysisChart.jsx, components/AnalysisExplorer.jsx, App.jsx] — Added a unified chart and dropdown explorer showing "Detected as {domain} data" — front-end for the planner.

### Phase 10: "Universal Analytics Platform" (new plan Phases 1–4)
- [app/understanding.py] — Added understand_dataset() returning a DatasetProfile (domain, entity, measures with aggregation, dimensions with a chartable flag) — one source of truth for everything downstream.
- [app/understanding.py] — Added a domain-based entity fallback (healthcare → Patient, and so on) — healthcare showed "Record" because its identity column was just Name.
- [app/analysis_planner.py] — Added an analysis planner and visualization planner (AnalysisSpec, choose_chart_type, importance ranking, explorer sections, top_n) — picks the most valuable analyses and chart types (line, donut, horizontal bar, treemap, histogram, scatter, heatmap, boxplot).
- [app/analysis_planner.py] — Changed top_n to avoid repeating the same column, not just the same type — sum and count of the same dimension were both winning the top 3.
- [app/insight_engine.py] — Added domain-flavoured positive findings ("X is the most common Y", averages, trend, top segment, correlation) — you wanted findings beyond one numeric aggregation.
- [app/weak_points.py] — Added a detector with Problem / Impact / Priority / Suggested Action for declining trend, missing data, outliers, concentration and underperformance — the weak-point and recommendation engines.
- [app/semantic_roles.py, app/understanding.py] — Added a PROFIT role and put PROFIT and DISCOUNT into the measure list — they were silently dropped, so discount and margin risk were invisible.
- [app/weak_points.py] — Added margin_risk and discount_risk detectors — this restored the -122.6% discount finding and added sub-category losses.
- [app/executor_v2.py] — Added an executor for the new specs including scatter points, correlation matrix cells and boxplot statistics — Phase 2 planned them but nothing computed them.
- [app/main.py] — Added _run_v2_pipeline and returned it under v2 — the new engine ships next to the legacy fields.
- [app/main.py] — Restored _semantic_layer after my edit merged it into another function as dead code — it would have crashed at runtime.
- [components/AnalysisChartV2.jsx] — Added a renderer for line, bar, horizontal bar, donut, scatter, treemap, heatmap and boxplot — the visualization variety you asked for.
- [components/AnalysisChartV2.jsx] — Fixed the heatmap fragment key by using <Fragment key> — shorthand fragments can't take a key.
- [components/ExecutiveSummary.jsx, IntelligentDashboard.jsx, AnalysisExplorerV2.jsx, FindingsPanel.jsx, WeakPointsPanel.jsx, App.jsx, App.css] — Redesigned the dashboard as Executive Summary → top-3 key analyses → sectioned explorer (Trends, Distributions, Relationships, Correlations, Outliers) → findings → weak points — this was the frontend redesign.

### Phase 11: DataLens, plugin architecture, Story Mode, Data Quality
- [components/TopBar.jsx, Sidebar.jsx, App.jsx, app/main.py, frontend/index.html, frontend/package.json, README.md] — Renamed the brand and text to "DataLens" — it now analyzes any dataset, not just sales. I did not rename the folder or repo, since that would break your venv and Render link.
- [app/analyzers/base_analyzer.py, registry.py, __init__.py] — Added BaseAnalyzer and a registry mapping domain to plugin — so a new domain is one file plus one line.
- [app/analyzers/healthcare_analyzer.py, sales_analyzer.py, education_analyzer.py, hr_analyzer.py, traffic_analyzer.py, finance_analyzer.py, generic_analyzer.py] — Added one small plugin per domain (headline dimension roles and a KPI list) plus a universal fallback — domain knowledge now lives in plugins, not shared modules.
- [app/analysis_planner.py] — Removed the DOMAIN_HEADLINE_DIMENSIONS dict and made plan_analyses take headline_roles as a parameter — it was scattered domain logic inside a generic module.
- [app/main.py] — Switched _run_v2_pipeline to use get_analyzer(...) and return profile.key_kpis — the architecture change was verified to give identical output.
- [components/ExecutiveSummary.jsx, App.css] — Showed "This domain typically tracks: …" — surfaces the Domain Knowledge Library.
- [app/story_engine.py, app/analyzers/base_analyzer.py] — Added Story Mode, which chains existing findings and weak points into Trend → Breakdown → Driver → Recommendation, with generate_story() implemented on the base analyzer — a narrative built only from computed sentences, with no invented text or LLM.
- [app/main.py] — Returned v2.story — feeds the UI.
- [components/StoryMode.jsx, App.jsx, App.css] — Added the connected-timeline story panel — Story Mode is presented as the flagship feature.
- [app/data_quality.py] — Added a Data Quality report (missing by column, duplicates, constant and high-cardinality columns, outliers per measure, dtype breakdown, 0–100 score) — the Data Quality Center.
- [app/correlation_center.py] — Added strongest positive/negative correlations and a ranked list of notable pairs — the "so what" over the heatmap.
- [app/analysis_planner.py, app/executor_v2.py] — Added a reasoning field ("why this chart") to every spec and passed it through — chart-reasoning captions.
- [app/main.py] — Wired data_quality and correlation_center into v2 — exposes them to the UI.
- [components/DataQualityCenter.jsx, components/CorrelationCenter.jsx, IntelligentDashboard.jsx, AnalysisExplorerV2.jsx, App.jsx, App.css] — Added both panels and reasoning captions under charts — the frontend for those features.

### Phase 12: "Final architecture improvements"
- [app/analysis_planner.py] — Rebalanced importance so entity distributions outrank metric-by-entity breakdowns — 2 of 3 top slots were Billing Amount analyses.
- [app/analysis_planner.py] — Changed top_n so it enforces unique subject only (removing the strict type-diversity block), then added a cap of 2 per type and restored the dropped subject_of helper — the strict rule pushed a weaker trend into the slot, and the loose rule let 3 entity charts crowd out the trend on Superstore.
- [app/main.py] — Sorted top_analyses by importance instead of plan-creation order — the trend was displaying first even though it ranked lower.
- [components/AnalysisChartV2.jsx] — Added a legend and a percentage/value tooltip to the donut — the donut had colours but no labels.
- [app/executor_v2.py, app/analysis_planner.py, components/AnalysisChartV2.jsx] — Coloured scatter points by the domain's headline dimension, with a legend — all points were the same colour.
- [app/executor_v2.py, components/AnalysisChartV2.jsx, App.css] — Added r, an interpretation string ("Weak negative relationship" and so on) and a Relationship block showing X-axis, Y-axis, colour-by and correlation — the "Relationship" titles lacked axis labels and meaning.
- [app/executor_v2.py] — Simplified the interpretation wording so a small |r| reads "No meaningful relationship" — the first version read "Very weak / no clear negative relationship".

### Phase 13: Plain-English weak points
- [app/weak_points.py] — Rewrote every problem, impact and action string without jargon ("margin", "concentration", "IQR") — non-analysts couldn't understand the panel.
- [app/weak_points.py] — Stopped lowercasing column names in fallback labels — it produced "One ship mode" and "One pclass".
- [app/story_engine.py (reads weak points)] — Story Mode's sentences became plain-English automatically — it reuses the same weak-point text.

### Phase 14: Light theme, reset, black-and-white theme
- [frontend/src/index.css] — Rewrote the tokens as a light SaaS palette (soft gray page, white cards, blue accent, Inter everywhere, removed the grid background) — you shared a light dashboard reference.
- [frontend/src/App.css] — Gave .panel a 16px radius and soft shadow, and fixed hardcoded shadows and a teal glow — cards needed depth on a light background.
- [frontend/src/App.css] — Changed three buttons from `color: var(--ink)` to `#FFFFFF` — the --ink token had flipped from near-black to near-white and the text would have vanished.
- [components/ExecutiveSummary.jsx, frontend/src/App.css] — Rebuilt the stats as icon-badge cards with lucide-react icons (StatCard) — matches the reference KPI cards.
- [frontend/package.json] — Added lucide-react (latest, after 0.383.0 hit a React 19 peer conflict and the first npm install -s didn't save it) — the build failed until it was properly saved.
- [components/AnalysisChartV2.jsx] — Changed the palette to vivid blue/purple/green/orange — the old muted colours would look washed out on white.
- [frontend/src/App.css] — Darkened the dashed upload-zone border — it was nearly invisible on white.
- [frontend/package.json, frontend/vite.config.js, frontend/index.html, frontend/public/*] — Reconstructed the scaffolding after the environment reset, using the built output; the rebuilt CSS hash matched your deployed one — the sandbox lost my files and only src/ was re-uploaded.
- [frontend/src/index.css] — Replaced the light theme with near-black `#0A0A0B` tokens, with red as the only real colour, reserved for warnings — you asked for a true black-and-white minimalist look.
- [frontend/src/App.css] — Changed button text from `#FFFFFF` to `#0A0A0B` — the accent had become white, so white text would be invisible.
- [frontend/src/App.css] — Changed the dashed border to `#3A3A40`, the popover shadow to a dark shadow, and the drag glow from blue to a light gray — light-theme values were invisible or off-theme on black.
- [components/AnalysisChartV2.jsx] — Changed the chart palette to a grayscale ramp — matches the monochrome reference charts.
- [components/ExecutiveSummary.jsx] — Replaced the hardcoded purple "Columns" icon colours with theme tokens — it was the last non-monochrome element.
- [frontend/src/App.css (.mapping-flag)] — Changed the "1 inferred — worth a check" pill to a solid light-gray background with dark text — light-gray-on-dark-gray was barely readable in your screenshot.
- [HANDOFF.md] — Wrote a project handoff (architecture, regression-prone spots, deployment steps, unbuilt items) — so you can start a fresh chat.

### Notes on this reconstruction (from the old chat itself)
- Superseded frontend files sitting unused in `frontend/src/components/`: KpiStrip.jsx, TrendChart.jsx, BreakdownChart.jsx, BreakdownExplorer.jsx, AnalysisExplorer.jsx, AnalysisChart.jsx, InsightsPanel.jsx — no longer rendered, left in place rather than deleted at the time.
- The legacy backend modules (column_detector.py, kpi.py, insights.py, planner.py, executor.py) ran alongside the newer v2 pipeline rather than replacing it outright.
- Pure machine troubleshooting that changed no project file (venv activation, moving folders, installing Node, PowerShell execution policy) is intentionally left out of this log.
- Ideas discussed but never shipped: LLM-generated suggestions (rule-based was chosen instead), a count/sum toggle in the breakdown explorer, auth/persistence, exports, global search and filtering (most of these were in fact built later — see below).

**A second pass over the same chat** turned up a few more changes that were missing or under-specified the first time around:
- [frontend/.gitignore] — Added a node_modules/dist/.env.local ignore file scoped to the frontend folder, before the project had a root-level .gitignore — so the packaged zip wouldn't balloon with node_modules.
- [app/main.py] — Removed the CORSMiddleware once the frontend and backend merged into one same-origin process — it was dead config at that point, no cross-origin requests left to allow.
- [app/main.py] — Wired _run_v2_pipeline into all three response builders — _analyze_df, _categorical_only_analysis, and analyze_combined — not just the main path, so a combined-files session or a no-numeric-column file also gets the full v2 payload (Story Mode, Data Quality, Correlation Center included), not a partial one.
- [app/analysis_planner.py] — Made the reasoning text for distribution analyses name the actual chart type chosen ("a donut chart reads composition clearly at that size" vs "too many for a pie/bar, so a treemap groups them by size") — ties the explanation to what's literally on screen instead of a generic sentence.
- [healthcare_test.csv, education_test.csv, hr_test.csv, traffic_test.csv, no_numeric_test.csv, generic_test.csv] — Synthetic datasets I created purely to test the domain detector, planner, and weak-point engine across every domain before trusting them on your real files. Not part of your shipped project — just how I verified things before handing them to you.

---

## From an earlier chat, continued (session 2)

### Segmentation / Clustering (backlog item 1)
- app/clustering.py (new) — from-scratch k-means (k-means++ init, multiple restarts, silhouette-based auto-k, sampling for large datasets) — to auto-discover natural groups in uploaded data
- app/main.py — wired analyze_segments into the pipeline, added a scatter-shaped chart entry to all_analyses, added segments key to the response — reused the existing scatter chart rendering instead of building a new chart type
- frontend/src/components/AnalysisExplorerV2.jsx — added "Segments" to SECTION_ORDER — so the cluster scatter chart shows up as an explorer tab
- frontend/src/components/SegmentsPanel.jsx (new) — cluster summary cards — gives a plain-English readout of what each cluster looks like

### Seasonality Decomposition (backlog item 2)
- app/seasonality.py (new) — additive decomposition (centered moving average trend, calendar-month seasonal indices, residual) — to separate trend from repeating seasonal pattern
- app/seasonality.py — added a one-way ANOVA significance gate and raised the minimum history to 3 years — first version falsely reported a strong seasonal pattern on 2.5 years of pure random noise; the gate stops that
- app/main.py — wired decompose_trend in before forecast_trend mutates the trend data, added a seasonal_decomposition chart entry, added seasonality key — ordering matters so the forecast's synthetic future points don't get fed into the decomposition
- frontend/src/components/AnalysisChartV2.jsx — added DecompositionView (3 stacked Trend/Seasonal/Residual panels) and the seasonal_decomposition case
- frontend/src/components/AnalysisExplorerV2.jsx — added "Seasonality" to SECTION_ORDER
- frontend/src/components/SeasonalityPanel.jsx (new) — peak/trough month and strength summary

### Paste-CSV/Sheets Import (backlog item 3)
- frontend/src/components/UploadZone.jsx — added a "paste data instead" link revealing a textarea, with tab-vs-comma delimiter sniffing so the synthesized file gets the right extension — lets someone test quickly without saving a file first; needed zero backend changes since it reuses the existing upload path

### JSON/Parquet Support (backlog item 4)
- app/main.py — extended ALLOWED_EXTENSIONS, added _json_records_to_dataframe (handles flat-records, columns-dict, and wrapped-API-export JSON shapes), added .json/.parquet branches to _load_dataframe — to accept more real-world export formats
- requirements.txt — added pyarrow>=16.0 — required Parquet engine
- frontend/src/components/UploadZone.jsx — updated accepted extensions, accept attribute, and displayed format list
- frontend/src/App.jsx — updated hero copy to mention JSON/Parquet

### "Copy Findings as Text" (backlog item 5)
- frontend/src/findingsText.js (new) — builds a plain-text summary (KPIs, story, findings, segments, seasonality, weak points) entirely client-side — for pasting into Slack/email without a server round-trip
- frontend/src/components/ExportMenu.jsx — added the menu item with a transient "Copied!" state
- frontend/src/App.jsx — added handleCopyFindings, wired into ExportMenu

### Period-over-Period Comparison
- app/period_comparison.py (new) — Welch's t-test on the raw row-level values of the last two complete months (not just a percent-change on totals) — a raw percentage can look dramatic from a handful of large orders and mean nothing; the t-test tests whether the difference is bigger than normal variation
- app/period_comparison.py — fixed a display bug where a decrease showed as "down -6.3%" (double negative) — corrected to "down 6.3%"
- app/main.py — wired compare_periods using the trend spec's date/metric/aggregation, added period_comparison key

- frontend/src/components/PeriodComparisonPanel.jsx (new)

### Multivariate Anomaly Detection
- app/anomaly_detection.py (new) — Mahalanobis distance with a chi-square p-value gate (α=0.01) — flags rows unusual across several measures together, which per-column outlier checks miss entirely
- app/anomaly_detection.py — added a z-score threshold before naming a measure in the "why" explanation — first version could describe a value sitting at the average (z≈0) as "unusually high" just because it was the larger of only two measures
- app/main.py — wired detect_anomalies, added an anomalies_scatter chart entry (colored Anomaly vs Normal, reusing the scatter chart), added anomalies key
- frontend/src/components/AnalysisExplorerV2.jsx — added "Anomalies" to SECTION_ORDER

- frontend/src/components/AnomaliesPanel.jsx (new)

### Simpson's Paradox Check
- app/simpsons_paradox.py (new) — reuses the correlation pairs correlation_center.py already computed, flags when a correlation's sign reverses in every subgroup of a categorical dimension — catches a confounding-variable pattern a plain correlation would miss; deliberately strict (all subgroups, not just most) to avoid overclaiming
- app/main.py — wired check_simpsons_paradox, added simpsons_paradox key

- frontend/src/components/SimpsonsParadoxPanel.jsx (new)

### Benford's Law Check
- app/benford.py (new) — chi-square test comparing a monetary column's leading-digit distribution to Benford's Law, only run on FINANCIAL_METRIC/PROFIT/UNIT_COST-role columns with enough magnitude span — a well-known data-integrity signal, scoped so it's never applied to columns (ages, IDs) where it wouldn't be meaningful
- app/main.py — wired check_benfords_law, added benford key

- frontend/src/components/BenfordPanel.jsx (new)

### Real Estate + SaaS Domains
- app/semantic_roles.py — added PROPERTY_TYPE, PROPERTY_STATUS, LISTING_PRICE, SALE_PRICE, SQUARE_FOOTAGE, BEDROOMS, BATHROOMS, DAYS_ON_MARKET, MRR, ARR, SUBSCRIPTION_PLAN, CHURN_STATUS, CHURN_RATE, TRIAL_STATUS, SEATS, NPS_SCORE roles, inserted before the generic CATEGORY fallback — so domain-specific column names don't get swallowed by the generic "type"/"status" keywords
- app/understanding.py — added aggregation defaults, dimension-role entries, and DOMAIN_DEFAULT_ENTITY ("Property", "Subscriber")
- app/domains.py — added real_estate/saas domain scoring signals
- app/analyzers/real_estate_analyzer.py (new), app/analyzers/saas_analyzer.py (new) — domain-specific KPIs and headline dimensions
- app/analyzers/registry.py — registered both

### Compare Two Files Side-by-Side
- app/comparison.py (new) — diffs two independently-run analyses (KPI deltas, correlation sign flips, row count/quality/domain differences) — distinct from the existing row-merging "combine" feature; this is an A/B comparison of two separate snapshots
- app/main.py — refactored /api/analyze's column-detection logic into a shared _full_analyze_from_df() helper so the new /api/compare endpoint doesn't duplicate it — avoids the exact "same logic fixed in multiple places" bug pattern the project had already hit before
- app/main.py — fixed a guard that checked for a missing kpis key (always present, even on the no-metric fallback) — corrected to check the real no_numeric_metric flag
- frontend/src/api.js — added compareFiles()
- frontend/src/components/CompareView.jsx (new) — renders the KPI/correlation diff
- frontend/src/App.jsx — added compare-mode state and the read-only comparison session rendering path
- frontend/src/components/Sidebar.jsx — added compare-mode selection (capped at exactly two files) and a compare button

### Export Cleaned CSV
- app/anomaly_detection.py — fixed row_index to reflect the original file's row number rather than its position after dropna(); added an uncapped all_anomaly_row_indices field — the existing anomalies list is capped at ~50 for UI display, but a downloadable cleaned file needs every flagged row, not just the top 50
- app/data_cleaning.py (new) — removes exact duplicate rows, flags (never deletes) anomalous rows via a flagged_as_unusual column — deliberately conservative, since auto-deleting a real business anomaly would be real data loss the app has no business deciding on its own
- app/main.py — new /api/export/cleaned-csv endpoint (stateless, re-accepts the file)
- frontend/src/api.js — added downloadCleanedCsv()
- frontend/src/App.jsx — added handleDownloadCleanedCsv
- frontend/src/components/ExportMenu.jsx — added the menu item

### Pytest Regression Suite
- pytest.ini (new), requirements-dev.txt (new) — test config and pytest dependency, kept separate from requirements.txt since pytest has no place in production
- tests/conftest.py (new) — shared dataset fixtures
- tests/test_domain_detection.py (new) — per-domain detection + no-cross-domain-leakage tests
- tests/test_statistical_modules.py (new) — correctness tests for clustering/seasonality/anomaly/Simpson's/Benford, codifying the specific bugs already found and fixed
- tests/test_pipeline_robustness.py (new) — edge cases targeting the project's own documented recurring bug pattern (name-based column classification with no data-quality check)
- tests/test_file_formats.py (new) — CSV/TSV/JSON/Parquet load-equivalence tests
- tests/test_api_endpoints.py (new) — smoke tests for every endpoint
- tests/test_domain_detection.py — loosened an over-strict assertion that required zero incidental score in unrelated domains — a SaaS dataset's Customer ID column legitimately scores a little toward the sales domain too (CUSTOMER is a real shared signal), so the fix checks that the correct domain wins by a clear margin instead of demanding literal zero overlap

### Cohort / Retention Analysis
- app/cohort_analysis.py (new) — groups entities by the month of first appearance, tracks what fraction return in each subsequent month
- app/cohort_analysis.py — fixed a wrong assumption about profile.semantic_roles's shape (assumed {col: {"role": ...}}, it's actually the flattened {col: role_string}) — caused an immediate crash, fixed
- app/main.py — wired analyze_cohorts, added a cohort_retention heatmap chart entry (reusing the existing heatmap component, set to type: "pivot" for the correct single-color scale), added cohorts key
- app/main.py — fixed a variable-ordering bug where cohort_report was computed after code that already referenced it (UnboundLocalError) — caught immediately by the pytest suite added the round before
- frontend/src/components/AnalysisChartV2.jsx — added an optional value_suffix field to the heatmap's pivot cell formatter (backward-compatible) — lets the retention heatmap show "65.0%" instead of a bare number
- frontend/src/components/AnalysisExplorerV2.jsx — added "Retention" to SECTION_ORDER

- frontend/src/components/CohortsPanel.jsx (new)
- tests/test_statistical_modules.py, tests/test_pipeline_robustness.py — added cohort tests

### Confidence Intervals on KPIs
- app/confidence_intervals.py (new) — bootstrap resampling for a 95% interval on each numeric measure — makes no distributional assumption, unlike the classic mean±1.96·SE formula
- app/confidence_intervals.py — fixed a real bug: when sampling down for speed on large datasets, the point estimate itself was also being computed from only the sample, not the true total — fixed so the point estimate always comes from the complete data, and only the interval's width uses the sample, correctly rescaled by the true row count
- app/main.py — wired compute_kpi_confidence_intervals, added confidence_intervals key

- frontend/src/components/ConfidenceIntervalsPanel.jsx (new)
- tests/test_statistical_modules.py, tests/test_pipeline_robustness.py — added CI tests

### Text Field Analysis
- app/text_analysis.py (new) — keyword-frequency analysis (stopword-filtered word counts) on free-text columns — no NLP library, no sentiment model, consistent with the app's no-LLM design
- app/main.py — wired analyze_text_fields, added text_analysis key

- frontend/src/components/TextAnalysisPanel.jsx (new)
- tests/test_statistical_modules.py, tests/test_pipeline_robustness.py — added text-analysis tests

### E-commerce + Insurance Domains
- app/semantic_roles.py — added CART_VALUE, CART_STATUS, CONVERSION_STATUS, PAGE_VIEWS, PAYMENT_METHOD (e-commerce) and PREMIUM, CLAIM_AMOUNT, CLAIM_STATUS, COVERAGE_TYPE, DEDUCTIBLE, RISK_SCORE (insurance) roles
- app/understanding.py — added aggregation defaults, dimension roles, DOMAIN_DEFAULT_ENTITY ("Shopper", "Policyholder")
- app/domains.py — added ecommerce/insurance scoring signals

- app/analyzers/ecommerce_analyzer.py (new), app/analyzers/insurance_analyzer.py (new)
- app/analyzers/registry.py — registered both
- tests/conftest.py, tests/test_domain_detection.py — added fixtures and tests for both

### Self-Contained Static HTML Report
- app/html_report.py (new) — single-file HTML export with everything inlined (no CDN, no external scripts), covering every analysis section including all the newer modules, with all user-controlled values HTML-escaped
- app/main.py — new /api/export/html endpoint, reusing the existing PdfExportRequest model
- frontend/src/api.js — added exportHtml()
- frontend/src/App.jsx — added handleExportHtml
- frontend/src/components/ExportMenu.jsx — added the menu item
- tests/test_api_endpoints.py — added HTML export tests; corrected a first-attempt test that picked data which never actually surfaced the escaping-test payload anywhere in the report (a test-construction issue, not a product bug)

### Chunked File Reads / Memory Reduction
- app/main.py — added a MAX_FILE_SIZE_MB cap and chunked CSV parsing with per-chunk numeric downcasting (float64→float32, int64→smallest fit) — reduces the final in-memory dataframe size on large uploads, since true streaming isn't compatible with how every analysis module needs the complete dataframe
- app/main.py — fixed a category-dtype ordering bug (converting low-cardinality string columns to category before the existing numeric-coercion cleanup ran, causing a "mostly numeric with stray text" column to be skipped)
- app/main.py — fixed a second, deeper bug from the same feature: a date column with few distinct months also got converted to category, and unrelated code in kpi.py called .min()/.max() on it expecting a datetime, crashing — fixed by removing categorical conversion entirely and keeping only the (safe) numeric downcasting
- app/main.py — fixed a JSON-serialization bug: numpy.float64 happens to subclass Python's float (so it always worked by accident) but float32/int8 don't, so every endpoint returning one crashed — fixed by making _sanitize_json convert any numpy.generic via .item(), and by having /api/analyze, /api/compare, /api/analyze-combined return SafeJSONResponse(...) directly so FastAPI's own encoder is skipped
- tests/test_api_endpoints.py, tests/test_pipeline_robustness.py — added regression tests for all three bugs and the file-size cap

### Property-Based Tests (Hypothesis)
- tests/test_property_based.py (new) — invariant-based fuzz tests for clustering, anomaly detection, confidence intervals, Benford's Law, and chunked CSV reading
- requirements-dev.txt — added hypothesis>=6.100
- tests/test_property_based.py — fixed an overly strict tolerance on the Benford proportion-sum check (1e-6) — the module rounds each of 9 values to 4 decimals for display before storing them, so summing them can drift by up to ~0.00045; widened to 1e-3 to reflect that correctly (a test bug, not a product bug)

### CI Workflow
- .github/workflows/tests.yml (new) — GitHub Actions workflow running the full pytest suite on every push/PR against Python 3.12
- .github/workflows/tests.yml — quoted the on: key as "on": to avoid PyYAML's boolean-parsing ambiguity (the "Norway problem") — cosmetic, since GitHub's own parser already handles it correctly either way

### Dashboard Reorganization
- frontend/src/components/DeepDivePanel.jsx (new) — groups the 10 secondary panels (Data Quality, Correlations, Segments, Seasonality, Period Comparison, Anomalies, Simpson's Paradox, Benford, Cohorts, Confidence Intervals, Text Fields) into 4 tabs — the dashboard had grown to 13 stacked panels and become hard to browse
- frontend/src/App.jsx — replaced the 10 individual panel renders with the single DeepDivePanel
- frontend/src/App.css — added a .deep-dive-panel full-width grid rule

- 11 panel components — bulk-fixed to only render their numbered "tick" badge when a tickNum is actually passed, so nesting them inside a tab doesn't show an empty bordered box

### Pydantic Response Models
- app/main.py — added AnalyzeResponse, CompareResponse, HealthResponse models with response_model= on /api/analyze, /api/compare, /api/analyze-combined, /api/health — top-level shape only, since exhaustively modeling the 17+ nested analysis modules would go stale immediately; gives /docs a real, accurate schema where it previously showed nothing
- app/main.py — added explicit responses={200: {"content": {...}}} metadata to the three file-download endpoints so /docs shows their real content types

- Verified (didn't just assume) that adding response_model= doesn't reintroduce the earlier numpy-serialization bug, since those three routes return SafeJSONResponse objects directly and FastAPI skips model validation for routes that already return a Response instance

### Tier 1: Ephemeral Share Links
- app/share_cache.py (new) — in-memory, TTL-based (24h) cache keyed by an unguessable token, with a 15MB per-entry size cap and a 500-entry cap (oldest-expiring evicted first) — lets someone share a link to their analysis without becoming permanent storage
- app/share_cache.py — fixed a cosmetic unit-mismatch bug in the size-limit error message (binary MB cap displayed using decimal-MB math, showing "16MB" for a 15MB cap)
- app/main.py — added ShareRequest/ShareCreateResponse models and the /api/share (POST) / /api/share/{token} (GET) endpoints
- frontend/src/api.js — added createShareLink(), fetchSharedAnalysis()
- frontend/src/App.jsx — added on-mount share-token detection, a synthetic read-only session for the shared view, and a "viewing a shared analysis" banner with the sidebar hidden in that mode
- frontend/src/components/ExportMenu.jsx — added "Copy share link"
- tests/test_api_endpoints.py — added create/retrieve, unknown-token-404, and oversized-payload tests

### Hero Banner Graphic
- Produced hero-banner.svg/.png — a data-cluster/anomaly art motif matching DataLens's actual dark theme (near-monochrome, one red accent reserved for the anomaly point, echoing the app's own real design language), with the real wordmark/tagline baked in, for use as a README banner

- Revised once after self-review: the first pass had a stark empty gap in the middle and the anomaly point crowded against the top edge; added ambient background texture, softened the cluster connector lines, and repositioned the anomaly

### Hero Background on the Landing Page + Fix
- frontend/public/hero-bg.svg (new) — a text-free variant of the hero art (no baked-in wordmark, since the app's real hero text already exists in the DOM)
- frontend/src/App.css — added it as the background of .app-main-area.centered
- frontend/public/hero-bg.svg — regenerated after the background turned out invisible in practice: background-size: cover was cropping unpredictably because the original art concentrated everything in the right third of a 3:1 canvas; rebuilt denser, spread across the full width, with the anomaly point moved toward center so it survives cropping at any viewport aspect ratio

### Glassy / Frosted Card Styling
- frontend/src/index.css — added theme-aware --glass-bg/--glass-border/--glass-highlight and --ambient-glow-1/2/3 tokens (dark theme: neutral white tint; light theme: its own sky-blue/sun-gold tint instead of a leftover dark-mode value), and gave body three soft, fixed-position radial gradients using those tokens
- frontend/src/App.css — updated .panel, .kpi-card, .stat-card to a translucent background, backdrop-filter: blur(16px) saturate(160%) (with the -webkit- prefix), a low-alpha border, and an inset top highlight — the fixed ambient gradients were added specifically because a frosted effect needs real visual variation behind it; blurring a flat solid color is invisible

---

## From an earlier chat, continued (session 3)

### Column mapping badge contrast + chart axis labels
- frontend/src/App.css — Fixed .mapping-flag badge (added font-weight: 600, border: 1px solid var(--amber)) — thin default-weight light-gray text on near-black background was nearly invisible after an earlier B&W theme pivot stripped its definition
- frontend/src/components/AnalysisChartV2.jsx — Added a Y-axis label to scatter charts (previously only X had one) and repositioned the X-axis label outside the plot area — chart had no Y-axis label at all, and the X-axis label overlapped the tick numbers

### Statistical significance on correlations
- app/correlation_center.py — Added p-value, sample size (n), significance flag, strength label, and caveat text per correlation pair via scipy.stats.pearsonr with a manual t-distribution fallback — a raw r-value alone doesn't show whether a relationship is statistically reliable or could be noise from a small sample
- app/main.py — Added _serialize_correlation_pair helper, wired the new fields into the API response
- requirements.txt — Added scipy>=1.11
- frontend/src/components/CorrelationCenter.jsx — Display p-value/n in callouts and list rows, show caveat badges

### Multicollinearity (VIF)
- app/correlation_center.py — Added analyze_multicollinearity() using least-squares-based VIF — two measures can look independent pairwise but still be redundant once every other measure is accounted for
- app/main.py — Wired VIF results into the response
- frontend/src/components/CorrelationCenter.jsx, frontend/src/App.css — VIF display with severity badges

### Excel export
- frontend/src/exportReport.js (new) — Client-side multi-sheet .xlsx generation via SheetJS — no backend involvement needed, consistent with the app's stateless design
- frontend/src/App.jsx, frontend/src/App.css — Export button

### PDF export
- app/pdf_report.py (new) — Server-side PDF generation via reportlab; caught and fixed a real bug during the build (long text overflowing into adjacent table columns, since reportlab tables don't auto-wrap plain strings — fixed by wrapping cell text in Paragraph objects)
- app/main.py — New /api/export/pdf endpoint, stateless (frontend sends back the analysis JSON it already has)
- frontend/src/api.js — exportPdf function

### Export dropdown menu
- frontend/src/components/ExportMenu.jsx (new) — Single "Export ▾" button replacing two separate buttons, opens a dropdown with Excel/PDF options — requested directly by user for cleaner UI

- frontend/src/App.jsx, frontend/src/App.css

### Light/dark theme toggle
- frontend/src/components/ThemeToggle.jsx (new) — Animated sun/moon switch matching a reference image the user provided
- frontend/src/index.css — Full light theme CSS variable block
- frontend/src/components/AnalysisChartV2.jsx — Chart color palette switched to CSS variables so charts also re-theme

- frontend/src/components/TopBar.jsx, frontend/src/App.css

### Scatter chart legend collision fix (regression from the earlier axis-label fix)
- frontend/src/components/AnalysisChartV2.jsx — Moved the scatter chart legend to top-right — the X-axis label (moved outside the plot earlier) was overlapping Recharts' legend, garbling text like "South"/"Sales"

### Export button / theme toggle click-overlap fix
- frontend/src/App.css — Increased .app-main-area top padding (40px → 80px) — the Export button rendered underneath the fixed topbar, and since the topbar had a higher z-index, clicks meant for Export were being captured by the theme toggle instead

### Messy-CSV crash fix
- app/main.py — Added SafeJSONResponse/_sanitize_json to convert stray NaN/Infinity floats to null globally — a real uploaded file (Retail_Sales_Data_Set.csv) with mostly-empty columns produced NaN values that crashed JSON serialization entirely, returning an unparseable "Internal Server Error" to the frontend

### missing_by_column shape bug fix
- app/pdf_report.py, frontend/src/exportReport.js — Fixed both exports to treat missing_by_column as a list of {column, missing_pct} objects, not a dict — wrong assumption made when originally building the exports, only surfaced once tested against a file with actual missing values

### Usable data quality score
- app/data_quality.py — Added usable_quality_score/usable_column_count/total_column_count, computed only over columns actually used in analysis — a file can carry many empty/junk columns that tank the raw score without meaning the real data is unreliable
- app/main.py — Wired into response

- frontend/src/components/DataQualityCenter.jsx, frontend/src/App.css
- app/pdf_report.py, frontend/src/exportReport.js — Added the new score to both exports

### Junk-column-as-measure bug, instance 1 (v2 pipeline)
- app/understanding.py — Added _is_usable_column() completeness guard to the measure/dimension selection loops — a column matched by name but 99%+ empty was still being selected as a real measure

### Junk-column-as-measure bug, instance 2 (legacy pipeline)
- app/column_detector.py — Added the same completeness guard to _exact_and_substring_matches() and the dtype-fallback loop — this pipeline feeds the sidebar's "$X revenue" figure, which was showing a wrong number computed from a near-empty column

### Junk-column-as-measure bug, instance 3 (domain detection)
- app/understanding.py — Filtered domain_scoring_roles to usable columns only before calling detect_domain() — a column that was 97% empty but named e.g. "diagnosis" could swing the entire dataset's domain classification to "healthcare" at full confidence

### Trend forecasting
- app/forecasting.py (new) — Linear regression forecast over monthly trend data, gated behind an R² ≥ 0.3 threshold and a minimum 6 months of history; includes detection and exclusion of a likely-incomplete final period (caught via testing — a partial last month was producing a misleading downward spike before the forecast projection)
- app/main.py — Forecast attachment loop after analysis execution
- app/executor_v2.py — Exposed column/date_column fields needed by forecasting and later filtering
- frontend/src/components/AnalysisChartV2.jsx — Dashed line rendering for forecasted points, "projected" tooltip label
- frontend/src/components/AnalysisExplorerV2.jsx, frontend/src/components/IntelligentDashboard.jsx — Forecast caveat note display

- frontend/src/App.css

### Weak-points junk-column bug (junk-column bug, instance 4)
- app/weak_points.py — Filtered missing_data() to only flag columns in profile.measures/dimensions — found via a real generated stress-test dataset's PDF report, where "The Driver" (a key narrative slot) was showing a notice about an empty junk column instead of the genuinely interesting discount-loss finding

### Tooltip contrast fix, round 2
- frontend/src/App.css — .tooltip-label color changed from var(--text-muted) to var(--text) — an earlier fix only corrected the tooltip's value line, missed that the label line was still low-contrast; also increased .app-main-area padding-top further (80px → 100px) for more breathing room

### Requirements.txt hardening
- requirements.txt — Added explicit pydantic>=2.0 and starlette>=0.35 — both were imported directly but only present transitively via FastAPI; verified in a clean venv that this wasn't an active bug, added anyway as good practice

### Measure-role fallback fix
- app/understanding.py — Added a fallback pass so any numeric column with real, usable data becomes a measure even if its semantic role isn't in the hardcoded MEASURE_ROLES list — found via a synthetic 82-column stress test where 25 legitimate numeric columns had zero measures; also revealed Quantity had never been usable as a measure in the user's own clean sales demo the whole time

### Date misclassification fix
- app/semantic_roles.py — Added a minimum-average-length guard before attempting date parsing in _dtype_fallback() — a column of short codes like "M1"/"M2"/"M3" was being misclassified as a DATE column because dateutil's lenient parser is too permissive on short strings

### 150K-row performance fix
- app/column_detector.py — Memoized _is_usable_column() (computed once per column via a usable_cols set instead of redundantly inside nested role×hint×column loops); replaced full-column pd.to_datetime() date-detection scans with a 1000-row sample in both column_detector.py and app/semantic_roles.py — a 150K-row file took 4.59s end-to-end, traced to the date-detection heuristic scanning every value in every unmatched text column; fixed to ~2.5–2.8s with identical output verified

### Manufacturing domain
- app/semantic_roles.py — New roles: DEFECT_RATE, DOWNTIME, UNITS_PRODUCED, MACHINE, SHIFT, PRODUCTION_LINE
- app/understanding.py — Added these to MEASURE_ROLES/DIMENSION_ROLES with correct aggregations; also fixed a bug found while building this — STORE/SUPPLIER/WAREHOUSE had been referenced in RetailAnalyzer but never actually added to DIMENSION_ROLES, meaning the Retail domain's store-level breakdown could never have worked since Retail was added
- app/domains.py — Manufacturing signal weights

- app/analyzers/manufacturing_analyzer.py (new), app/analyzers/registry.py

### Marketing domain
- app/semantic_roles.py — New roles: CAMPAIGN, CHANNEL, IMPRESSIONS, CLICKS, CTR, CONVERSION_RATE, CPC, ROAS, AD_SPEND
- app/understanding.py — Added to MEASURE_ROLES/DIMENSION_ROLES
- app/domains.py — Marketing signal weights

- app/analyzers/marketing_analyzer.py (new), app/analyzers/registry.py

### README screenshots
- README.md — Added a Screenshots section using real app screenshots the user shared, fixed a stale domain list in the intro paragraph
- docs/screenshots/*.png (new) — 4 curated images

### Numeric coercion fix
- app/main.py — Added _coerce_mostly_numeric_columns(), applied at file load — a column with 90%+ real numeric values but a few stray placeholder strings (e.g. "F") was being read entirely as text, silently excluding it from every measure/correlation/VIF check; found via a real uploaded YouTube dataset (train.csv) where views/likes/dislikes/comment were all invisible to analysis

### Revenue "guessed" confidence fix
- app/column_detector.py — Tagged the blind "pick the biggest numeric column" revenue fallback with a distinct "guessed" confidence level, separate from genuine "inferred" matches
- frontend/src/components/MappingSummary.jsx — "BEST GUESS" badge, counted in the low-confidence flag
- frontend/src/components/Sidebar.jsx — Suppressed the "$X revenue" sidebar stat when confidence is "guessed" — the numeric coercion fix had changed which column got picked for this blind guess, causing the sidebar to show a wildly wrong ($10.7 billion) figure for a dataset with no real revenue concept at all

### Interactive filtering
- app/filtering.py (new) — Builds a compact row-level payload (date + dimension + measure columns only) shipped once alongside analysis results, capped at 100K rows
- app/main.py, app/executor_v2.py — Wiring, exposed column/date_column per analysis
- frontend/src/filterUtils.js (new) — Client-side filter and re-aggregation logic, verified to produce identical output to the backend's own computation
- frontend/src/components/FilterBar.jsx (new) — Date range + per-dimension multi-select filters

- frontend/src/App.jsx, frontend/src/App.css
- frontend/src/api.js — exportPdf updated to strip filterable_data before sending — the PDF generator never reads it, and it could be a multi-megabyte payload on large datasets

### Global search
- frontend/src/searchUtils.js (new) — Flat searchable index over findings, weak points, story beats, chart titles/reasoning, and correlations
- frontend/src/components/SearchBar.jsx (new) — Live search dropdown with click-to-jump
- frontend/src/components/AnalysisExplorerV2.jsx — Added jumpTarget prop to drive section/analysis selection since the Explorer only renders one chart at a time
- frontend/src/components/FindingsPanel.jsx, WeakPointsPanel.jsx, StoryMode.jsx, CorrelationCenter.jsx — Added stable anchor IDs for scroll-to-and-highlight

- frontend/src/App.jsx, frontend/src/App.css

### Manual column remapping
- app/main.py — Added column_overrides form field to /api/analyze, LEGACY_ROLE_TO_V2_ROLE translation table so one correction propagates to both the legacy and v2 pipelines consistently; kept the "Not used in analysis" list consistent with overrides
- app/understanding.py — Added role_overrides parameter to understand_dataset()
- frontend/src/api.js — analyzeFile accepts columnOverrides
- frontend/src/App.jsx — handleRemapColumn, persisted per-session
- frontend/src/components/MappingSummary.jsx — Rewritten with an inline "change" dropdown per row, new "SET BY YOU" badge

- frontend/src/App.css

### Sample dataset gallery
- frontend/public/sample-healthcare-data.csv, sample-manufacturing-data.csv (new) — Synthetic datasets, verified to detect their domains at full confidence
- frontend/src/api.js — SAMPLE_DATASETS, loadSampleFile
- frontend/src/components/SampleGallery.jsx (new) — 3-card gallery replacing the single "Try Demo" button

- frontend/src/App.jsx, frontend/src/App.css

### Sample gallery deployment bug fix
- Moved the two new sample CSVs from app/static/ into frontend/public/ — they were placed in a folder meant to be wiped and rebuilt on every deploy, following bad instructions given for the copy step; frontend/public/ (where demo-sales-data.csv already lived) is auto-bundled by Vite on every build, verified by replicating the user's exact PowerShell deploy sequence

### Pivot / cross-tab explorer
- app/analysis_planner.py — Added column2 field to AnalysisSpec, "pivot" entries in IMPORTANCE_BASE/TYPE_TO_SECTION, and planning logic crossing the two best chartable dimensions with the primary measure
- app/executor_v2.py — Added _compute_pivot(), capped to top-8 values per dimension, missing combinations return null rather than a misleading zero
- frontend/src/components/AnalysisChartV2.jsx — Generalized the existing correlation-matrix HeatmapView to also handle rectangular pivot grids with an independent row/column derivation and a sequential (vs. diverging) color scale

- frontend/src/App.css

- Not shipped in this chat: Segmentation/clustering (#4 on the feature menu) was being investigated when the sandbox reset mid-build; no code was written before the conversation ended. (It did get built later — see the Clustering entry above, from a different chat.)

---

## 2026-09-24 — Sophistication round: deepening 5 existing features
Five ideas, picked because they made existing modules smarter rather
than adding new standalone ones — the brief was "the feature breadth
is already substantial, so sophisticate what's already there."

**1. Seasonality-adjusted forecasting** — `forecasting.py` used to fit
a plain straight line through the data even when there was an obvious
yearly wobble in it, while `seasonality.py` ran completely separately
and never fed into it. Now `forecast_trend` deseasonalizes first (using
`seasonality.py`'s own decomposition), fits the trend on the clean
signal, and adds the right seasonal offset back onto each projected
month. Falls back to the original plain-linear behavior unchanged when
no significant seasonal pattern is available.
**Files:** `app/forecasting.py`, `app/seasonality.py`, `app/main.py`,
`tests/test_forecasting.py`.

**2. Confidence bands on the forecast** — the bootstrap machinery
already existed in `confidence_intervals.py` for KPIs but was never
extended to the forecast's own projected points. Each projected point
now carries a rough 95% plausible range (residual bootstrap — resample
residuals and refit for parameter uncertainty, plus a fresh residual
draw per point for prediction uncertainty), shown as a shaded band
behind the dashed forecast line instead of a single bare line that
invites more confidence than a linear extrapolation deserves.
**Files:** `app/forecasting.py`, `tests/test_forecasting.py`,
`frontend/src/components/AnalysisChartV2.jsx`.

**3. Partial correlations** — new `app/partial_correlation.py`.
Answers "is X still correlated with Y once you control for Z?" for
both numeric controls (linear residualization) and categorical
controls (within-group demeaning/ANCOVA-style) — catches confounds
that `simpsons_paradox.py` alone doesn't, since that module only ever
checks categorical splits and only flags a full sign reversal in every
subgroup; this one also handles numeric controls and reports a
gradient (robust / partially explained / mostly explained / reverses)
rather than requiring an all-or-nothing flip.
**Files:** `app/partial_correlation.py` (new), `app/main.py`,
`tests/test_partial_correlation.py`,
`frontend/src/components/PartialCorrelationsPanel.jsx` (new),
`frontend/src/components/DeepDivePanel.jsx`, `frontend/src/searchUtils.js`,
`frontend/src/exportReport.js`.

**4. Statistically-gated weak points** — every weak point in
`weak_points.py` that makes a comparison or percentage claim (6 of 7
detectors — `missing_data` is a fact about the whole dataset, not a
sample estimate, so it's deliberately left alone) now re-checks itself
by resampling the same rows it came from, via a new general-purpose
`bootstrap_metric_significance()` added to `confidence_intervals.py`.
A finding that doesn't reliably clear its own flagging threshold gets
its priority knocked down a notch (and its score cut) plus a
plain-language caveat; one that does holds up gets a confirmation
note. No jargon ("confidence interval", "bootstrap", "p-value") leaks
into the user-facing text — "checked this by reshuffling the data
thousands of times" says the same thing in plain terms.
**Files:** `app/confidence_intervals.py`, `app/weak_points.py`,
`app/main.py`, `tests/test_weak_points_significance.py`,
`frontend/src/components/WeakPointsPanel.jsx`.

**5. Risk-scored retention** — new `assess_retention_risk()` in
`cohort_analysis.py`, alongside the existing cohort-curve function
rather than replacing it. Learns each dataset's own typical return gap
(median time between consecutive visits, not a hardcoded "30 days")
and flags any entity overdue by 1.5x (medium risk) or 3x (high risk)
— "who's about to churn," which the aggregate retention curve alone
can't show. Verified against synthetic data with 50 regular customers
and 10 deliberately lapsed ones: it recovered the right typical window
and flagged exactly the 10 lapsed customers, no false positives among
the regulars.
**Files:** `app/cohort_analysis.py`, `app/main.py`,
`tests/test_retention_risk.py`, `frontend/src/components/CohortsPanel.jsx`.

## 2026-09-25 — Readable chart legends
Recharts colors each legend label's text to match that item's own
swatch color by default — fine for a couple of bright accent lines,
unreadable once you're pulling from the app's muted multi-hue palette
(a 6-slice donut had some labels nearly invisible against the dark
background). Fixed with a new shared `ReadableLegend.jsx`: swatch stays
colored per segment, but the label text itself always uses the theme's
normal readable color. Wired into the donut/pie chart, the grouped
scatter plot, and the trend line chart — the three places a Recharts
legend was used.

**Files:** `frontend/src/components/ReadableLegend.jsx` (new),
`frontend/src/components/AnalysisChartV2.jsx`,
`frontend/src/components/TrendChart.jsx`.

## 2026-09-27 — Navigation: Escape and logo now go home, GitHub link fixed
Pressing Escape didn't do anything useful inside the app before,
and there was no way to get back to the landing/upload screen once
you'd opened a file except removing every session. Added a global
Escape listener (skipped while typing in a text field, so it doesn't
clobber an in-progress filter) and made the sidebar's DATALENS mark a
real clickable button — both now return to the landing view. That
required one real fix, not just a new button: the landing hero
previously only rendered when there were zero uploaded sessions at
all, so "go home" while you still had files open had nowhere to go.
Changed the condition to key off "no active session" instead, so the
landing view shows correctly with your previous uploads still sitting
in the sidebar. Also pointed the top bar's GitHub link at the actual
developer's profile instead of the leftover placeholder URL.

**Files:** `frontend/src/App.jsx`, `frontend/src/App.css`,
`frontend/src/components/Sidebar.jsx`,
`frontend/src/components/TopBar.jsx`.

## 2026-09-27 — Started this change log
Set up this file. From here on, every update gets a short entry
appended below — what changed and why, in plain language, plus the
files touched — instead of having to reconstruct project history from
memory after the fact.

**Files:** `CHANGELOG.md` (new).

## 2026-09-27 — Change log entries now list files touched
Added a "Files:" line to every entry above (retroactive ones marked as
reconstructed-not-guaranteed-complete; everything from here on is
exact, straight from the actual edits made).

**Files:** `CHANGELOG.md`.

## 2026-10-01 — Merged real history from 3 old chat sessions
Replaced the thin, memory-based "Phase 1 / Phase 2 / Phase 3 / Polish
round" placeholder with real history pulled directly out of three old
chat sessions where the project was actually built — covering
everything from the original Excel/SQL/Power BI dashboard through the
DataLens rename, the domain-aware rebuild, and most of the later
feature rounds (clustering, seasonality, anomaly detection, Simpson's
paradox, Benford's Law, cohorts, confidence intervals, correlation
significance/VIF, filtering, search, the sample gallery, the pivot
explorer, and a long list of real bugs found and fixed along the way).
Cleaned up some line-wrap formatting artifacts from the raw dump by
hand rather than trusting a blind find-and-replace.

**Files:** `CHANGELOG.md`.

## 2026-10-01 — Fixed: the old-chat merge had deleted this chat's own "Sophistication round" entry
The merge above replaced an entire block of the file in one shot,
which — on top of the intended placeholder content — also wiped out
the real "Sophistication round" entry documenting the 5-feature round
from earlier in this same chat (seasonality-adjusted forecasting,
confidence bands, partial correlations, statistically-gated weak
points, risk-scored retention). That was never old-chat history to
begin with, so it should never have been touched. Restored it as its
own dated entry in the right chronological spot, ahead of "Readable
chart legends."

**Files:** `CHANGELOG.md`.

## 2026-10-02 — Custom pivot / ad-hoc query builder ("Ask Your Own Question")
First of the "new territory" batch (ideas that don't overlap anything
already in `app/`, as opposed to the earlier round that only
sophisticated existing modules). Until now the only way to see a
measure-by-dimension breakdown was whichever ones `analysis_planner.py`
auto-picked for "Key Analyses" — if you wanted "average Profit by
Region" and the planner hadn't already picked that exact combination,
there was no way to get it. New panel lets you pick any measure, any
aggregation (sum/average/count), and up to two dimensions (a cross-tab)
and see the result instantly.

The nice part: no new backend endpoint at all. `app/filtering.py`
already ships a compact row-level `filterable_data` payload (every
measure + every chartable dimension) alongside the analysis, originally
built for the client-side filter feature — this just reuses the exact
same data, computing the aggregation in the browser
(`runCustomQuery()` in `filterUtils.js`, mirroring
`executor_v2.py`'s `_compute_pivot`/`_compute_distribution_sum` logic
including the same "cap to the top 8 most frequent values per
dimension, by row count" rule for cross-tabs). It also respects
whatever filters are currently active on the dashboard, same as every
other filter-reactive panel. Results render through the existing
`AnalysisChartV2` component by building a synthetic analysis object
client-side — a custom query looks exactly like an auto-picked one of
the same shape, right down to using the same chart-type rules
(`chooseQueryChartType()` mirrors `analysis_planner.py`'s
`choose_chart_type`: donut for a handful of categories, treemap past
15, bar otherwise, heatmap for two dimensions).

Sanity-checked the aggregation logic directly in Node against a small
synthetic table (sum/avg/count, one dimension and two, including a
cross-tab cell with no matching rows correctly coming back `null`
rather than a misleading 0) before wiring it into the UI.

**Files:** `frontend/src/filterUtils.js`,
`frontend/src/components/QueryBuilderPanel.jsx` (new),
`frontend/src/App.jsx`, `frontend/src/App.css`.

## 2026-10-02 — Relational join across uploaded files ("Join two files…")
Second of the "new territory" batch. Until now, multi-file support was
"Combine" (stack same-shaped files' rows — two months of the same
export) and "Compare" (two independent analyses side by side). Neither
handles what real exports actually look like most of the time:
`orders.csv` + `customers.csv` + `products.csv` — differently-shaped
files that relate to each other through a shared ID column. This adds
that third option.

New `app/relational_join.py`: `detect_join_key()` finds the shared key
between two uploaded files automatically, requiring BOTH signals at
once before trusting a column as a real join key — the column name
matches (normalized), AND the values actually overlap meaningfully AND
the column is close to one-value-per-row on at least one side. That
last check is what stops a shared low-cardinality column (both files
happen to have a "Region" column with the same four values) from being
mistaken for a real relational key — tested explicitly, since joining
on something like that would fan out into a many-to-many mess instead
of attaching one record to another. `join_dataframes()` then left-joins
from whichever side turns out to be the "many"/fact side (lower
uniqueness on the key — e.g. orders, one row per sale) onto the
"one"/dimension side (e.g. customers, one row per person) — every fact
row survives even with no match, rather than silently dropping
unmatched orders — and any column name that exists in both files gets
suffixed with "(filename)" instead of pandas' opaque default `_x`/`_y`
collision handling.

New `/api/analyze-joined` endpoint runs the merged table through the
exact same `_full_analyze_from_df` pipeline as a normal single-file
upload — every KPI, correlation, and weak point gets computed on the
real joined rows, not approximated. Returns a 400 with a plain-English
explanation when no real key is found, suggesting Combine instead if
the two files are actually the same shape.

Frontend: new "Join two files…" mode in the sidebar, same selection
UX as Compare (pick exactly two files, capped), plus a banner on the
resulting dashboard showing exactly what got matched in plain language
("Joined orders.csv to customers.csv on `Customer_ID` — 892 of 902
rows matched (98.9%), 10 kept with blank fields from the unmatched
side") rather than a silent merge with no explanation of what happened.

**Files:** `app/relational_join.py` (new), `app/main.py`,
`tests/test_relational_join.py` (new), `tests/test_api_endpoints.py`,
`frontend/src/api.js`, `frontend/src/App.jsx`,
`frontend/src/components/Sidebar.jsx`.

## 2026-10-03 — Changepoint / structural break detection
Third of the "new territory" batch. `forecasting.py` and
`seasonality.py` both assume the series moves smoothly — a gradual
trend, a repeating calendar pattern. Neither is built to notice a
sudden, one-time jump: a price change, a policy shift, a broken data
pipeline. A break like that just got averaged into the trend line
instead of called out. New `app/changepoint.py` fills that specific
gap.

The core idea: for every plausible place to split the series into a
"before" and "after", fit a separate straight line to each side and
measure the gap between where the left side's own line would land
right at the boundary and where the right side's own line starts
there — a big standardized gap means something changed abruptly right
there; a small one means the series was already headed that way on
its own trend. Comparing LOCAL lines at each candidate boundary is
what makes this a genuine break detector instead of just a trend
detector with extra steps — a smoothly growing series has ~zero gap
everywhere, while a sudden jump shows a large one exactly where it
happened, trend running through it or not.

Two real bugs caught and fixed while building this, both through
direct testing rather than assuming the math was right:
1. **False positive on an ordinary gradual trend.** An early version
   just compared segment means directly, which flagged the back half
   of ANY smoothly growing series as "a break" — splitting late in a
   climb naturally shows a mean gap just because the back half is
   bigger. A next attempt detrended the whole series with one global
   line first, which fixed that case but broke pure step changes
   instead (a single straight line fit through flat-then-flat data
   compromises between the two levels and smears/shifts the detected
   break date). The local-line-discontinuity approach above was what
   actually got both cases right at once — verified directly: pure
   noise → nothing found, gradual trend → nothing found, a clean step
   → found at the exact right month, a step on top of an ongoing trend
   → still found at the exact right month.
2. **4.4 seconds per call.** The first working version fit two
   `np.polyfit` lines (Python loop, one per candidate split) inside a
   1000-draw permutation test — measured at 4,369ms for 60 months of
   data, unacceptable for an HTTP request. Simple linear regression
   has a closed form, so rewrote the whole scan as cumulative-sum
   array math (one vectorized pass scores every candidate split at
   once, for the real data and every permutation draw) — down to
   ~73ms for 60 months, ~79ms for 120 months, same results verified
   against the original on every test case.

Whether the best split found is significant at all is judged with a
permutation test (shuffle, rerun the same search, see how often
shuffled data would produce as strong a "break" as the real one) —
same "resample and see how often this could happen by chance" idea
`confidence_intervals.py` and `weak_points.py` already use, applied to
a different kind of claim. Seasonality-aware the same way
`forecasting.py` is: given a real seasonal pattern, the scan runs on
the deseasonalized series first, so a predictable Dec→Jan swing never
gets mistaken for a structural break — verified directly too: without
deseasonalizing, a big seasonal cliff got detected as the "break"
instead of the real one; with a correct seasonal_by_month supplied,
the true break date was recovered.

Surfaced as an annotation on the existing trend chart (a dashed
reference line plus a plain-language caption), the same way
`forecast_note` already is, rather than as a separate duplicate chart
card — shows up right where the trend is already being looked at, in
both Key Analyses and the Explorer.

**Files:** `app/changepoint.py` (new), `app/main.py`,
`tests/test_changepoint.py` (new), `tests/test_api_endpoints.py`,
`frontend/src/components/AnalysisChartV2.jsx`,
`frontend/src/components/IntelligentDashboard.jsx`,
`frontend/src/components/AnalysisExplorerV2.jsx`.

## 2026-10-04 — Segment-level forecasting
Fourth of the "new territory" batch. `forecast_trend` only ever ran on
the overall aggregate — one line for the whole dataset. That hides
exactly the thing worth knowing: not "is the business trending down,"
but "which PART is trending down, and is anything actually
recovering." Two segments heading in opposite directions average out
to a flat-looking overall line that says nothing useful.

New `app/segment_forecast.py`: runs the exact same `forecast_trend`
(seasonality-aware, confidence bands included) independently on each
of the top few segments of the dataset's most relevant dimension —
same "top N by volume" pattern `weak_points.py` and
`cohort_analysis.py` already use, and reused the dimension-priority
ranking the domain analyzer plugins already compute
(`detect_priority_dimensions()` — headline roles first) rather than
inventing a new "which dimension matters most" heuristic. A segment
whose own history is too thin or too noisy to forecast confidently is
left out rather than shown with a misleading projection — the same
gate `forecast_trend` already applies to the overall trend, just
applied per segment here too. Verified directly: a synthetic dataset
with one declining category, one growing category, and one flat/noisy
category correctly came back with the first two flagged in opposite
directions and the noisy one correctly excluded.

Surfaced as a new "Segment Forecasts" chart in the Explorer — one
line per segment on a shared axis, a shared "Forecast →" reference
line where the projected portion begins, and a plain-language
direction summary per segment below the chart (↑/↓ arrows, colored by
direction). Reused `ReadableLegend` (from the chart-legend readability
fix) for the per-segment legend and a small dedicated multi-series
tooltip, since the existing single-series `ChartTooltip` only handles
one value at a time.

**Files:** `app/segment_forecast.py` (new), `app/main.py`,
`tests/test_segment_forecast.py` (new), `tests/test_api_endpoints.py`,
`frontend/src/components/AnalysisChartV2.jsx`.

## 2026-10-05 — Snapshot / drift comparison across repeat uploads
Fifth of the "new territory" batch. The backend genuinely stores
nothing, which is a real privacy guarantee but also meant there was no
way to answer "how does this month's export compare to last month's"
without manually re-running everything side by side. This adds that,
entirely client-side — the "nothing stored" guarantee never gets
touched, because none of it leaves the browser.

New `frontend/src/snapshotUtils.js`: a "snapshot" is a lightweight
fingerprint of one analysis — column list, row count, each measure's
sum/avg, and the weak points found — never the raw rows. Saved to
`localStorage`, keyed by a hash of the sorted column list, so saving a
newer version of the "same" dataset shape overwrites the previous
snapshot for that shape rather than accumulating forever. On a new
upload, it looks for a saved snapshot whose columns substantially
overlap (exact match first, else the closest match above a 60%
Jaccard-overlap threshold, so adding or dropping a column or two
between exports doesn't break the match) and — if found — computes a
full diff: which measures moved and by how much, which weak points
got resolved/newly appeared/got worse/got better (by comparing
priority level, matched on the weak point's own problem text since
there's no stable ID), and which columns were added or dropped.

Sanity-checked the whole thing end to end with mocked
`localStorage` before wiring into React: a synthetic "January" export
followed by a "February" one with more rows, a grown measure, one
resolved issue, one new issue, and an added column — every single one
of those came back correctly in the computed diff, including the
fuzzy (not exact) column-match case and a separate check that a
genuinely unrelated dataset correctly matches nothing.

Frontend: "Save snapshot (for next time)" added to the export menu
(reuses the existing idle/saved/error button-state pattern the other
export actions already use). On a later matching upload, a dismissible
banner appears above Key Analyses — collapsed by default to a one-line
summary, expandable into the full diff (color-coded measure deltas,
resolved/improved/worsened/new weak points, added/removed columns).

**Files:** `frontend/src/snapshotUtils.js` (new),
`frontend/src/components/DriftBanner.jsx` (new),
`frontend/src/components/ExportMenu.jsx`, `frontend/src/App.jsx`,
`frontend/src/App.css`.

## 2026-10-07 — Story presentation / walkthrough mode
Sixth and last of the "new territory" batch. The Story panel was
already a good narrative, but it lives inside a scrolling dashboard —
fine for reading alone, awkward for handing findings to someone else
("scroll down to the third panel and look at the second paragraph").
This adds a "▶ Present" button on the Story panel that opens the exact
same beats as a fullscreen, click-through slideshow: one beat per
slide, large type, a progress indicator you can click to jump around,
Back/Next buttons, and keyboard control (arrow keys / space / enter to
advance, Escape to close). No new analysis at all — purely a different
way to deliver the existing `story_engine.py` output.

One real interaction to get right: the app already has a global
Escape-to-landing-page handler (added when Escape and the logo were
wired to go home). Pressing Escape to close the presentation shouldn't
ALSO navigate home underneath it. Event-ordering tricks
(`stopPropagation` and friends) don't reliably solve that when two
listeners sit on the same `window` target and fire in registration
order, so instead the presentation's open/closed state lives in
`App.jsx` itself and the global handler simply checks it first and
steps aside while presenting — one source of truth, no fragile
ordering. The presentation component handles its own navigation keys
only while it's mounted, so nothing leaks when it's closed.

Caught a repeat of an earlier mistake mid-build: used a `\u25B6`
escape directly in JSX text for the play icon, which JSX doesn't
interpret the way a JS string does (the same issue hit `DriftBanner`
last time) — swapped to the literal character before building.

**Files:** `frontend/src/components/StoryPresentation.jsx` (new),
`frontend/src/components/StoryMode.jsx`, `frontend/src/App.jsx`,
`frontend/src/App.css`.

## 2026-10-14 — Frontend test suite, end-to-end test, and CI
The backend had 123 tests; the frontend had none, and the recent frontend
logic (query builder, snapshot diff, join banner, story presentation) had
only ever been checked with throwaway Node scripts. A JSX unicode-escape bug
(`\u25B6` written in JSX text, which renders literally and builds clean) had
shipped twice. This adds three layers of tests and a CI workflow to run them.

**Backend / CI**
- First correction: I had told you the project already had a CI workflow. It
  doesn't — there is no `.github/` folder in the uploaded project (the old chat
  history says one was built; it may live only in your real repo). Wrote
  `.github/workflows/ci.yml` (pytest, Vitest + build, Playwright). **Check your
  real repo for an existing workflow before extracting, to avoid running the
  suite twice.**
- Building the CI exposed that the repo could not pass its own tests on a clean
  machine: `requirements-dev.txt` was missing `httpx2` (Starlette's TestClient
  fails at import without it) and `requirements.txt` was missing `pyarrow`
  (parquet upload, a shipped feature). Verified in a brand-new virtualenv:
  fails before, 123 pass after. Both added.
- `scripts/frontend_fixture.py` + `scripts/regenerate_frontend_fixture.py`
  capture a REAL `/api/analyze` response from a deterministic dataset, and
  `tests/test_frontend_fixture_contract.py` fails when the backend removes or
  retypes a field the frontend relies on (adding fields is allowed). This stops
  the mocked-frontend-tests-pass-against-a-shape-that-no-longer-exists failure.
- `app/main.py`: optional `DATALENS_STATIC_DIR` so end-to-end tests serve a fresh
  `frontend/dist` without overwriting `app/static` (default unchanged).

**Frontend (Vitest + Testing Library + jsdom)** — 233 tests across 17 files:
pure logic (`filterUtils`, `snapshotUtils` on real jsdom localStorage,
`searchUtils`, `findingsText`, `api` with mocked fetch), every new panel
rendered, and the entire `<App />` driven from the real captured response
(upload, dashboard, Present, Escape ordering, logo, typing guard, snapshot to
banner, query builder). A static scan fails the build on JS unicode escapes in
JSX text or attributes.
- Mutation-checked, not assumed: put the unicode bug back and confirmed the
  tests fail while `vite build` passes silently.

**Real defects the tests found (all in code from earlier rounds), fixed**
- Query Builder dropdowns had no accessible names (labels not tied to selects).
- Query Builder caption read "Count of records **of records**, by Category".
- Picking the same dimension for both axes produced a meaningless Region x
  Region heatmap (stale second selection).
- Query Builder kept stale selections when a dataset with different columns was
  loaded, showing "No rows match" on good data, and flashed an empty state on
  first paint. Selections are now derived rather than synced with an effect.
  (A first-paint test that passed on the buggy code was replaced with a
  server-render one that fails on it.)
- Extracted the inline join banner from `App.jsx` into `JoinBanner.jsx` so it
  can be tested.

**End to end (Playwright)** — one test: real Chromium against the real FastAPI
server serving the real build. Upload, charts actually draw, query builder,
Present, Escape closes only the walkthrough then goes home, logo, and no
console errors. Hermetic against third-party requests (the Google Fonts
stylesheet is the only external resource).

**Found, not fixed:** segment-level forecasting only tries the first-ranked
dimension; on the sales fixture that is Region (noisy), so it returns nothing
even though Category would have shown Furniture -15.6% / Technology +10.6%.

**Files:** `.github/workflows/ci.yml` (new), `requirements.txt`,
`requirements-dev.txt`, `.gitignore`, `README.md`, `app/main.py`,
`scripts/` (new, 3 files), `tests/test_frontend_fixture_contract.py` (new),
`frontend/package.json`, `frontend/package-lock.json`, `frontend/vite.config.js`,
`frontend/playwright.config.js` (new), `frontend/e2e/smoke.spec.js` (new),
`frontend/src/App.jsx`, `frontend/src/components/JoinBanner.jsx` (new),
`frontend/src/components/QueryBuilderPanel.jsx`, `frontend/src/test/` (new:
setup, helpers, fixtures, lint, captured response), and 17 `*.test.js(x)` files.
Also moved the 2026-10-01 "Fixed" entry back into chronological order.

## 2026-10-16 — Personal-data detection and a share/export guard

**Why:** the share link carries the full `v2` result, including the row-level
`filterable_data` and free-text top words, and the app is meant to be deployed
publicly. Nothing looked for personal data, so an email or Customer ID column
left the user's machine the moment they clicked "Copy share link".

**Detection (backend, `app/sensitive_data.py`)** — rule-based, no new
dependencies. Two independent signals per column: the header looks like a
personal field, and/or the values match a pattern (email, phone, Luhn-valid
card number, SSN / PAN / Aadhaar shapes, IPv4, name-shaped text). Agreement
between the two is "high" confidence; one signal alone is "medium" or "low".
Deliberate false-positive guards: value patterns run on text columns only (a
Sales column is never read as phone numbers), headers like "Phone Model" or
"Address Type" are ignored, and "Order ID" / "Row ID" / "Product ID" are not
personal while "Customer ID" / "Patient ID" are. The report holds column names,
kinds and rates, never a raw value, because it lives inside `v2`, which is
exactly what gets shared. It is attached as `v2.sensitive_data` for single,
combined and joined analyses; detection failing never fails an analysis.

**Guard (frontend)** — a collapsed banner on the dashboard, and a dialog on
Share link / Export HTML / Export PDF when unmasked findings exist. Three
outcomes: mask the ticked columns, continue as is, or cancel (nothing is
uploaded). Masking (`sensitiveUtils.js`) swaps real values for stable
placeholders ("Customer ID 7") in a *copy* of the result, in the row data and
in every other string (chart labels, findings text), so charts and filters
still work; masked numeric ID columns are removed from the row data. The
session's own data is never changed. Masking is client-side on purpose: all
three paths already go through `api.js` with a `v2` object, so one
implementation covers them with no backend change.

**Known limits:** heuristic, so it can miss things or flag harmless columns,
and the dialog says so. The guard is a UI check, not server enforcement: a
direct call to `/api/share` bypasses it. Numeric IDs are only replaced when
they are the whole string, never inside longer numbers.

**Files:** `app/sensitive_data.py` (new), `app/main.py`,
`tests/test_sensitive_data.py` (new), `frontend/src/sensitiveUtils.js` (new),
`frontend/src/components/SensitiveDataBanner.jsx` (new),
`frontend/src/components/SensitiveExportDialog.jsx` (new),
`frontend/src/App.jsx`, and three new `*.test.js(x)` files.

## 2026-10-16 — "Why did it change?" driver analysis

**Why:** `period_comparison.py` says the total moved and whether that is more
than chance; `changepoint.py` says when a break happened. Neither says which
part of the business the movement landed in, which is the first follow-up
question anyone asks ("sales fell 20%" → "where?").

**Backend (`app/drivers.py`)** — plain groupby arithmetic, no new statistics.
For each category column it splits a change into per-segment contributions
that add up *exactly* to the total, and reports where it landed, e.g.
"100% of the drop is Category=Furniture, mostly Region=West (88% of
Furniture's change)". Two comparisons are run when the data allows: the latest
month vs the one before (the same pair `period_comparison.py` tests), and the
stretch before vs after a detected break (`changepoint.py`'s own windows).
How the numbers are defined so they match the rest of the app: a summed
metric's window value is the mean monthly total; an averaged metric uses the
mean of monthly averages, split by each segment's weighted share of its month
(the one decomposition of an average that stays additive). Unequal windows
therefore compare monthly averages, never raw totals (9 months vs 3 months of
the same level is "no change", not a drop).
Things it deliberately handles rather than papers over:
- **Offsetting moves** (West +100, East −90): shares of a near-zero net would
  read as 2000%, so shares switch to share-of-total-movement and the headline
  says the segments are cancelling each other out.
- **A segment bigger than the whole change** (167%): said as "alone accounts
  for more than all of the drop, partly offset by the others".
- **A flat period** (under 1% change): says there is nothing to explain.
- **Drill-down** is one level only, and is skipped when the segment's own
  sub-moves cancel (found on the healthcare sample: it first printed "975% of
  Furniture's change", which is arithmetic noise, not a finding).
- Blank values stay their own "(blank)" segment so totals still add up.
It describes where a change landed, not why it happened, and the panel says so.
Wired into `_run_v2_pipeline` next to the changepoint it reuses, as
`v2.drivers`; when a break exists its headline is also attached as
`changepoint.driver_headline`.

**Frontend** — new "Why Did It Change?" panel in Deep Dive → Patterns: comparison
and dimension switchers (best split starred), a waterfall of the segment
changes, a per-segment list, and the caveats above. The waterfall is drawn from
zero in change units rather than as before/after totals, because a 40-unit move
on a 12,000 base would be an invisible sliver. The break's one-line driver
headline now sits under the red break warning in Key Analyses and the Explorer,
and the "Copy findings" text gets a WHY IT CHANGED line. Everything is plain
strings, so the personal-data masking added earlier scrubs it like any other
text in the result.

**Not done / known limits:** the panel reads the full dataset and, like the
Period Comparison and changepoint it builds on, does not re-compute under the
filter bar. Percentages in the break comparison are on raw values while the
break summary itself is seasonally adjusted when a seasonal pattern exists
(the panel says so).

**Found, not fixed (not caused by this change):** the project zip I received
has no `frontend/src/components/StoryPresentation.jsx`, though `App.jsx` imports
it, and `StoryMode.jsx` has no Present button, so `vite build` fails and 3 test
files fail (`App.test.jsx`, `StoryPresentation.test.jsx`, `StoryMode.test.jsx`).
The 2026-10-07 entry above says these were built, so the two files look lost or
reverted locally.

**Files:** `app/drivers.py` (new), `app/main.py`, `tests/test_drivers.py` (new),
`frontend/src/driverUtils.js` (new), `frontend/src/components/DriversPanel.jsx`
(new), `frontend/src/components/DeepDivePanel.jsx`,
`frontend/src/components/IntelligentDashboard.jsx`,
`frontend/src/components/AnalysisExplorerV2.jsx`, `frontend/src/findingsText.js`,
`frontend/src/driverUtils.test.js` (new), `frontend/src/components/DriversPanel.test.jsx`
(new), `frontend/src/findingsText.test.js`, and the regenerated frontend fixture
(`frontend/src/test/fixtures/analysis.json`, `analysis.csv`).

## 2026-10-16 — Restored the Story presentation mode (CI was red)

**What broke:** GitHub CI failed because `frontend/src/components/StoryPresentation.jsx`
was missing from the repo while `App.jsx` and its own test imported it, and
`StoryMode.jsx` had no Present button. That aborted `App.test.jsx`,
`StoryPresentation.test.jsx` and `StoryMode.test.jsx`, and `vite build` failed.
Neither the component, its styles, nor a compiled copy existed anywhere in the
checkout, so the 2026-10-07 work had been lost or reverted.

**Fix:** rebuilt both files from the existing tests (the spec that survived),
not from GitHub's suggested stub, which would have made the import resolve but
failed the real tests: a modal dialog ("Story presentation"), `n / total`
counter, Back (disabled on the first beat) / Next, Done on the last beat, dot
navigation ("Go to slide N"), Right/Space/Enter forward, Left back, Escape and
the close button to leave, click-to-advance except on the last beat, and a
keyboard listener that is removed on unmount. Space/Enter are ignored when a
button has focus so a focused Next does not skip a beat. `StoryMode.jsx` shows
"▶ Present" only when an `onPresent` handler is passed. Both use literal
characters (no `\u` escapes) and inline styles, since the original presentation
CSS is also gone.

**Result:** 22 test files / 298 tests pass and `npm run build` succeeds.
**Limits:** the look is a clean rebuild, not a pixel match of the original.
**Files:** `frontend/src/components/StoryPresentation.jsx` (restored),
`frontend/src/components/StoryMode.jsx`.

## 2026-10-17 — Robustness check: "does this hold without the outliers?"

**Why:** the bootstrap confidence intervals and gated weak points test sampling
noise. This tests a different failure mode: a result that is real for the data
in hand but is really about a handful of extreme rows (an average dragged by
three giant orders, a correlation that is one point in the corner of the
scatter). Resampling the same rows reproduces that every time, so an interval
cannot warn about it.

**Backend (`app/robustness.py`)** — re-runs the headline numbers (the same six
measures the KPI intervals cover) and the top eight correlations with extreme
rows set aside, and flags what moves materially or flips. "Extreme" is the
textbook Tukey fence (Q1 − 1.5×IQR to Q3 + 1.5×IQR), computed once per measure;
for a correlation a row is set aside if it is extreme in either column.
Correlations are recomputed with the Correlation Center's own `_correlate_pair`,
so the "full" side matches what is already on screen. Nothing new statistically.
Decisions worth knowing:
- **A summed KPI is judged by how much the extremes carry, not by the drop.**
  Removing rows from a total always lowers it, which proves nothing; "the 3
  extreme rows carry 38% of the total" does. An averaged KPI is compared
  directly (full mean vs trimmed mean). Material = average moves ≥10%, or
  extremes carry ≥20% of a total.
- **Correlation verdicts:** holds / weakens / strengthens (the extremes were
  hiding it) / loses significance / flips / unclear. Material = |Δr| ≥ 0.15,
  lost significance, or a sign reversal where both sides have |r| ≥ 0.1, so a
  wobble between +0.03 and −0.04 is not a "flip".
- **No strength-label rule.** First version also called a change material when
  r crossed a label boundary; clean synthetic data then raised a false alarm
  (r 0.702 → 0.687, "strong" → "moderate"). Removed: size of change only.
- **Skewed is not outlier-driven.** If more than 5% of rows fall outside the
  fences the measure is reported as "skewed" and never makes the overall verdict
  "sensitive". Found on the demo sales data: Discount flagged 63 rows (10.5%)
  and the average "moved 29%", but discount has real tiers (0 / 0.1 / 0.2 / 0.7),
  so those are legitimate values, not outliers. A sign flip or lost significance
  still counts however many rows were set aside.
- Columns with no spread (IQR 0, e.g. mostly zeros) are reported as such, not
  crashed on; too few rows left after trimming says "unclear" rather than guessing.
It sets rows aside to test sensitivity only; no other number in the app changes,
and the panel says extreme rows are not errors. Wired into `_run_v2_pipeline`
after the correlation analysis as `v2.robustness`.

**Frontend** — "Does This Hold Without the Outliers?" panel in Deep Dive →
Precision & Text, right after the confidence intervals. Overall verdict and
headline, then each number (full → trimmed, rows set aside) and each correlation
(r before → after), with material findings sorted first. "Copy findings" gets a
ROBUSTNESS line, but only when the result is sensitive.

**Limits:** like Period Comparison and Drivers it reads the full dataset and does
not re-compute under the filter bar. A fixed 1.5×IQR rule is a convention, not a
law: on very heavy-tailed data it flags many rows (hence the "skewed" outcome).

**Files:** `app/robustness.py` (new), `app/main.py`, `tests/test_robustness.py`
(new), `frontend/src/robustnessUtils.js` (new),
`frontend/src/components/RobustnessPanel.jsx` (new),
`frontend/src/components/DeepDivePanel.jsx`, `frontend/src/findingsText.js`,
`frontend/src/robustnessUtils.test.js` (new),
`frontend/src/components/RobustnessPanel.test.jsx` (new),
`frontend/src/findingsText.test.js`, and the regenerated frontend fixture.

## 2026-10-18 — "Show the code" export (pandas script)

**Why:** the app is rule-based, but from the outside it still looks like a
black box: an analyst sees "Sales by Region" and has no way to check how it was
made or carry on from it. Export → *Python script (pandas)* downloads a plain
script that reproduces what the dashboard did, so it can be read, verified and
continued in a notebook.

**What the script contains** (`app/code_export.py`, a fixed template per
analysis type, no LLM): loading the file the way the app does (encodings, JSON
flattening, the ≥90%-numeric coercion of columns with stray "N/A"s, and the
app's float32 precision); parsing the same date columns; the headline numbers;
then one groupby snippet per analysis (trend, by-category totals and counts,
cross-tabs, histograms, correlations, correlation matrix, outlier fences),
Key Analyses first, each mirroring `executor_v2.py`; and the filters that were
active at export time. Cells are marked `# %%` for VS Code / Jupyter, and a
`RESULTS` dict at the end is keyed by the same analysis ids the app uses.
Two switches at the top: `MATCH_APP_PRECISION` (default on, so totals match the
app to the last digit; the cost is float32-looking digits) and
`REMOVE_EXACT_DUPLICATES` (default off, because the app analyses every row as
loaded; only its separate "cleaned CSV" export drops duplicates).

**Filters reproduce the app's actual behaviour, not an idealised one:** the
dashboard only re-computes the trend and the by-category charts under the
filter bar, so the script applies filters to exactly those (`df_filtered`) and
leaves the other charts and headline numbers on the full data, with each
snippet labelled `(filtered)` or `(full data)`.

**Verified by running it.** `tests/test_code_export.py` executes the generated
script on the three sample datasets plus the frontend fixture and compares every
reproduced analysis and every headline number to what the app computed. That
caught two real differences while building it: the app's trend data includes
appended forecast months (the script is history only), and the app rounds its
headline estimates to 2 decimals. If the generator and `executor_v2.py` ever
drift apart, that test fails. Also tested: filters against an independent
re-implementation of `applyFilters`, the precision and duplicate switches,
coercion of messy numeric columns, and the endpoint.

**Safety:** column names, the file name, filter values, ids and titles all come
from the user's data, and a column called `a'); import os; ...` must not become
code. Names and values enter the script only through `repr()`, titles only as
single-line comments, and a test parses the output with `ast` and asserts the
only imports are json, pathlib, numpy and pandas.

**Not reproduced, and the header says so:** forecasts, k-means segments, anomaly
scoring, cohorts and the statistical tests (p-values, bootstrap intervals).
Analyses built from derived columns (e.g. cohort retention) are skipped and
counted. Not offered for combined, joined or comparison sessions, since those
merge several files and a one-file script would be wrong. The script covers
loading, cleaning and the groupbys, not the personal-data masking (it never
contains row data, so it needs no guard).

**Also:** `v2.profile` now carries `columns` and `date_columns` (names only, no
values) so the script knows what exists and what was parsed as a date.
New endpoint `POST /api/export/code`; `api.js` gets `exportCode` and
`serializeFilters` (Sets to arrays; null when nothing is filtered).

**Files:** `app/code_export.py` (new), `app/main.py`, `tests/test_code_export.py`
(new), `frontend/src/api.js`, `frontend/src/components/ExportMenu.jsx`,
`frontend/src/App.jsx`, `frontend/src/api.test.js`,
`frontend/src/components/ExportMenu.test.jsx`, `frontend/src/App.test.jsx`, and
the regenerated frontend fixture.

## 2026-10-19 — A/B and hypothesis-test mode ("Test a Hypothesis")

**Why:** everything else in DataLens is discovery: it looks at the data and says
what stands out. This answers the question people actually walk in with: *is
group B different from group A on this outcome?* Pick a group column, the two
groups, and an outcome. The test is chosen for you and the answer comes back as
an effect size, an interval and a plain-language verdict, not a bare p-value.

**Backend (`app/hypothesis.py`, `POST /api/hypothesis-test`)** — stateless; it
receives the two groups' values (the rows the dashboard is showing, so the filter
bar applies) and returns a result. An unusable question comes back as
`available: false` with a plain-language note, not as an error.
Which test, and why (the reason is returned and shown, never hidden):
- *Numeric outcome:* **Welch's t-test** (the p-value comes from the existing
  `period_comparison._welch_t_test`) when each group has ≥30 rows, or smaller
  groups that look normal; **Mann-Whitney U** when a group has <30 rows and fails
  a Shapiro-Wilk normality check. Effect size: Hedges-corrected Cohen's d, or the
  rank-biserial correlation plus the chance a random B row beats a random A row.
  Interval: Welch-Satterthwaite 95% interval for the mean difference, or a seeded
  bootstrap interval for the median difference. The *other* test is always run as
  a cross-check, and the verdict says when they disagree (usually outliers or
  skew deciding it, which ties in with the robustness check).
- *Categorical outcome (or a 0/1 flag):* **chi-square** when every expected count
  is ≥5; **Fisher's exact** for a 2×2 table with a smaller expected count.
  Effect size: Cramér's V. For a 2×2: the rate in each group, the difference with
  a Newcombe-Wilson interval (sound near 0% and 100%), and the relative risk.
  More than two outcome values: a mix comparison with the biggest gap named.
Deliberate limits: two groups at a time ("A vs B" is the question; a multi-group
test answers "is there any difference anywhere?"); rows are assumed independent
(said in every result: repeated customers make the p-value too optimistic); no
multiple-testing correction, since it is one question the person chose, and the
result warns that testing many pairs and reporting the best one inflates false
positives. Effect size and interval lead the verdict; the p-value does not.

**How it was checked** (`tests/test_hypothesis.py`, 50 tests): every number against
scipy or a hand calculation (the Welch interval equals scipy's exactly; Newcombe
built independently from scipy's Wilson intervals); **calibration**, which catches
a miswired p-value even when each unit test passes: with no real difference about
5% of 600 simulated tests come out significant (accepted 2.5–8.5%), with a real
effect >90% do and none point the wrong way, and the proportion test is calibrated
too; and a run over all three sample datasets. Edge cases: a tiny effect with a
huge sample is called "negligible", not important; a sign flip is surfaced; an
outlier that hides a real shift from the t-test produces a cross-check
disagreement warning; unusable inputs are explained, not guessed.

**Frontend** — new "Test a Hypothesis" panel under "Ask Your Own Question":
group column, A, B (each hides the other's pick), outcome, and a "rate of" picker
when the outcome is a category or 0/1 flag. It runs only when asked (never as a
dropdown changes) and shows an answer only while it still matches the question and
rows on screen; a slow earlier request cannot overwrite a newer one. The result
shows the verdict first, an interval graphic that always includes zero, the group
statistics, the p-value, effect size, cross-check, why this test, and collapsed
"things to keep in mind". Only the two groups' values are sent to the server.

**Wording fix found by reading real output:** a non-significant result first said
"a real difference of up to about 47 cannot be ruled out", which is lopsided for an
asymmetric interval (−47 to +5) and wrong for a very precise one. It now states the
whole range the data are consistent with.

**Re-issue.** The zip was re-issued once with a test-only cleanup: an `act()` warning from the
"Python script" App test is gone (the click now runs inside an async `act`). No behaviour changed.

**Files:** `app/hypothesis.py` (new), `app/main.py`, `tests/test_hypothesis.py`
(new), `frontend/src/hypothesisUtils.js` (new),
`frontend/src/components/HypothesisTestPanel.jsx` (new), `frontend/src/api.js`,
`frontend/src/App.jsx`, `frontend/src/hypothesisUtils.test.js` (new),
`frontend/src/components/HypothesisTestPanel.test.jsx` (new),
`frontend/src/api.test.js`, `frontend/src/App.test.jsx`.

## 2026-10-20 — Real-browser verification found a privacy leak and a legibility bug; docs and screenshots

I got a real Chromium running against the real server (an npm-packaged binary,
since Playwright's own download was blocked where I was working), ran the e2e
suite for the first time, and extended it. It found problems that passing unit
tests had hidden.

**Privacy leak in the share-link masking (fixed).** A browser test inspected the
request the "Mask" button actually sends and found real customer IDs still in it:
in the at-risk customer list (`cohorts.at_risk[].entity`, raw numbers) and as `y`
values of the scatter charts that plot the ID column. The first masking only
matched *string* values learned from the row data, so numbers were never touched,
and the unit tests built their own rows and never saw it. `maskV2` now also works
by structure: at-risk entities become stable placeholders; any chart that touches
a masked column is left out of the copy (unless it is a chart *by* a text column
whose values are known, where labels are pseudonymized); and aggregates that would
reveal an ID's range (cluster averages, intervals, robustness fences, outlier
summary, driver splits by the masked column) are dropped. Regression tests run
against the real captured analysis, including the case where the identifier is not
in the row data at all (the common case).

**Personal-data warning unreadable in the light theme (fixed).** A screenshot showed
the banner and dialog as dark text on a dark box. The components used CSS variables
the app does not define (`--panel-bg`, `--accent`, `--bg`), so dark fallbacks applied
while the text followed the light theme. Fixed in the banner, dialog, Story
presentation, hypothesis button and Story button to use the app's real variables
(`--surface`, `--border`, `--teal`, `--on-accent`, `--ink`). New e2e test computes
the real WCAG contrast ratio of the painted text in both themes. Checked by
reintroducing the bug: contrast 1.1 vs the required 4.5, test fails.

**Two more visual flaws only a screenshot shows (fixed).** The hypothesis interval
graphic stretched its point estimate into an ellipse (non-uniformly scaled SVG) and
barely showed zero; it is now positioned elements with a clear dashed zero line.
The driver panel's value column wrapped each segment onto four lines.

**New end-to-end tests (`e2e/features.spec.js`, 6 tests + the existing smoke):**
the hypothesis test (never runs on its own, only the two groups' values are sent, a
stale answer is dropped when the question changes); Export → Python script
(downloads the file, **runs it** with Python and checks its output); the
personal-data flow (banner, cancel uploads nothing and Escape closes only the
dialog, masking removes real ids from the actual request); the driver and
robustness panels; and contrast in both themes. Like the smoke test, any uncaught
exception or console error fails them.

**Docs:** README extended (feature list, screenshots, project structure, testing
section with counts and what the e2e suite covers) and `docs/CASE_STUDY.md` added.
Screenshots in `docs/screenshots/feature-*.png` are generated from the running app by
`e2e/screenshots.spec.js`, which is skipped unless `DATALENS_SCREENSHOTS=1`.

**Totals:** 257 backend tests, 391 frontend tests (26 files), 7 e2e tests.
**Files:** `frontend/src/sensitiveUtils.js` (+ test), the banner, dialog, Story
presentation, Story mode, hypothesis and drivers components, `frontend/src/App.test.jsx`,
`frontend/e2e/features.spec.js` (new), `frontend/e2e/screenshots.spec.js` (new),
`README.md`, `docs/CASE_STUDY.md` (new), `docs/screenshots/feature-*.png` (new).

## 2026-10-22 — Personal-data guard enforced on the server for share links

**Why:** the dialog that stops and asks before a share link is a UI step. Anyone
calling `POST /api/share` directly (a script, an integration, a future client that
forgets the dialog) skipped it, and a share link is the one place this app makes
data public: whoever holds the link can read the full result, including the
row-level data behind the filters. The case study listed this as the biggest gap.

**How it works (`app/share_guard.py`, wired into `/api/share`).** The server cannot
trust a caller's report of what is sensitive (it can simply be omitted), so it
re-derives what it can from the payload it actually receives:
1. *Values:* the row-level data is scanned with the same detector used at upload. A
   raw email in a row is found whatever the caller claims, and a claim of "masked"
   never suppresses a value-based finding.
2. *Column names:* names that suggest personal data (person identifiers, dates of
   birth, a person's name), including the at-risk customer list's entity column, are
   flagged unless the payload declares that column masked. This is the one place a
   caller's word is accepted: an identifier column is often absent from the rows and
   appears only as numbers elsewhere, where no pattern can be checked.
3. *Text:* every other string is searched for emails, US-style SSNs and card numbers
   (whole-string and Luhn-valid).
If anything medium or high confidence remains, the share is refused with **409** and
column names and kinds only. The response never contains a value, because an error
that echoed an email would itself be a leak. A caller proceeds by sending
`acknowledge_personal_data: true`, which is what the dialog's "Continue without
masking" now records. PDF and HTML exports are downloads to the same person, so only
share links are enforced.

**The guard checks what is being published, not what was uploaded.** A file with 300
unique email addresses shares fine: that is too many to become a chart category or a
row-level column, so the analysis never carries them (there is a test that pins
this). The upload-time banner is deliberately more cautious than the payload check.

**Bugs found while building it:**
- **A denial-of-service in my own scan.** The obvious email regex
  (`[A-Za-z0-9._%+-]+@...`) is quadratic on a long run of letters with no `@`. The
  existing "oversized payload" test hung for five minutes, which is how it was
  noticed. The scan now finds each `@` in linear time and examines a bounded window
  around it; the size limit is checked before anything is scanned; seven timing tests
  cover hostile inputs (8 MB of `x`, 5 MB of `@`, half-emails, long digit runs...).
- **A crash on malformed input.** A `filterable_data` that was a string instead of an
  object raised an `AttributeError`. Every nested access is now type-safe.

**Frontend.** `createShareLink` takes `{ acknowledge }` and sends the flag only when
true (an ordinary request is byte-for-byte unchanged); a 409 becomes a
`PersonalDataError` carrying the findings. When the server refuses, the app opens the
dialog again with what the *server* found, keeps any masking already applied, and
retries; findings with no column (an email in the text of the result) cannot be
masked, so the choice there is to continue or cancel. `maskV2` records masking of
columns the first scan never reported. Cancelling the second question uploads
nothing further.

**Verified:** 55 guard tests (including the timing and malformed-input cases) and a
real-server API test suite in the browser project (a caller that skips the UI is
refused; stripping the report or lying that a column is masked does not help; a
hostile 8 MB payload is refused in well under a second and the server keeps
answering). The UI loop is tested at the App level and in a real browser with the
server's first reply forced to a refusal. **Mutation-checked:** with the enforcement
switched off, the pytest and browser tests fail with "expected 409, received 200".
Totals: 312 backend, 407 frontend, 11 e2e tests.

**Limits:** it protects against accidents, not against someone determined to publish
data they already hold. It cannot verify a claim that an identifier column was masked
when its values appear only as numbers (it can verify that real values in the rows are
gone). Detection is heuristic. Chrome logs any 409 as a console error, so the one e2e
test that forces a refusal allows exactly that message.

**Files:** `app/share_guard.py` (new), `app/sensitive_data.py` (`classify_header`),
`app/share_cache.py` (`check_size`), `app/main.py`, `tests/test_share_guard.py` (new),
`tests/test_api_endpoints.py`, `frontend/src/api.js`, `frontend/src/sensitiveUtils.js`,
`frontend/src/App.jsx`, `frontend/src/components/SensitiveExportDialog.jsx`, their
tests, `frontend/e2e/features.spec.js`, `README.md`, `docs/CASE_STUDY.md`.

## 2026-10-24 — Windows fixes: test names, and output encoding in the exported script

Running `python -m pytest tests -q` on a Windows machine gave
`305 passed, 14 errors` with `ValueError: the environment variable is longer than
32767 characters`. CI (Linux) was green and so was my sandbox, so only a real Windows
run could show it.

**Cause.** The server-side-guard timing tests passed multi-megabyte strings as
`parametrize` values. pytest puts parameters in the test's name and stores the running
test's name in the `PYTEST_CURRENT_TEST` environment variable; Windows caps an
environment variable at 32,767 characters and Linux does not. 7 tests × (setup +
teardown) = the 14 errors. **Fix:** the hostile payloads are built inside the test from
small factories, with short explicit ids; the longest test name is now 259 characters.
**Guard:** `tests/conftest.py` fails collection on any OS if a test name exceeds 1,000
characters, naming the offender (verified by planting a bad test), so this cannot
silently return.

**Same class of bug, found by looking for it.** On Windows, Python output sent to a
pipe or file uses the legacy code page, so the exported script would stop with
`UnicodeEncodeError` on a column or value in a non-Latin script (the generated script
was pure ASCII for the sample data, which is why nothing had failed). The script now
sets `sys.stdout.reconfigure(errors="replace")` so such text shows as `?` instead of
stopping. The test runs the script with the Windows code page (`PYTHONIOENCODING=cp1252`)
on a dataset whose column and values are Japanese. A first version of this test passed
even with the fix removed (its data never printed non-Latin text, so it tested
nothing); it now fails with exactly the `charmap` error when the fix is taken out. The
script gains one import, `sys`.

**Files:** `tests/test_share_guard.py`, `tests/conftest.py`, `app/code_export.py`,
`tests/test_code_export.py`, `docs/CASE_STUDY.md`, `CHANGELOG.md`.

## 2026-10-25 — Deployment readiness: memory-safe upload cap, config, and a live-deployment check

**Why.** The app is meant to run publicly, and nothing had checked what a small hosted
instance can bear. Measured (single process, 9-column CSV): ~200 MB just to start; peak
memory 355 MB at 50,000 rows, 397 MB at 200,000 (13 MB), **619 MB at 500,000 (32 MB)**.
A free Render instance has 512 MB, so one ordinary-looking upload would kill it, and a
restart wipes every in-memory share link. The app's upload cap was 250 MB.

**Two problems, both fixed.**
1. *The cap was fixed at 250 MB.* It is now `DATALENS_MAX_FILE_MB` (default unchanged for
   local use; a bad value falls back to the default instead of stopping the app), and
   `render.yaml` sets 10 MB with the measurements as a comment.
2. *The cap was checked after the whole file had been read into memory.* A refused 250 MB
   upload still used the RAM first. All five upload endpoints now read in 1 MB chunks and stop
   at the cap (a test counts the bytes actually read: a 500 MB upload against a 2 MB cap is
   abandoned after ~3 MB). The error names the limit in force.
`/api/health` now also reports `max_file_mb`, so a deployment can confirm the setting was
applied without uploading a large file to find out.

**`render.yaml`:** `healthCheckPath: /api/health`, `PYTHON_VERSION: 3.12.7` (the minor version
CI tests on), and the cap.

**`npm run test:live` (`frontend/e2e/live.spec.js`, `playwright.live.config.js`).** Runs
against a deployed address (`LIVE_URL`); starts and builds nothing; waits up to 3 minutes for a
sleeping instance; changes nothing except one tiny share link that expires in 24 hours.
Three checks: *the deployed frontend is the current build* (fetches the JavaScript the server
is actually serving and looks for text from each feature added since the first deploy, so
the easy mistake of rebuilding into `frontend/dist` but not refreshing `app/static` is caught
with the exact repair commands), *the deployment is configured safely* (the cap), and *the
features work against the real server* (hypothesis test, script download, the share API
refusing personal data). Verified three ways against a local server: a stale frontend fails
in ~80 ms listing all five missing features; a correct deployment passes; a forgotten cap
setting fails with a clear message. The normal e2e config ignores this spec, so CI never runs it.

**Docs:** a "Deploying (Render)" section in the README with the measurements, what the free
plan does (spins down when idle; share links are lost on spin-down or redeploy; no login or
rate limiting), and how to run the live check.

**Limits:** memory scales with rows × columns, not just file size, so 10 MB is a measured
rule of thumb for this kind of data, not a guarantee. The live check needs a browser installed
(`npx playwright install chromium`) wherever you run it.

**Files:** `app/main.py`, `render.yaml`, `tests/test_upload_limit.py` (new),
`frontend/e2e/live.spec.js` (new), `frontend/playwright.live.config.js` (new),
`frontend/playwright.config.js`, `frontend/package.json`, `README.md`, `CHANGELOG.md`.

## 2026-11-01 — Reports that follow the filter bar

**Why.** With a filter on, the trend chart and the by-category charts re-aggregated in the browser,
but Seasonality, Period Comparison, "Why did it change?" and Robustness kept describing the whole
dataset, so one page showed two sets of numbers. Hypothesis testing already used the filtered rows;
these four did not.

**Approach: reuse, don't re-implement.** These reports need real statistics, so they can't be
re-aggregated in the browser like the charts. A JavaScript copy would be a second implementation to
drift. Instead `POST /api/filtered-reports` (`app/filtered_reports.py`) rebuilds a DataFrame from the
rows the dashboard is showing and calls the same functions the upload pipeline calls
(`decompose_trend`, `compare_periods`, `detect_changepoint`, `analyze_drivers`,
`analyze_correlations`, `analyze_robustness`). Rows travel column by column (no repeated keys), the
request is capped at 50,000 rows, and nothing is stored. Measured: 50,000 rows is a 2.9 MB request, 0.4 s,
+53 MB of memory, so it is safe on a 512 MB host. `filterable_data` now also carries
`measure_aggregations` (sum or avg per measure) so the recompute behaves exactly like the upload.

**Agreement with the real pipeline is the test.** For 3 datasets × 4 filters (one value, two values,
a date range, both) the whole upload pipeline is run on the pre-filtered file and the recompute must
match on all four reports. Comparing them first found the one real difference: the pipeline drops a
dimension once a filter leaves it a single value (it is no longer chartable), and the first version
kept it and reported "Region=West explains 100% of the change". It now applies the pipeline's own
`_is_chartable` rule to the rows in view. One case cannot be reproduced: a column that was not
chartable on the full data is not in the row data, so it cannot become a breakdown under a filter.

**Frontend.** `useFilteredReports` debounces (350 ms), shows `loading`, and keeps two rules: a response
is used only if it answers the *current* filters (a slow earlier request can never overwrite a newer one),
and while an update is pending the panels show a placeholder, never numbers for the previous filter.
On failure the panels fall back to the full-data reports and say so. Deep Dive shows a status note on the
two tabs that contain these panels, naming exactly which panels follow the filters and that the others
(segments, anomalies, cohorts, correlations) and the changepoint marker on the trend chart still describe
the full dataset. Not recomputed when no filter is on, when the result predates `measure_aggregations`
(it says to re-analyse), when there is no date column, or above 50,000 rows.

**Verified.** 37 backend tests (agreement with the pipeline, a payload that is lossless for missing
values/unparseable dates/text in a number column, input never modified, bad input explained, the endpoint,
50,000 rows in time); 23 helper/hook tests including the stale-response rule; 9 Deep Dive tests; 4 App-level
tests that drive the real filter bar. In a real browser: the page filters through the actual UI, uploads the
same rows as a separate file to the real server, and requires the Drivers and Robustness headlines on screen to
equal that upload's. **Mutation-checked:** with the filtered view disabled that test fails, showing the old
full-data headline. Totals: 372 backend, 443 frontend, 13 e2e.

**Process note.** The working environment was reset mid-task and the uncommitted work was lost. The project
was rebuilt from the original upload plus every delivered zip and verified before continuing: the rebuilt tree
reproduced the last reported counts exactly (335 backend, 407 frontend, 11 e2e) before this work was redone.

**Files:** `app/filtered_reports.py` (new), `app/filtering.py`, `app/main.py`,
`tests/test_filtered_reports.py` (new), `frontend/src/filteredReportsUtils.js` (new),
`frontend/src/useFilteredReports.js` (new), `frontend/src/api.js`,
`frontend/src/components/DeepDivePanel.jsx`, `frontend/src/App.jsx`, their tests,
`frontend/src/test/fixtures/analysis.{json,csv}` (regenerated), `frontend/e2e/features.spec.js`,
`README.md`, `docs/CASE_STUDY.md`.

## 2026-11-02 — Repo polish: license, at-a-glance README, demo GIF

**Why.** Someone landing on the repo should understand it in 30 seconds. The README opened with a
paragraph of prose and a placeholder demo link, and there was no license (without one, the code is
legally "all rights reserved", so nobody can reuse it).

- **`LICENSE`: MIT**, copyright "2026 N. Sudharshan". This is a choice, not a default: MIT is the usual
  permissive pick for a portfolio project, but swap the file if you want something else (or delete it to
  keep all rights).
- **README header:** CI and license badges, the demo GIF, and an "In 30 seconds" block (what it is, that it
  is rule-based with no AI service or API keys, that the newest features are verified by tests that run the
  real thing, and how to run it). The "Live demo" line is still a placeholder: **put your Render address in
  before sharing the repo.**
- **`docs/demo.gif`** (362 KB, about 16 seconds, 7 frames): upload, dashboard, "why did it change?", filters
  with the reports following, a hypothesis test, the personal-data guard, the story presentation. Every frame is
  a screenshot of the real running app, not a mock-up. Frame 4 is three crops of the same page stacked (the note
  that says filters are on, Period Comparison, and the top of "Why did it change?") so the text stays readable;
  nothing in the app is altered.
- **Regenerating it:** `cd frontend; DATALENS_DEMO=1 npx playwright test e2e/demo.spec.js; cd ..; python scripts/make_demo_gif.py`
  (needs `pip install pillow`). The capture spec is skipped unless `DATALENS_DEMO` is set, so CI never runs it.
- Found while reviewing the frames: the first version of frame 4 cropped the "Why did it change?" panel it was
  meant to show; the final one was checked by eye.

**GitHub settings (cannot be committed, set in the repo's About box):**
description *"Upload any CSV or Excel file and get an adaptive analytical report: rule-based, no AI service, with
driver analysis, A/B tests and a personal-data guard"*; topics `data-analysis`, `data-analytics`, `fastapi`,
`pandas`, `react`, `vite`, `recharts`, `statistics`, `hypothesis-testing`, `data-privacy`, `playwright`, `vitest`,
`rule-based`, `dashboard`; website: your Render address.

**Files:** `LICENSE` (new), `README.md`, `docs/demo.gif` (new), `scripts/make_demo_gif.py` (new),
`frontend/e2e/demo.spec.js` (new), `CHANGELOG.md`.


## 2026-11-03 — Changelog dates corrected

**What was wrong.** Nine entries from the personal-data guard onward were dated by estimate, not from when
the work was actually built, so their headings were 1 to 6 days early (the last two by almost a week). The
dates below are the build times of the delivered zips (UTC, so a late-evening build can fall on the next day in
India); the day a change reached the repo is its commit date.

| Entry | Was | Now |
|---|---|---|
| Robustness check | 2026-10-16 | 2026-10-17 |
| "Show the code" export | 2026-10-17 | 2026-10-18 |
| A/B and hypothesis-test mode | 2026-10-18 | 2026-10-19 |
| Real-browser verification, privacy leak, docs | 2026-10-19 | 2026-10-20 |
| Personal-data guard enforced on the server | 2026-10-21 | 2026-10-22 |
| Windows fixes | 2026-10-22 | 2026-10-24 |
| Deployment readiness | 2026-10-24 | 2026-10-25 |
| Reports that follow the filter bar | 2026-10-26 | 2026-11-01 |
| Repo polish | 2026-10-27 | 2026-11-02 |

The first three entries (personal-data detection, driver analysis, Story presentation restore) were already
correct.

**Audit.** There is one entry for each of the 12 deliveries, so none were skipped. One small change had no
entry (a test-only `act()` cleanup in the re-issued hypothesis zip); it is now noted under that entry.

**Going forward.** Each entry is dated from the system clock at the time it is written, not estimated.

**Files:** `CHANGELOG.md`.

## 2026-11-06 — HANDOFF.md brought up to date

**Why.** `HANDOFF.md` is what a fresh chat reads to pick the project up (the working environment does not persist
between chats, which already cost us a mid-task rebuild once). It predated all the recent work, and one passage was
actively wrong: it called the design a "black & white minimalist theme" and told the reader not to add colour, while the app
now has light and dark themes with colour tokens. A new chat that trusted it could have "fixed" the design backwards.

**What changed.**
- A "Status as of 2026-11-06 (READ THIS FIRST)" section at the top: where the project stands (CI green; 372 backend, 443 frontend,
  13 end-to-end tests), what was added since, the new modules and endpoints, how deploying really works (`npm run build` writes to
  `frontend/dist`, not `app/static`), the open items, and the PowerShell command that builds the project zip a new chat needs.
  It names `CHANGELOG.md` as the authoritative history.
- "Current visual design" rewritten: light and dark themes, the real CSS variable names, and the rule to use only those.
- "Known regression-prone spots" gained the lessons from this session: non-existent CSS variables, JS unicode escapes in JSX,
  quadratic regexes on user text, long test names failing on Windows, masking by structure, regenerating the frontend fixture, and
  guarding what is published rather than what was uploaded.
- "Working style" gained the rules that kept the work reliable: a dated changelog entry for every change; one zip of changed files
  per change; "verified" means the suites were run and each guard was switched off to confirm its test fails; look at screenshots; drive a
  real browser; reuse instead of re-implement; and what to do if the sandbox resets.

**Not changed:** the long "Recently added" section, which still predates the changelog (the new status section says to trust
the changelog where they disagree).

**Files:** `HANDOFF.md`, `CHANGELOG.md`.

## 2026-11-27 — The share-create limit is spent before the body is read

**Why.** `POST /api/share` called its limiter from the endpoint, and FastAPI reads, decodes and validates a
model endpoint's body inside the route handler — after every middleware. So a caller whose budget was long
gone still got 422 for a malformed body or 413 for an oversized one, and both paid for the parse the limit
exists to prevent: the cheapest way to keep a worker busy was to send bodies that never reached the limiter.

**What changed.**
- New `ShareCreateRateLimitMiddleware` (`app/rate_limit.py`), pure ASGI and registered after
  `BodySizeLimitMiddleware` so it is the outermost of the two: a refused `POST /api/share` is answered 429
  without calling anything downstream, so the body is never read — not by the router, not by the size cap.
- `create_share_link` no longer calls the limiter; `GET /api/share/{token}` keeps its own limiter in the
  handler, because a lookup has no body to protect.
- The 429 body, `Retry-After`, and the client key are unchanged; `rejection_detail` and `client_key_from_scope`
  give the handler and the middleware one implementation of each.
- Malformed and oversized posts are charged to the budget like any other, and only `POST /api/share` is affected.
- Tests: malformed, oversized, never-reads-the-body, unrelated-endpoint and 12-way concurrent cases.

**Verified against a real server, not just in-process ASGI.** uvicorn 0.54.0 on 127.0.0.1, budget 3 per 5 s, 1 MB
body cap, driven over TCP by httpx2, `curl` and a raw socket. Under budget: 200 for a normal post, 413 for an
oversized one. Over budget: an ordinary, a malformed, an oversized, a 6 MB `Content-Length` and a 6 MB chunked post
all answered 429 with `{"detail": "Too many requests. Try again in 5 seconds."}` and `retry-after: 5`. The refused
6 MB upload was answered after ~64 KB had been written and the client then wrote the whole remaining body with no
reset, EPIPE or hang; the server log had no traceback or broken pipe. After the window rolled over the same client
was served again (200), the read endpoint was unaffected, and 10 simultaneous posts produced exactly 3 × 200 and
7 × 429. The worry that refusing an uploading body would surface as a connection reset did not reproduce — uvicorn
drains the rest of the body instead — so no code changed for it.

**Files:** `app/rate_limit.py`, `app/main.py`, `tests/test_rate_limit.py`, `HANDOFF.md`, `PROJECT_STATUS.md`,
`CHANGELOG.md`.

## 2026-11-30 — A still-running job is no longer reported as failed by the browser

**Why.** The API client stopped polling after 15 minutes and threw "The job is taking longer than expected. Please try
again." But a queued job's real limits are elsewhere: `CELERY_TASK_TIME_LIMIT` is one hour, and a published job may
legitimately wait behind others (the server's published-queue cutoff is 72 hours). So the browser could tell the user an
analysis had failed while a worker was still running it — and the finished result was never shown.

**What changed.**
- `frontend/src/api.js`: the client-side deadline is gone. Polling continues until the server reports a terminal state:
  `completed`, a genuine `failed` (a worker error, or a stale row the server-side sweep failed with its user-safe
  message and status 504), or `cancelled`. The job row is the only authority on whether an analysis failed.
- The wait between polls now backs off from the server's `poll_after_seconds` hint to at most 30 seconds, so a long
  wait does not become thousands of requests.
- No backend, API-contract or inline-mode change: a deployment without a worker still answers with the analysis and
  never polls.

**Tests.** `frontend/src/api.test.js` polls a job for 20 minutes at 30-second intervals and resolves with its real
result instead of failing at the old 15-minute mark (47 tests in that file; full frontend suite 454 passed).
`tests/test_jobs.py` keeps a 16-minute-old `processing` row `processing` through a sweep and a poll (54 job tests;
full backend suite 626 passed, 11 pre-existing pandas warnings).

**Files:** `frontend/src/api.js`, `frontend/src/api.test.js`, `app/static` (rebuilt), `tests/test_jobs.py`,
`HANDOFF.md`, `CHANGELOG.md`.

## 2026-11-30 — A polling hiccup is no longer reported as a failed job

**Why.** The client above now waits for a job as long as the server takes, which makes individual polls worth retrying.
Before this, any poll that did not produce a job row threw straight out of the loop: a dropped connection
(`fetch` rejecting), an HTTP 5xx from a proxy or a restarting API, or a response body that was not the row at all (an
HTML error page). The user saw "The analysis failed" while the job row was still `processing` and a worker was still
running it. Long waits were rare when the browser gave up after 15 minutes; without that deadline they are ordinary.

**What changed.**
- `frontend/src/api.js`: those three failures are retried on the existing polling backoff, up to **5 consecutive**
  times. A valid `queued`/`processing` row resets the count. After five in a row the client stops and says
  "This job may still be running, but its status could not be checked. Reload the page to check again." — a polling
  problem is never turned into a server-side job failure.
- An ordinary 4xx is still reported at once from its `detail`, and a terminal `failed`/`cancelled` row still ends the
  loop with the worker's message. There is still no client-side deadline.
- The interval now has a floor: the server hint is used only when it is a positive finite number (missing, zero,
  negative, string, `NaN` and `Infinity` fall back to 1 s) and is clamped to **500 ms … 30 s**. Growth is unchanged
  (×1.5, 30 s ceiling), so a `0` or malformed hint can no longer produce a tight request loop.

**Tests.** `frontend/src/api.test.js` grew from 47 to **61 tests** under fake timers: a dropped connection, a 5xx and
an HTML body each recovering to the real result; five failures in a row producing the new message and stopping (the
request count stops growing); a good poll resetting the count; a `0` hint and `undefined` / `-5` / `0.001` / `"1"` /
`Infinity` / `NaN` hints each waiting at least 500 ms; the measured 10 s → 15 s → 22.5 s → 30 s schedule; and a 4xx
reported immediately. Full frontend suite **468 passed**.

**Files:** `frontend/src/api.js`, `frontend/src/api.test.js`, `app/static` (rebuilt), `HANDOFF.md`, `CHANGELOG.md`.

## 2026-11-30 — Leaving the analyzing view stops the polling, not the job

**Why.** The client waits for an analysis for as long as the server needs it, which is right, but nothing stopped the
wait when the person left the analyzing view: switching to another session, going home with Escape or the logo, or
closing the tab left the browser polling a job nobody was looking at. On a long queue that is minutes of pointless
requests from a page the person is no longer reading.

**What changed.**
- `frontend/src/api.js`: `pollJob` takes an optional `AbortSignal`. An already-aborted signal sends no request at all;
  one that fires later cancels both the request in flight and the wait before the next poll. Either way the loop ends
  with an `AbortError`, which is not a polling failure: it never counts towards the five-failure limit and never shows
  the "may still be running" message. `analyzeFile` gains an `onJobQueued` callback that reports the job id as soon as
  the server accepts it, and a new `resumeAnalysisJob(jobId, { signal })` keeps checking that same job later.
- `frontend/src/components/AnalyzingView.jsx` (new): the analyzing view now owns the polling lifecycle — its unmount
  stops the polling, and a session that carries a job id resumes checking when it is shown again.
- `frontend/src/App.jsx`: one `AbortController` per session; an abort leaves the session exactly as it was (still
  running) instead of turning it into an error.
- Nothing is sent to the server to stop anything: aborting only closes this browser's own requests, and the job keeps
  running and stays readable as before.

**Not changed:** the five consecutive transient failures, the reset after a readable row, immediate 4xx handling,
server-reported terminal states, the absence of a client deadline, the ×1.5 backoff, the 500 ms/30 s interval bounds,
the user-safe message, and the API contract.

**Tests.** `frontend/src/api.test.js` grew from 61 to **66 tests**: aborting during a request in flight, aborting
during a pending 30-second wait (no extra request and no timer left behind), an already-aborted signal (no job request,
job id still reported), resuming from the stored job id, and a genuine five-failure run with a signal attached still
ending with the existing message. `AnalyzingView.test.jsx` adds **6** lifecycle tests (unmount stops polling, a job id
resumes, a re-render does neither). `App.test.jsx` (15 → **16**) uploads to a 202 backend, presses Escape, and checks
that the polling requests stop, with the session still shown as "Analyzing…". Full frontend suite **481 passed**.

**Files:** `frontend/src/api.js`, `frontend/src/api.test.js`, `frontend/src/App.jsx`, `frontend/src/App.test.jsx`,
`frontend/src/components/AnalyzingView.jsx` (new), `frontend/src/components/AnalyzingView.test.jsx` (new),
`app/static` (rebuilt), `HANDOFF.md`, `CHANGELOG.md`.

## 2026-11-30 — Removing a session stops its polling too

**Why.** Leaving the analyzing view stopped the polling, but a session could also disappear without its view being
left: removing it from the sidebar while it was still queued. That run had no view left and no session to come back
to, so it kept asking about the job until the server reported a terminal state.

**What changed.** `frontend/src/App.jsx`: `handleRemove` asks for that session's polling to stop, the same call the
analyzing view's unmount already makes. Nothing else changes — the job keeps running on the server, no cancellation
request is sent, and every other session's polling is untouched.

**Tests.** `frontend/src/App.test.jsx` (16 → **18**) adds two that drive the whole app against a queued backend that
never finishes: removing a loading session stops its requests while the session still on screen keeps polling, and
switching between two loading sessions polls only the one on screen and then resumes the stored job once — not
twice — on return. Full frontend suite **483 passed**.

**Files:** `frontend/src/App.jsx`, `frontend/src/App.test.jsx`, `app/static` (rebuilt), `CHANGELOG.md`, `HANDOFF.md`.

## 2026-12-01 — A queued comparison stops polling when its view is left

**Why.** The abort-and-resume lifecycle was written for single-file analysis. Auditing the other three multi-file
flows showed that only one of them can be asynchronous: `/api/compare` answers `202` with a job id in worker mode
(its row is a normal analysis row, so the poll returns the comparison under `result`), while `/api/analyze-combined`
and `/api/analyze-joined` always run inline and never poll. A queued comparison therefore kept asking about its job
after the comparing view was left, with no way to pick it up again — the same gap ordinary analysis had.

**What changed.** `frontend/src/api.js`: `compareFiles(fileA, fileB, { signal, onJobQueued })` accepts the same
options as `analyzeFile` — it reports the job id as soon as the server accepts it and passes the signal to the
existing `pollJob`. `frontend/src/App.jsx`: `handleCompare` uses the existing `trackAnalysis` / `rememberJob` pair
instead of its own promise handling, so one `AbortController` per session, stopping on leave or removal, and
resuming the stored job on return all come from the same helpers. No new controller map, no change to `pollJob`,
the retry rules, the error messages or the backend. Combine and join are deliberately left alone: they have no job
id and nothing to abort.

**Tests.** `frontend/src/api.test.js` (66 → **71**): a queued comparison follows its job id to `/api/jobs/{id}` and
returns the result, remembers the id before the first poll, sends no poll when the signal was already aborted, stops
on a mid-poll abort without the comparison failure message, keeps "The files could not be compared." for a failed row
with no message, and resumes through `resumeAnalysisJob` like any other job. `frontend/src/App.test.jsx` (18 → **21**):
leaving a queued comparison stops its requests and leaves it "Analyzing…", returning resumes the same job once
(bounded growth), and removing it while loading stops polling. All three fail with the source change reverted.
Full frontend suite **491 passed**.

**Files:** `frontend/src/api.js`, `frontend/src/App.jsx`, `frontend/src/api.test.js`, `frontend/src/App.test.jsx`,
`app/static` (rebuilt), `CHANGELOG.md`, `HANDOFF.md`.

## 2026-12-14 — Combined and joined analyses run as jobs too

**Why.** `/api/compare` already answered `202` with a job id in worker mode, but `/api/analyze-combined` and
`/api/analyze-joined` still ran entirely inside the request even when `DATALENS_ANALYZE_MODE=celery`. That left two
multi-file flows that could hold an API process for the whole analysis. The job types (`analyze_combined`,
`analyze_joined`) already existed in the model; nothing new was needed.

**What changed.** `app/jobs.py`: `enqueue_compare`'s body moved into `enqueue_multi(job_type, files)`, which stores one
dataset per input, associates all of them with the job's owner, keeps the first input in the single `dataset_id`
column, records every input in `config["uploads"]` in request order, commits the rows together and publishes through
the existing `_publish` (so a refused publish still deletes every row and object). `enqueue_compare`,
`enqueue_combined` and `enqueue_joined` are thin wrappers, so comparison behaviour is unchanged. `_enqueue` now
dispatches `analyze_combined` and `analyze_joined` to their tasks. `app/tasks.py`: `run_combined` and `run_joined`
follow `run_compare` exactly — claim, read every stored input, call the existing `_analyze_combined_sync` /
`_analyze_joined_sync` (the source of truth), sanitise and complete; an `HTTPException` becomes the inline status and
message through `jobs.fail`, anything else the generic failure message plus a re-raise. `app/main.py`: both endpoints
keep every request-shape and size guard before storage, and add a `celery` branch that returns the existing
`_queued_response` (`202` + `Location`); inline mode still returns the unchanged `200` payload. A missing filename now
falls back to `upload.csv` instead of reaching `Path(None)` in the combined path.

**Tests.** `tests/test_jobs.py` (43 → **69**): job-type dispatch for all five task kinds; one dataset per upload with
the job's owner and request order; combined and joined payloads (including `source_files` and `join_info`) equal to
the inline contract; a rejected join keeps its 400 message; an unexpected combined failure uses the generic 500;
a duplicate message drops; publish failure removes every row and object; cancel, retention and the stale sweep each
handle both inputs; retry republishes `analyze_combined` with the original inputs; a retry with one expired input is a
409; and a missing filename falls back. Full backend suite **641 passed**. No frontend change.

**Files:** `app/jobs.py`, `app/tasks.py`, `app/main.py`, `tests/test_jobs.py`, `CHANGELOG.md`, `HANDOFF.md`.

## 2026-12-14 — Combine and join follow their queued jobs in the browser

**Why.** Phase B made `/api/analyze-combined` and `/api/analyze-joined` answer `202` with a job id in worker mode.
The browser still treated both calls as inline-only: it had no job id to store, no polling loop to stop when the
view was left, and no way back to a job that finished while the person was elsewhere.

**What changed.** `frontend/src/api.js`: `analyzeCombined(files, { signal, onJobQueued })` and
`analyzeJoined(a, b, { signal, onJobQueued })` now follow the existing `compareFiles` pattern. A `200` returns the
same payload as before; a `202` reports the job id through `onJobQueued` before the first poll, then reads the same
`/api/jobs/{id}` row through `pollJob` with the caller's signal. The combined and joined failure messages, the
missing-result messages and the result payloads are unchanged. `frontend/src/App.jsx`: `handleCombine` and
`handleJoin` now use the shared `trackAnalysis` / `rememberJob` lifecycle instead of their own `.then/.catch`, so a
queued job is stored on its session, polling stops when the analyzing view is left or the session is removed,
returning resumes the same job through `resumeAnalysis` (one run per session), and an intentional abort never
becomes a failed session. Inline mode behaves exactly as before.

**Tests.** `frontend/src/api.test.js` (71 → **81**): for each of combine and join — an inline `200` returns the
payload with no poll, a `202` follows the job id and reports it before the first poll, an already-aborted signal
sends no poll (the job id is still reported), a mid-poll abort stops without the flow's failure message, and a
failed row with no message keeps "The files could not be combined." / "The files could not be joined.".
`frontend/src/App.test.jsx` (21 → **31**): leaving either view stops its polling and leaves the session
"Analyzing…", returning resumes the same job once, removing the loading session stops it, a repeated resume does
not add a second poller, switching to another session leaves the combined polling stopped and the other session
polling, and inline `200` still shows the dashboard with no job request. Full frontend suite **511 passed**.

**Files:** `frontend/src/api.js`, `frontend/src/App.jsx`, `frontend/src/api.test.js`, `frontend/src/App.test.jsx`,
`app/static` (rebuilt: `index-C-0O7LlE.js`, CSS unchanged), `CHANGELOG.md`, `HANDOFF.md`.

## 2026-12-15 — Queued datasets and jobs are owned by an anonymous browser session (F-3)

**Why.** In queued mode every dataset and job row belonged to one shared
`anonymous@datalens.local` owner. Any caller could list every dataset and read, cancel, retry or download
another caller's job by id. A UUID in the URL was a bearer secret, not an ownership check.

**What changed.**
- `app/client_session.py` (new): each browser gets an anonymous session cookie named `datalens_client` on its first
  queued write. The cookie is `HttpOnly`, `SameSite=Lax`, host-only, `Secure` on HTTPS, and carries a random 256-bit
  token. Only a SHA-256-derived UUID owner id is stored, never the token. The owner is a `User` row with the exact
  `anon-<owner_id>@anonymous.invalid` address and the non-verifiable `!anonymous-session-no-login` password hash.
- Expiry is enforced on the server from `User.created_at` with `DATALENS_CLIENT_SESSION_HOURS` (default 24).
  Replaying an expired token does not restore access; a new queued write mints a new session. Unusable values fall back
  to 24.
- `DATALENS_COOKIE_SECURE` (`auto` default, `always`, `never`) and `DATALENS_TRUSTED_PROXIES` control the `Secure`
  attribute. In `auto` mode, `X-Forwarded-Proto` counts only when the declared proxy count is met; the value appended by
  the outermost trusted proxy (`-N` from the right) is used.
- `app/datasets.py`, `app/jobs.py`, `app/main.py`: `GET /api/datasets`, `GET /api/datasets/{dataset_id}`,
  `GET /api/jobs/{job_id}`, `GET /api/jobs/{job_id}/download`, `POST /api/jobs/{job_id}/cancel` and
  `POST /api/jobs/{job_id}/retry` are scoped to the session owner and return `404` for missing, foreign, malformed or
  expired sessions. Cancel and retry put the owner in the write predicate. Queued creation endpoints set the cookie;
  reads never mint one.
- `ensure_owner()` now reuses an existing owner row only when its email is the exact anonymous session address for
  that owner id and its password hash is the non-verifiable session marker; any other row fails closed.
- Legacy rows under `anonymous@datalens.local` fail closed and stay inaccessible; they are not deleted. Inline mode
  remains stateless: no cookie, no owner row, no dataset or job row.
- `session_max_age()` was removed (no production caller); tests now check `session_expires_at()` instead.
- Documentation updated: `.env.example`, `README.md`, `HANDOFF.md`, `PROJECT_STATUS.md`, `DECISIONS.md` (ADR-002),
  `KNOWN_ISSUES.md` (new; no earlier copy exists in the repository history or branches), and
  `docs/F3_OWNERSHIP_SECURITY_PLAN.md` (status and implementation details corrected).

**Retention limits (no defaults changed).** Session lifetime is 24 hours, a published queued job may wait up to
72 hours (`DATALENS_STALE_PUBLISHED_QUEUED_HOURS`), and a finished job's objects are kept for 24 hours after completion
(`DATALENS_RETENTION_HOURS`).

**Tests.** `tests/test_ownership.py` grew from 77 to **82 tests** (focused run: 82 passed, 4 warnings) with added
checks for reuse refusal on existing non-session rows and for an anonymous-looking row with a real password hash. Full
backend suite: **723 passed**, 29 existing pandas/`dateutil` warnings in 222.38 s. Baseline before these five tests was
718 passed. `tests/test_jobs.py` updated for session-owned jobs.

**Limits.** No server-side token revocation; anonymous `User`, dataset and job rows are not pruned (Stage 4 not
started); an orphan anonymous `User` row can remain if a queued publish fails; CSRF protection relies on
`SameSite=Lax`; legacy rows stay inaccessible and undeleted. Not production-ready: F-2, F-4 and F-7 remain open and
production Celery stays disabled.

**Files:** `app/client_session.py` (new), `app/datasets.py`, `app/jobs.py`, `app/main.py`, `tests/test_ownership.py`
(new), `tests/test_jobs.py`, `.env.example`, `README.md`, `HANDOFF.md`, `CHANGELOG.md`, `PROJECT_STATUS.md`,
`DECISIONS.md`, `KNOWN_ISSUES.md` (new), `docs/F3_OWNERSHIP_SECURITY_PLAN.md`.

## 2026-12-16 — Synchronize the five-PR stack and align F-3 docs with committed state

**Why.** The five-PR stack was synchronized with normal merge commits so each PR
contains its parent changes and the Docker CI key fix. Some F-3 documentation
still said the work was not committed or pushed, and some gates still listed F-3
as open.

**What changed.** Documentation only:
- `HANDOFF.md`: F-3 status now records the committed, pushed PR #7 branch; the
  active-checkout note and the earlier production-gate notes point to the
  implemented F-3 section.
- `PROJECT_STATUS.md`: F-3 status records the committed PR #7 branch, pending
  review and not deployed.
- `README.md` and `KNOWN_ISSUES.md`: production Celery is described as disabled
  pending approval, with F-2, F-4 and F-7 still open.
- `docs/F3_OWNERSHIP_SECURITY_PLAN.md`: status records the committed, pushed
  PR #7 branch.

Open gates remain unchanged: F-2 outstanding-job cap, F-4 object/row atomicity,
F-7 versioned migrations, Stage 4 anonymous-owner cleanup, production Celery
disabled pending approval, and the 24h session / 72h queued-job / 24h
finished-job retention mismatch.

**Tests.** No code changed. The integrated PR #7 branch passed 723 backend tests,
511 frontend tests, the production static build, and Compose configuration
validation.

## 2026-12-19 — F-7 Stage 1: Alembic foundation and baseline migration

**Why.** `create_all` cannot change an existing table, and the models already
changed once after the first schema was introduced. Versioned migrations need a
baseline, a CLI and protection against silently stamping a drifted database.

**What changed.**
- Added root `alembic.ini`, `migrations/env.py`, `migrations/script.py.mako` and
  `migrations/versions/0001_baseline.py`; removed the broken `app/alembic.ini`
  stub. The baseline explicitly creates `users`, `datasets`, `analysis_jobs`,
  `share_links` and `secret_values` with the current foreign keys, indexes,
  unique rules, nullability, defaults and SQLite JSON / PostgreSQL JSONB
  variant. It contains no `client_sessions` table and no legacy repair.
- `app/migrate.py` is now an Alembic-backed CLI: `upgrade [revision]`,
  `current`, `history`, `check`, and verified `stamp <revision>`. The URL comes
  from `app.database.db_url()`, never from `alembic.ini`; output and errors
  redact the password. `upgrade` refuses an existing database with no
  `alembic_version` table; `stamp` compares the live schema with the models and
  refuses any drift before writing. Baseline downgrade is documented as
  destructive and is never run automatically.
- `Dockerfile` copies `migrations/` and `alembic.ini`; Compose's `migrate`
  service runs `upgrade head`. `requirements.txt` adds `alembic>=1.13`.
- `create_all()` stays for existing test fixtures. No API/worker startup runs
  migrations; production Celery stays disabled.
- Added `tests/test_migrations.py` (SQLite only) and updated `README.md`,
  `KNOWN_ISSUES.md`, `PROJECT_STATUS.md`, `HANDOFF.md` and `DECISIONS.md`.

**Existing databases.** No database was available to inspect here. History
shows pre-`691d48f` databases lack `share_links.creator_key_hash`,
`share_links.size_bytes`, `ix_share_links_expires_at` and `secret_values`
(`users.is_active` already existed). Such schemas fail stamp verification and
need a separate repair decision.

**Tests.** `tests/test_migrations.py`: 17 passed. Related persistence, jobs,
secrets, ownership and storage-security tests: 207 passed, 18 existing warnings.
PostgreSQL migration compatibility is not verified yet.

**Files:** `alembic.ini` (new), `migrations/env.py` (new),
`migrations/script.py.mako` (new), `migrations/versions/0001_baseline.py` (new),
`app/migrate.py`, `app/alembic.ini` (deleted), `Dockerfile`, `docker-compose.yml`,
`requirements.txt`, `tests/test_migrations.py` (new), `README.md`,
`KNOWN_ISSUES.md`, `PROJECT_STATUS.md`, `HANDOFF.md`, `DECISIONS.md`,
`CHANGELOG.md`.

## 2026-12-19 — F-7 Stage 1 review fixes: drift detection and CLI error handling

**Why.** Independent review found incomplete stamp drift detection and an
uncontrolled CLI error path for malformed database URLs, plus weak failure
tests.

**What changed.**
- `app/migrate.py`: `stamp`/`check` schema comparison now covers CHECK
  constraints (including expressions), index predicates and partial indexes,
  expression indexes (fail closed instead of skipping), uniqueness, column
  order, sort direction, collation, dialect index options (including
  PostgreSQL `postgresql_where`, `postgresql_using`, `postgresql_include`),
  unexpected indexes and unexpected unique constraints. Reflection warnings
  and uninspectable indexes/constraints are reported as differences.
- `upgrade`, `current`, `check` and `stamp` now build the Alembic config and
  engine inside controlled exception handling, redact error text (including
  malformed credential URLs), return non-zero without Python tracebacks, and
  dispose engines when created.
- `tests/test_migrations.py`: added drift tests for CHECK constraints, partial,
  expression and changed indexes, unique constraints, foreign keys (missing,
  extra, changed delete action), type, nullability and server-default drift,
  non-head revisions, `stamp head`, default `upgrade`, empty version table and
  exact-state preservation on migration failure. Added subprocess tests for
  password-bearing malformed and unreachable URLs for all four database
  commands. Corrected the legacy fixture documentation.

**Tests.** `tests/test_migrations.py`: 30 passed, 0 warnings. Related
persistence, jobs, secrets, ownership and storage-security tests: 207 passed,
18 existing warnings. Full backend suite: 753 passed, 29 existing warnings.
`git diff --check` clean; SQLite autogenerate comparison shows no differences.
PostgreSQL live migration compatibility remains unverified.

**Files:** `app/migrate.py`, `tests/test_migrations.py`, `README.md`,
`DECISIONS.md`, `PROJECT_STATUS.md`, `HANDOFF.md`, `KNOWN_ISSUES.md`,
`CHANGELOG.md`.

## 2026-12-21 — F-7 Stage 1: PostgreSQL drift-detection hardening

**Why.** Review found that PostgreSQL index direction, NULL ordering and
collation, foreign-key options and nested dialect options were not compared
reliably; some code assumed ASC and binary collation.

**What changed.**
- `app/migrate.py`: index signatures now use reflected `column_sorting` for
  ASC/DESC and NULLS FIRST/LAST, with identity checks for `.desc()`/`.asc()`.
  PostgreSQL index-column collations are read from `pg_catalog`
  (`indcollation`) and compared with each column's declared/default
  collation. Dialect options recursively normalize dicts with sorted keys and
  PostgreSQL defaults (`postgresql_using="btree"`, empty
  `postgresql_include`, `postgresql_nulls_not_distinct=False`), preserving
  non-default predicates, operator classes, storage parameters, tablespaces
  and invalid-index flags. Unique constraints compare dialect options and
  skip backing unique-constraint indexes to avoid duplicate-index failures.
  Foreign-key reflection uses fail-closed warning handling and compares
  constrained columns, referenced schema/table/columns, ondelete, onupdate,
  match, deferrable and initially; default schema values are normalized.
  Direction, collation and expression details fail closed when they cannot
  be read reliably.
- `tests/test_migrations.py`: added PostgreSQL-shaped reflection tests for
  ASC/DESC, NULLS FIRST/LAST, default and non-default collations, expression
  refusal, nested option normalization, unique-constraint options, backing
  indexes, foreign-key option and warning drift, and a fake PostgreSQL engine
  baseline with negative drift cases.
- Updated docs to keep live PostgreSQL 16 compatibility explicitly unverified
  until real PostgreSQL tests pass.

**Tests.** `tests/test_migrations.py`: 39 passed, 0 warnings. No live
PostgreSQL 16 server was run; PostgreSQL compatibility remains unverified.
PostgreSQL-shaped tests use fake reflected data and `pg_catalog` rows, not a
real server.

**Files:** `app/migrate.py`, `tests/test_migrations.py`, `README.md`,
`PROJECT_STATUS.md`, `DECISIONS.md`, `HANDOFF.md`, `KNOWN_ISSUES.md`,
`CHANGELOG.md`.

## 2026-12-21 — F-7 Stage 1: dedicated PostgreSQL 16 migration CI

**Why.** PostgreSQL 16 validation needed a real server, and missing
PostgreSQL configuration had to fail instead of skipping tests.

**What changed.**
- `.github/workflows/ci.yml`: added `migrations-postgres` job with a
  `postgres:16` service, CI-only credentials/database, explicit health wait,
  `DATALENS_TEST_POSTGRES_REQUIRED=1`, `tests/test_migrations_postgres.py`
  run with JUnit output, inventory check requiring at least 10 tests and zero
  skips/failures/errors, and artifact upload. The backend job now ignores only
  the PostgreSQL-only module and still runs all SQLite tests.
- `tests/test_migrations_postgres.py` (new): 11 live PostgreSQL tests using a
  disposable database per test. They cover fresh/repeated upgrade,
  current/history/check, JSONB columns and operations, index direction/NULL
  ordering/collation/predicates/INCLUDE/opclass/storage options, foreign keys
  and delete actions, verified stamp, drift rejection, transactional rollback
  after DDL failure, password redaction for malformed/unreachable/bad-credential
  URLs, and downgrade.
- Updated docs with verified live PostgreSQL 16 CI results.

**Tests.** PostgreSQL 16.16 CI job: 11 passed; JUnit `tests=11 failures=0
errors=0 skipped=0`. Backend CI job: 762 passed, 29 existing warnings
(excludes PostgreSQL-only module). `tests/test_migrations.py`: 39 passed,
0 warnings locally. Frontend, E2E and Docker CI checks passed.

**Files:** `.github/workflows/ci.yml`, `tests/test_migrations_postgres.py`
(new), `README.md`, `PROJECT_STATUS.md`, `DECISIONS.md`, `HANDOFF.md`,
`KNOWN_ISSUES.md`, `CHANGELOG.md`.

## 2026-12-21 — F-7 Stage 2A: verified adoption and Compose startup fix

**Why.** Existing Docker Compose volumes created before Alembic had tables but
no `alembic_version` table. The migrate service refused `upgrade head`, so the
API and worker did not start. Existing databases also needed an explicit,
verified way to be stamped at a named revision, including `0001_baseline`
when later revisions exist.

**What changed.**
- `app/migrate.py`: added `adopt <revision>` (and kept `stamp` as a
  compatibility alias). Adoption replays the migration chain up to the named
  revision, compares the complete live schema with that expected revision,
  and stamps only on an exact match. Existing rows and objects stay untouched.
  Unsupported replay operations fail closed.
- `upgrade head` remains fail-closed for existing unversioned databases. The
  opt-in `DATALENS_MIGRATE_ADOPT_REVISION` setting allows the Compose migrate
  service to verify and adopt that revision before `upgrade head`. It is empty
  and disabled by default and never bypasses schema verification.
- `docker-compose.yml` and `.env.example`: exposed the opt-in setting and
  documented explicit adoption for existing volumes. `migrate` still runs
  `upgrade head`; API and worker never run migrations. No volume is dropped,
  reset or overwritten.
- Historical inspection: `79ecdf3` had `users.is_active` but lacked
  `secret_values`, `share_links.creator_key_hash`, `share_links.size_bytes`,
  `ix_share_links_expires_at` and `ix_share_links_creator_key_hash`;
  `691d48f` still lacked `secret_values`; schemas from `803e2e8` onward match
  the baseline only when verification finds no differences. Drifted schemas
  are refused and need a separate reviewed repair plan.
- Added `docs/DB_ADOPTION_AND_DEPLOY.md`: inventory, backup/restore checks,
  fresh versus existing identification, adoption, drifted legacy handling,
  migration execution, pre-deployment checks, version compatibility and
  rollback/recovery.
- Tests cover fresh and opt-in Compose startup, explicit adoption with data
  preservation, repeated adoption and upgrade, drift refusal, historical
  legacy shapes, adoption at a named revision with later revisions, and
  password redaction on SQLite and PostgreSQL 16.

**Files:** `app/migrate.py`, `docker-compose.yml`, `.env.example`,
`docs/DB_ADOPTION_AND_DEPLOY.md` (new), `tests/test_migrations.py`,
`tests/test_migrations_postgres.py`, `.github/workflows/ci.yml`, `README.md`,
`PROJECT_STATUS.md`, `DECISIONS.md`, `HANDOFF.md`, `KNOWN_ISSUES.md`,
`CHANGELOG.md`.

## 2026-12-25 — F-7 Stage 2A: read-only schema verify command

**Why.** Operators needed to compare a live database with a named revision
without risking a stamp or schema/data change. Adoption verifies and stamps on
an exact match, so it cannot be used only to inspect a database.

**What changed.**
- `app/migrate.py`: added `python -m app.migrate verify <revision>`. It reuses
the existing named-revision replay and strict `schema_differences` comparison
used by adoption, reports exact missing/unexpected tables, columns, indexes and
constraints, and exits 0 only on an exact match. Invalid or unreplayable
revisions and inspection errors fail closed with a non-zero exit code and
redacted passwords.
- Strict read-only connection path: SQLite uses URI `mode=ro` plus
`PRAGMA query_only=ON` on every connection; PostgreSQL uses
`default_transaction_read_only=on`. The command confirms read-only state before
comparing and never writes `alembic_version`, never calls `stamp`, `upgrade`,
`downgrade` or repair, and never creates, drops or changes schema objects or
data.
- Tests cover SQLite and live PostgreSQL 16: exact baseline match, missing and
unexpected tables/columns, index direction/collation/predicate drift,
CHECK/unique/foreign-key constraint drift, invalid and unreplayable revisions,
password redaction, read-only enforcement and fail-closed checks, existing
data and `alembic_version` preservation, and comparison with a named revision
when later revisions exist.
- `.github/workflows/ci.yml`: extended the PostgreSQL 16 job inventory to
require 25 tests and at least 9 verify tests, with zero skips/failures/errors.
- Updated CLI documentation and examples in `README.md`,
`docs/DB_ADOPTION_AND_DEPLOY.md` and `docs/LEGACY_DB_REPAIR_PLANS.md`, and
recorded the decision in `DECISIONS.md` (ADR-005). No repair migration or SQL
was added or executed; adoption safety rules, Compose defaults, retention,
production Celery and Render configuration are unchanged.

**Tests.** `tests/test_migrations.py`: 66 passed locally (12 new verify tests).
PostgreSQL 16 CI job: 25 passed; JUnit `tests=25 verify_tests=9 failures=0
errors=0 skipped=0`. Backend CI job: 789 passed, 29 warnings (excludes
PostgreSQL-only module). Frontend, E2E and Docker CI checks passed.

**Files:** `app/migrate.py`, `tests/test_migrations.py`,
`tests/test_migrations_postgres.py`, `.github/workflows/ci.yml`, `README.md`,
`docs/DB_ADOPTION_AND_DEPLOY.md`, `docs/LEGACY_DB_REPAIR_PLANS.md`,
`DECISIONS.md`, `KNOWN_ISSUES.md`, `PROJECT_STATUS.md`, `HANDOFF.md`,
`CHANGELOG.md`.

## 2026-12-25 — F-7 Stage 2A: read-only legacy database verification checklist

**Why.** Operators need one safe, repeatable procedure to run
`python -m app.migrate verify 0001_baseline` on an existing database and keep
evidence for a separate repair review.

**What changed.**
- Added `docs/LEGACY_DB_READ_ONLY_VERIFICATION.md`. It covers confirming the
  connection target without exposing credentials, confirming a verified
  backup, recording the engine and version, running the read-only verify
  command, capturing exact output and exit code, classifying the result as
  matching, known legacy drift or unexpected drift, recording evidence, and
  confirming that the database was not stamped or changed.
- Includes SQLite and PostgreSQL examples, safe SQLite file checks, and
  PostgreSQL password handling through `.pgpass` or a no-echo prompt. It
  states that `adopt`, `stamp`, `upgrade`, repair SQL and destructive commands
  are not part of the checklist.
- Linked the checklist from `README.md` and
  `docs/DB_ADOPTION_AND_DEPLOY.md`. No application, migration, test, Compose or
  CI code changed. No database was connected to, adopted or modified, and no
  repair SQL or repair migration was created or executed.

**Tests.** Documentation-only change. `git diff --check` passed. Documentation
commit `a7650a7` CI run `51746971881`: all 5 jobs passed.

**Files:** `docs/LEGACY_DB_READ_ONLY_VERIFICATION.md`, `README.md`,
`docs/DB_ADOPTION_AND_DEPLOY.md`, `PROJECT_STATUS.md`, `HANDOFF.md`,
`CHANGELOG.md`.

## 2026-12-25 — Audit priority fixes: compute limits, job caps and combined upload streaming

**Why.** The security and availability audit found unbounded expensive compute
endpoints, no F-2 outstanding-job cap, object-before-row writes (F-4), and a
combined upload that read every file before checking the total byte cap.

**What changed.**
- `app/rate_limit.py`, `app/main.py`: added `TieredSlidingWindowLimiter` and
  `ComputeRateLimitMiddleware` with a per-client and a global budget for all
  expensive compute endpoints, spent before FastAPI reads the body. Refusals
  are consistent `429` responses with `Retry-After` and `Cache-Control:
  no-store`. The existing trusted-proxy-aware client key and bounded client
  table are reused. Counters are documented as in memory per process.
- `app/jobs.py`, `app/storage.py`, `app/client_session.py`: implemented F-4
  rows-before-object-before-publish ordering for every queued job type, and
  F-2 admission caps for queued plus processing jobs, globally and per owner,
  including retries. Admission and insert/reset share one transaction guarded by
  a PostgreSQL advisory lock (SQLite: process lock and `BEGIN IMMEDIATE`).
  Refused writes leave no rows, objects, cookies or newly created owner rows.
- `app/main.py`: `/api/analyze-combined` checks file count before reading and
  enforces the per-file and cumulative limits chunk by chunk, stopping the read
  as soon as a limit is crossed.
- `.env.example`, `.github/workflows/ci.yml`: documented new configuration and
  added PostgreSQL job-admission tests to the PostgreSQL 16 CI job; the SQLite
  backend job ignores both PostgreSQL-only modules.
- Tests: added `tests/test_compute_rate_limit.py`,
  `tests/test_job_admission.py`, `tests/test_jobs_postgres.py` and
  `tests/test_combined_upload_limit.py`; `tests/conftest.py` resets compute
  counters between tests.
- PR #14 merged while this work was in progress, so `develop` `89610d3` was
  merged into the feature branch without rebasing or force-pushing.
- Updated README, PROJECT_STATUS, KNOWN_ISSUES and HANDOFF with configuration,
  transaction design, limitations and test evidence.

**Tests.** On the merged tree, full backend suite: **842 passed**, 29 existing
warnings (excludes PostgreSQL-only modules). Local PostgreSQL 16.2: **29
passed** (`tests/test_migrations_postgres.py` 25,
`tests/test_jobs_postgres.py` 4), including concurrent admission and retry
races. Focused compute rate-limit, job-admission and combined-upload suites
passed. Frontend, E2E and Docker were not run because those areas were not
changed.

**Files:** `app/rate_limit.py`, `app/main.py`, `app/jobs.py`, `app/storage.py`,
`app/client_session.py`, `.env.example`, `.github/workflows/ci.yml`,
`tests/conftest.py`, `tests/test_compute_rate_limit.py` (new),
`tests/test_job_admission.py` (new), `tests/test_jobs_postgres.py` (new),
`tests/test_combined_upload_limit.py` (new), `README.md`,
`PROJECT_STATUS.md`, `KNOWN_ISSUES.md`, `HANDOFF.md`, `CHANGELOG.md`.

## 2026-12-26 — Phase 2: distributed shared rate limiting with Redis

**Why.** The PR #15 limiter kept per-client and global counters in each API
process, so multiple API processes or instances each allowed the full budget.
Deployments that run several API processes need shared, atomic counters without
assuming Redis exists in production.

**What changed.**
- `app/rate_limit.py`: kept `memory` as the default backend and added
  `RedisSlidingWindowLimiter` and `RedisTieredSlidingWindowLimiter`. Each uses
  an atomic Lua sliding-window script with Redis server `TIME`, sorted sets,
  per-key TTLs, an atomic global plus per-client check, and a bounded client
  index. `DATALENS_RATE_LIMIT_BACKEND=redis` enables it;
  `DATALENS_RATE_LIMIT_REDIS_URL` and related validation/settings are documented
  in `.env.example`. Configuration is validated at startup and errors name the
  setting without printing values or credentials.
- `app/rate_limit.py`, `app/main.py`: middleware uses async limiter checks and
  returns `503` with `Retry-After`, `Cache-Control: no-store` and a generic
  detail when Redis fails, times out or returns an invalid reply. The share-read
  path maps the same failure to `503`. No fallback to memory and no unlimited
  mode. A per-process circuit breaker fails closed during the retry delay and
  probes again automatically. Redis clients close on lifespan shutdown.
- `requirements.txt`: listed `redis>=5.0` directly. `docker-compose.yml`: local
  API defaults to Redis database 2 (separate from the Celery broker and result
  backend), opt-out with `memory`. `.env.example`: documents all configuration
  and defaults to memory. `render.yaml` and production deployment settings were
  not changed.
- `.github/workflows/ci.yml`: backend job runs a Redis 7 service with
  `DATALENS_TEST_REDIS_URL=redis://localhost:6379/15` and
  `DATALENS_TEST_REDIS_REQUIRED=1`.
- `tests/test_distributed_rate_limit.py` (new): 26 real-Redis tests for shared
  counters, atomic concurrency, expiry, bounded keys, trusted proxies, fail-closed
  503 behavior, timeout and recovery, invalid/missing configuration, and two
  real API processes sharing one Redis.
- Updated README, PROJECT_STATUS, KNOWN_ISSUES, DECISIONS (ADR-006), HANDOFF and
  CHANGELOG with architecture, configuration, failure behavior, limitations and
  test commands.

**Tests.** Focused real-Redis module plus existing share/compute rate-limit
suites: **83 passed**. Full backend suite with local Redis 7.2.5:
**868 passed**, 29 existing warnings (excludes PostgreSQL-only modules).
PostgreSQL job tests were not affected and were not rerun. Frontend/E2E were
not affected; Docker/Compose CLI validation was not run because Docker is not
available in the workspace, though `docker-compose.yml`,
`.github/workflows/ci.yml` and `render.yaml` parsed successfully with PyYAML.

**Files:** `app/rate_limit.py`, `app/main.py`, `requirements.txt`,
`docker-compose.yml`, `.env.example`, `.github/workflows/ci.yml`,
`tests/test_distributed_rate_limit.py` (new), `README.md`, `PROJECT_STATUS.md`,
`KNOWN_ISSUES.md`, `DECISIONS.md`, `HANDOFF.md`, `CHANGELOG.md`.

## 2026-12-26 — PR #16 follow-up: atomic Redis limiter initialization

**Why.** Concurrent sync and async callers could observe partial Redis
initialization because `_sync_client` was published before script registrations
and the error tuple were complete. A failed registration could also leave
partially published clients behind.

**What changed.** `_RedisLimiterBase._ensure_clients` now builds both clients,
both Lua script registrations and the error tuple privately, validates them,
then publishes one immutable `_RedisClientState` under the lock. Failed builds
close created clients and leave no state so a retry starts fresh. Close/aclose
clear the whole state together; read-only properties keep the old private
attribute names without exposing partial state. Redis behavior, limits,
fail-closed handling and memory backend are unchanged.

**Tests.** Added deterministic real-Redis cold-start concurrency and
failed-initialization retry tests using barriers/events. Focused rate-limit
suites: **85 passed** (28 real-Redis). Full backend suite with real Redis:
**870 passed**, 29 existing warnings. PostgreSQL tests were unaffected and not
rerun.

**Files:** `app/rate_limit.py`, `tests/test_distributed_rate_limit.py`,
`README.md`, `PROJECT_STATUS.md`, `HANDOFF.md`, `CHANGELOG.md`.

## 2026-12-26 — Phase 3: rate-limit observability and operational monitoring

**Why.** The PR #16 Redis rate limiter had fail-closed behavior and a circuit
breaker but no operational metrics, structured logs or separate readiness view.
Operators could not see allowed/429/503 outcomes, Redis latency or failure types,
circuit transitions, client-index exhaustion or initialization failures, and had
no safe dependency-readiness signal distinct from liveness.

**What changed.**
- `app/rate_limit.py`: added a thread-safe, in-process `RateLimitMetrics` registry
  with fixed label vocabularies and a JSON snapshot. Metrics cover request
  outcomes by memory/Redis backend, Redis command latency histogram, Redis
  failure categories (connection, timeout, script, protocol, redis_error),
  initialization failures, circuit-breaker transitions (open, retry, recovery)
  and client-index capacity exhaustion. Redis Lua scripts return a third safe
  reason code to distinguish index exhaustion from an ordinary budget refusal;
  the wait result and HTTP response shapes are unchanged.
- `app/rate_limit.py`: added structured `app.rate_limit` logs for significant
  events only (429 rejections, 503 fail-closed responses, Redis failures,
  initialization failures, client-index exhaustion, circuit transitions).
  Successful requests are not logged. Logs include event type, backend and safe
  categories only; no client key, IP, header, body, path, Redis URL, credential
  or exception text. Memory and Redis limiters now carry a fixed limiter role and
  backend for bounded labels.
- `app/rate_limit.py`, `app/main.py`: added `limiter_diagnostics()` and read-only
  health routes. `GET /api/health` stays liveness only and never touches Redis.
  `GET /api/health/ready` reports backend, Redis reachability (read-only PING),
  circuit state, safe error category and operational status (`200`/`503`) without
  spending budgets or mutating circuit state. `GET /api/health/metrics` returns
  the safe metrics snapshot. `_enforce_rate_limit` counts and logs share-read
  503s; middleware does the same for share-create and compute 503s.
- `tests/test_rate_limit_observability.py` (new): 12 tests covering memory and
  real Redis metrics for allowed/429/503, Redis latency, real connection/timeout/
  script failures, circuit open/retry/recovery and recovery after a real
  `CLIENT PAUSE`, failed initialization with retry, client-index exhaustion,
  bounded metric cardinality, no secrets in logs/metrics/diagnostics, and health
  and readiness during Redis outages. `tests/conftest.py` resets metrics between
  tests.
- No Prometheus or other monitoring dependency was added. Existing project
  logging conventions and the existing `/api/health` contract are preserved.
  `render.yaml`, production secrets, databases, Celery, retention settings and
  rate-limit thresholds were not changed.
- Updated README, PROJECT_STATUS, KNOWN_ISSUES, DECISIONS (ADR-007), HANDOFF and
  CHANGELOG with metrics, events, health semantics, limitations and evidence.

**Tests.** Focused observability plus distributed/share/compute rate-limit
suites: **97 passed** (12 new observability + 28 distributed + 57 existing),
using a real local Redis 7.2.5. Full backend suite with real Redis: **882
passed**, 29 existing warnings (PostgreSQL-only modules excluded and not rerun).
Frontend/E2E were not run because no frontend code changed; Docker was not run
because it is unavailable in the workspace.

**Files:** `app/rate_limit.py`, `app/main.py`,
`tests/test_rate_limit_observability.py` (new), `tests/conftest.py`,
`README.md`, `PROJECT_STATUS.md`, `KNOWN_ISSUES.md`, `DECISIONS.md`,
`HANDOFF.md`, `CHANGELOG.md`.

## 2026-12-26 — Phase 4: operational safety for rate limiting

**Why.** The Phase 3 metrics endpoint was readable without authorization, and
rate-limit configuration still silently fell back on some bad values. Operators
also had metrics and logs but no documented alert rules or incident steps.

**What changed.**
- `app/rate_limit.py`, `app/main.py`: protected `GET /api/health/metrics` with an
  operator bearer token from `DATALENS_METRICS_TOKEN`. The token must be 32 to
  512 visible ASCII characters with no spaces, is validated at startup, is not
  stored in the config object, and is compared with `hmac.compare_digest`.
  Unset or invalid configuration returns `503`; missing, malformed, or wrong
  authorization returns `401` with `WWW-Authenticate: Bearer`; authorized
  responses return `200` with `Cache-Control: no-store`. Supplied tokens and
  authorization headers are never logged. `/api/health` and
  `/api/health/ready` stay public and do not spend budgets. Metrics reads remain
  read-only and do not create Redis keys or change circuit state.
- `app/rate_limit.py`: made startup validation strict for backend, Redis URL
  shape, key prefix, maximum clients, Redis timeout/retry/Retry-After, share and
  compute windows and thresholds, trusted proxies, and the metrics token. Bad
  values now raise `RateLimitConfigurationError` naming the setting without
  printing its value, URL, or credentials. Windows require at least 1 second;
  counts and capacities are positive integers; trusted proxies is non-negative.
  Default `memory` backend and Redis fail-closed behavior are unchanged. A valid
  Redis URL may remain set with `memory` because local Compose keeps it for an
  opt-out; a malformed URL is rejected.
- `docs/RATE_LIMIT_OPERATIONS_RUNBOOK.md` (new): vendor-neutral alert rules and
  response steps for sustained 503s, circuit opening/failure to recover, Redis
  initialization failures, Redis command latency, client-index exhaustion, and
  Redis connection failures. Each rule includes signal, suggested warning and
  critical thresholds, evaluation window and recovery, likely causes,
  investigation, safe mitigation, and owner placeholder
  `RATE_LIMIT_OPERATIONS_OWNER_TBD`. Alert delivery is not configured or
  active; no provider or destination was invented.
- `tests/test_rate_limit_operational_safety.py` (new): 61 tests for authorized,
  unauthorized, malformed and missing metrics access, constant-time comparison,
  valid/boundary/invalid startup config, secret-free errors, subprocess startup
  failure, and real-Redis read-only metrics access with an open circuit.
  `tests/test_rate_limit_observability.py` now authenticates the metrics
  endpoint; `tests/conftest.py` provides a test-only token fixture.
- Updated `.env.example`, README, PROJECT_STATUS, KNOWN_ISSUES, DECISIONS
  (ADR-008), HANDOFF and CHANGELOG. No Render, production Redis, secret,
  database, Celery, retention or rate-limit threshold change was made.

**Tests.** New operational-safety tests: **61 passed**. Focused suites (new +
observability + distributed + share/compute): **158 passed** with real local
Redis 7.2.5. Full backend suite with real Redis: **943 passed**, 29 existing
warnings (PostgreSQL-only modules excluded and not rerun). Frontend, E2E,
Docker and PostgreSQL-only modules were not run because no frontend, deploy,
container or database code changed.

**Files:** `app/rate_limit.py`, `app/main.py`,
`tests/test_rate_limit_operational_safety.py` (new), `tests/conftest.py`,
`tests/test_rate_limit_observability.py`, `.env.example`, `README.md`,
`PROJECT_STATUS.md`, `KNOWN_ISSUES.md`, `DECISIONS.md`,
`docs/RATE_LIMIT_OPERATIONS_RUNBOOK.md` (new), `HANDOFF.md`, `CHANGELOG.md`.

## 2026-12-29 — Phase 5: load testing, concurrency and Redis failure drills

**Why.** The Redis-backed limiter and protected endpoints had correctness tests
but no repeatable load measurement, no concurrent multi-process budget check and
no controlled Redis failure drills. We needed measured local baselines and
evidence for fail-closed behavior, recovery and bounded resource use.

**What changed.**
- `scripts/load_harness.py` (new), `scripts/rate_limit_load_test.py` (new),
  `scripts/rate_limit_failure_drills.py` (new): local-only loopback tools that
  start dedicated Redis and uvicorn API processes with synthetic payloads.
  Load scenarios cover normal traffic, sudden spikes, sustained concurrency,
  many distinct clients, two API processes sharing per-client and global
  budgets, boundary/reset, simultaneous same-client requests and mixed
  share/compute traffic. Drills cover Redis down before/after startup, slow
  timeout (`CLIENT PAUSE`), recovery, empty restart, ACL-denied script commands
  and client-index exhaustion, plus three recovery cycles. Reports include RPS,
  status rates, p50/p95/p99 latency, Redis command latency, CPU/memory and
  metrics-consistency checks.
- `tests/test_rate_limit_load_resilience.py` (new): 5 deterministic tests for
  concurrent shared budgets across two real API processes, process restart with
  Redis available, counter expiry/recovery and fail-closed startup. Runs in the
  existing backend CI job; load and drill scripts are not collected by pytest.
- `app/main.py`: `GET /api/share/{token}` rate-limit `429` now includes
  `Cache-Control: no-store`, matching the other `429` and `503` paths. Found by
  the mixed load scenario. Regression assertions added in
  `tests/test_rate_limit.py` and `tests/test_distributed_rate_limit.py`.
- `docs/RATE_LIMIT_LOAD_AND_FAILURE_TESTS.md` (new): measured local baseline,
  environment, reproduction commands, drill results, defect/fix, CI decision
  and limitations. Updated `README.md`, `PROJECT_STATUS.md`, `KNOWN_ISSUES.md`,
  `DECISIONS.md` (ADR-009), `HANDOFF.md`, `CHANGELOG.md`. No Render, production
  Redis, production secret, database, Celery, retention, deployment or
  rate-limit threshold change was made.

**Tests.** New resilience tests: **5 passed** (~25 s) with real Redis 7.2.5.
Full backend suite with real Redis: **948 passed**, 29 existing warnings
(PostgreSQL-only modules excluded and not rerun). All 9 load scenarios passed
and all 8 drills passed (233 checks) locally on the 2-vCPU VM; measured baseline
is local only.

**Files:** `app/main.py`, `scripts/load_harness.py` (new),
`scripts/rate_limit_load_test.py` (new),
`scripts/rate_limit_failure_drills.py` (new),
`tests/test_rate_limit_load_resilience.py` (new), `tests/test_rate_limit.py`,
`tests/test_distributed_rate_limit.py`,
`docs/RATE_LIMIT_LOAD_AND_FAILURE_TESTS.md` (new), `README.md`,
`PROJECT_STATUS.md`, `KNOWN_ISSUES.md`, `DECISIONS.md`, `HANDOFF.md`,
`CHANGELOG.md`.

## 2027-01-01 — Phase 7: storage, database and job-lifecycle hardening

**Why.** The Phase 6 audit found three high-confidence defects: a malformed
object-storage URL could silently fall back to local disk; database connections
had no configured timeouts/pool limits and readiness did not check the
PostgreSQL, storage or broker dependencies required by the operating mode; and
a retried old job could be swept as stale from its original creation time,
deleting its upload.

**What changed.**
- `app/storage.py`: added strict configuration validation and
  `StorageConfigurationError`. Unset/empty URL keeps local disk; valid
  `s3://bucket[/prefix]` selects S3; malformed/unsupported URLs, invalid bucket
  or prefix and invalid `AWS_ENDPOINT_URL_S3` fail startup. Errors never echo
  URLs or credentials. `validate_configuration()` is called by API lifespan,
  worker startup, migration CLI and Alembic environment. Added bounded
  `check_storage_ready()` (writable local data directory or one S3 HeadBucket).
- `app/database.py`: added validated connection timeout, pool size/overflow/
  wait/recycle and PostgreSQL statement/lock/idle-in-transaction timeout
  settings with conservative defaults; SQLite keeps only SQLite-compatible
  options. Added bounded read-only `check_database_ready()` returning fixed
  safe categories.
- `app/main.py`: `GET /api/health` remains liveness only.
  `GET /api/health/ready` now reports mode-aware database, storage, broker and
  limiter status; optional dependencies are `not_required`; required outages
  return `503` with safe categories only. Startup validates database and
  storage configuration.
- `app/jobs.py`: added `attempt_queued_at` config timestamp for new jobs and
  transactional retry reset; stale sweep measures queued age from the current
  attempt (published and unpublished cutoffs unchanged); `created_at` is
  preserved and legacy rows fall back to it. No schema migration was needed.
- `app/worker.py`, `app/migrate.py`, `migrations/env.py`: consistent startup
  configuration validation.
- `tests/test_storage_configuration.py`, `tests/test_database_readiness.py`
  (new), retry/sweep regression tests in `tests/test_jobs.py`, and real
  PostgreSQL 16 tests in `tests/test_jobs_postgres.py`.
- Updated `.env.example`, README, PROJECT_STATUS, KNOWN_ISSUES, HANDOFF and
  CHANGELOG. Remaining Phase 6 findings stay open; no Render, production
  database/S3/Redis/secret, Celery, retention or deployment change was made.

**Limits.** Real S3/S3-compatible provider store/read/delete was not tested.
Readiness S3 uses a bounded HeadBucket that needs bucket head permission. This
is not a production-readiness claim.

## 2027-01-02 — Phase 8: transactional share store and quota safety

**Why.** The Phase 6 audit found M-2: database-backed share creation had no
concurrency lock around quota checks and eviction, and object payloads were
deleted before the database transaction committed. Reproduced on the previous
code: two concurrent SQLite creates with `MAX_ENTRIES=1` committed 2 rows, and
a failed commit after eviction left a committed row whose object was deleted.

**What changed.**
- `app/share_store.py`: creation, expired-row pruning, per-client/global
eviction and insertion now share one transaction under a transaction-scoped
PostgreSQL advisory lock (`SHARE_LOCK_KEY`, separate from job admission).
SQLite uses a process lock plus `BEGIN IMMEDIATE`. Get/revoke dead-row cleanup
uses the same lock. Existing quota values and oldest-expiring-first ordering
are unchanged.
- Deletion is post-commit: database rows are removed or revoked first and their
object URIs are collected. Only after commit does cleanup check that no other
non-revoked committed share references the URI, then call
`storage.delete_object`. Failed insert/quota/rollback removes the new
unreferenced object; ambiguous commit failure leaves the new object in place.
Deletion or reference-check failures keep committed state intact and are best
effort; no durable cleanup record or automatic retry is added. Repeated helper
calls are safe and idempotent.
- `tests/test_share_store_transactions.py` (new): rollback, insert/quota/commit
failure, deletion ordering, deletion failure, idempotent cleanup, shared
reference protection, expired links and SQLite concurrency races.
- `tests/test_share_store_postgres.py` (new): real PostgreSQL 16 rollback and
post-commit deletion tests plus separate-process global and per-client quota
tests. `.github/workflows/ci.yml` runs the new file in the PostgreSQL 16 job.
- Updated README, PROJECT_STATUS, KNOWN_ISSUES, DECISIONS (ADR-010), HANDOFF
and CHANGELOG. No quota or retention default, outbox, backup/restore, queue,
Celery, auth, frontend, Render or deployment change was made.

**Limits.** Orphan objects can remain if post-commit deletion fails; there is
no durable retry/outbox. SQLite locking is for single-process development and
tests. Real S3 provider deletion was not tested. This is not a
production-readiness claim.

**Files:** `app/share_store.py`, `tests/test_share_store_transactions.py`
(new), `tests/test_share_store_postgres.py` (new), `.github/workflows/ci.yml`,
`README.md`, `PROJECT_STATUS.md`, `KNOWN_ISSUES.md`, `DECISIONS.md`,
`HANDOFF.md`, `CHANGELOG.md`.

## 2027-01-02 — Phase 8.1: share-store review hardening

**Why.** Fresh review of the Phase 8 implementation simplified locking and
post-commit cleanup and closed test gaps without changing behavior or scope.

**What changed.**
- `app/share_store.py`: `_locked_share_session()` yields only the session and
  accepts an optional commit-state object; SQLite lock release is in a nested
  `finally` so a session close error cannot leak the process lock. Post-commit
  reference lookup is one targeted SQL query on the JSON `uri` field instead of
  loading every non-revoked row. `get_share()` reads object storage after its
  database session closes. Lock key, transaction scope, post-commit ordering,
  quota values, eviction order and share formats are unchanged.
- Tests: added deterministic SQLite tests for concurrent revocation and
  creation, expiration cleanup concurrent with eviction, shared reference
  survival on eviction, reference-check failure, and commit-success-then-error;
  commit-failure tests now assert the new object is kept. Added real
  PostgreSQL 16 tests for rollback preserving committed objects, deletion
  failure preserving committed state, and multi-process revocation with
  creation.
- Updated README, PROJECT_STATUS, KNOWN_ISSUES, DECISIONS (ADR-010 hardening
  note), HANDOFF and CHANGELOG.

**Limits.** Post-commit cleanup remains best effort with no durable outbox or
retry. The reference check runs after the quota lock is released; the API never
reuses a stored share object URI, so concurrent API requests cannot add a new
shared reference to a URI being deleted. SQLite locking remains single-process
for tests/development; real S3 deletion was not tested. No quota or retention
default, queue, Celery, auth, frontend, Render or deployment change was made.

**Files:** `app/share_store.py`, `tests/test_share_store_transactions.py`,
`tests/test_share_store_postgres.py`, `README.md`, `PROJECT_STATUS.md`,
`KNOWN_ISSUES.md`, `DECISIONS.md`, `HANDOFF.md`, `CHANGELOG.md`.
