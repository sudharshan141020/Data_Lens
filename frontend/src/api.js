// Same-origin by default (the built frontend is served by the same FastAPI
// process as the API). VITE_API_BASE can override this for local dev when
// running `npm run dev` separately from the backend.
const API_BASE = import.meta.env.VITE_API_BASE || '';

// A deployment that runs a worker (DATALENS_ANALYZE_MODE=celery) answers
// /api/analyze with 202 and a job id instead of the analysis, so the upload
// returns immediately and the work happens in the background. Polling here, in
// the API client, keeps that invisible to every component: analyzeFile still
// resolves to exactly one analysis object, whether the server ran it inline or
// queued it.
const JOB_POLL_FALLBACK_MS = 1000;
// A newly accepted job can come back with a tiny or nonsensical hint; nothing
// may poll the server faster than this, so a bad value cannot become a tight loop.
const JOB_POLL_MIN_INTERVAL_MS = 500;
// Between polls the wait grows from the server's hint up to this ceiling, so a
// job waiting in a long queue is not polled thousands of times while it waits.
const JOB_POLL_MAX_INTERVAL_MS = 30 * 1000;
// How many polls in a row may fail to produce a job row (a dropped connection, a
// 5xx, a body that is not the row) before the browser stops asking. None of those
// say the job failed: it may still be running on the server.
const JOB_POLL_MAX_CONSECUTIVE_FAILURES = 5;

// The server's suggested wait, in milliseconds, held inside a sane range. A hint
// that is missing, zero, negative, not a number or infinite is not a schedule, so
// the default is used instead; a valid hint is never allowed below the floor.
function suggestedPollMs(body) {
  const hint = body && body.poll_after_seconds;
  const hintedMs = typeof hint === 'number' && Number.isFinite(hint) && hint > 0
    ? hint * 1000
    : JOB_POLL_FALLBACK_MS;
  return Math.max(JOB_POLL_MIN_INTERVAL_MS, Math.min(hintedMs, JOB_POLL_MAX_INTERVAL_MS));
}

// The first wait is the server's hint; after that each wait grows by half again,
// never below the hint and never past the ceiling.
function nextPollWaitMs(waitMs, suggestedMs) {
  if (waitMs === null) return suggestedMs;
  return Math.min(JOB_POLL_MAX_INTERVAL_MS, Math.max(suggestedMs, waitMs * 1.5));
}

// A deliberate abort (the analyzing view was left) is not a polling failure: it
// is never counted towards the retry limit and never becomes a user-facing
// error. It also never asks the server to cancel anything -- aborting a GET only
// closes this browser's end of it, and the job keeps running.
function pollAbortError() {
  return new DOMException('The job polling was stopped.', 'AbortError');
}

// The wait before the next poll, interruptible: leaving the view during a 30 s
// wait must not still send one more request. The timer is always cleared, so an
// aborted poll leaves nothing pending.
function pollDelay(ms, signal) {
  return new Promise((resolve, reject) => {
    if (signal?.aborted) { reject(pollAbortError()); return; }
    const onAbort = () => { clearTimeout(timer); reject(pollAbortError()); };
    const timer = setTimeout(() => {
      signal?.removeEventListener('abort', onAbort);
      resolve();
    }, ms);
    signal?.addEventListener('abort', onAbort, { once: true });
  });
}

// Polls one job row to a terminal state and resolves with the whole poll body,
// because an analysis job carries `result` while an export job carries
// `download_url` instead. Components never see this: each caller below turns
// the body back into the value its inline (non-queued) counterpart returns.
//
// There is deliberately no client-side deadline. A worker's hard limit is one
// hour and an accepted job can wait behind others, so a browser that gave up
// early would report a failure for work that is still running. Only the server
// ends this loop: a completed job, a genuine failure from the worker or the
// stale-job sweep, or a cancelled job. Until then it keeps polling, backing off
// to JOB_POLL_MAX_INTERVAL_MS.
//
// A poll that fails for a reason that says nothing about the job is retried on
// the same backoff instead of being reported as a failed job: a dropped
// connection, an HTTP 5xx, or a response body that is not the job row (a proxy's
// HTML error page, say). Only JOB_POLL_MAX_CONSECUTIVE_FAILURES in a row is a
// reason to stop, and even then the message says the job may still be running.
// An ordinary 4xx is a real answer about this job and is reported immediately.
//
// An optional `signal` stops the loop when the view that started it goes away:
// the request in flight and the wait before the next one are both interruptible,
// and the rejection is an AbortError rather than a failure of the job.
async function pollJob(jobId, failureMessage, { signal } = {}) {
  const url = `${API_BASE}/api/jobs/${encodeURIComponent(jobId)}`;
  let waitMs = null;
  let consecutiveFailures = 0;
  for (;;) {
    // An already-aborted signal never sends a request at all.
    if (signal?.aborted) throw pollAbortError();

    // One poll attempt. A dropped connection and a body that is not the job row
    // (an HTML error page, say) both leave `body` null: a transient failure below.
    let res = null;
    let body = null;
    try {
      res = await fetch(url, { signal });
      body = await res.json();
    } catch (e) {
      // A poll cancelled from here is not a failure of the job or of the link.
      if (signal?.aborted) throw pollAbortError();
      // Offline, DNS failure, reset connection, or a body that is not JSON.
    }

    // A 4xx is a definite answer about this job (gone, forbidden, ...), not a hiccup.
    if (res !== null && res.status >= 400 && res.status < 500) {
      throw new Error(typeof body?.detail === 'string' ? body.detail : 'The job could not be read.');
    }

    if (res !== null && res.ok && body !== null) {
      consecutiveFailures = 0;
      if (body.status === 'completed') {
        return body;
      }
      if (body.status === 'failed' || body.status === 'cancelled') {
        // The worker reports the same message the inline path would have returned.
        throw new Error(body.error?.message || failureMessage);
      }
      waitMs = nextPollWaitMs(waitMs, suggestedPollMs(body));
      await pollDelay(waitMs, signal);
      continue;
    }

    // A network error, an HTTP 5xx, or a body that was not the job row: retry,
    // because none of those say the job failed.
    consecutiveFailures += 1;
    if (consecutiveFailures >= JOB_POLL_MAX_CONSECUTIVE_FAILURES) {
      throw new Error(
        'This job may still be running, but its status could not be checked. Reload the page to check again.',
      );
    }
    waitMs = nextPollWaitMs(waitMs, JOB_POLL_FALLBACK_MS);
    await pollDelay(waitMs, signal);
  }
}

async function pollAnalysisJob(jobId, options) {
  const body = await pollJob(jobId, 'The analysis failed.', options);
  if (!body.result) throw new Error('The analysis finished, but its result is no longer available.');
  return body.result;
}

// A completed export job points at its rendered file; fetching it is a second
// request, so the bytes are only transferred once the work is actually done.
async function fetchJobArtifact(jobId, failureMessage) {
  const body = await pollJob(jobId, failureMessage);
  if (!body.download_url) throw new Error('The export finished, but its file is no longer available.');
  const res = await fetch(`${API_BASE}${body.download_url}`);
  if (!res.ok) throw new Error(failureMessage);
  return res;
}

export async function analyzeFile(file, columnOverrides, { signal, onJobQueued } = {}) {
  const formData = new FormData();
  formData.append('file', file);
  if (columnOverrides && Object.keys(columnOverrides).length > 0) {
    formData.append('column_overrides', JSON.stringify(columnOverrides));
  }

  // The upload itself is deliberately not abortable: the server may already have
  // accepted it, and its response is what carries the job id the polling (and a
  // later resume) needs. Only the polling that follows stops with the view.
  const res = await fetch(`${API_BASE}/api/analyze`, {
    method: 'POST',
    body: formData,
  });

  const body = await res.json();

  if (res.status === 202) {
    if (!body.job_id) throw new Error('The server queued this analysis but returned no job id.');
    // Reported as soon as the server accepts the job, so a view that is left
    // before the result can pick the same job up again instead of starting over.
    if (onJobQueued) onJobQueued(body.job_id);
    return pollAnalysisJob(body.job_id, { signal });
  }

  if (!res.ok) {
    const message = typeof body.detail === 'string'
      ? body.detail
      : 'The file could not be analyzed. Check that it is a valid file.';
    throw new Error(message);
  }

  return body;
}

// Re-attaches to a queued analysis whose browser-side polling was stopped because
// its view was left. The job never stopped: this only resumes checking the same
// job id, so a result that arrived meanwhile is returned instead of lost.
export async function resumeAnalysisJob(jobId, options) {
  return pollAnalysisJob(jobId, options);
}

export async function analyzeCombined(files, { signal, onJobQueued } = {}) {
  const formData = new FormData();
  files.forEach((f) => formData.append('files', f));

  const res = await fetch(`${API_BASE}/api/analyze-combined`, {
    method: 'POST',
    body: formData,
  });

  const body = await res.json();

  // A worker deployment queues the combination like any other analysis: the
  // same /api/jobs/{id} row and `result` field, so it takes the same signal and
  // resume path. Leaving the combining view stops this loop; the job does not.
  if (res.status === 202) {
    if (!body.job_id) throw new Error('The server queued this combination but returned no job id.');
    if (onJobQueued) onJobQueued(body.job_id);
    const state = await pollJob(body.job_id, 'The files could not be combined.', { signal });
    if (!state.result) throw new Error('The combination finished, but its result is no longer available.');
    return state.result;
  }

  if (!res.ok) {
    const message = typeof body.detail === 'string'
      ? body.detail
      : 'The files could not be combined.';
    throw new Error(message);
  }

  return body;
}

export async function analyzeJoined(fileA, fileB, { signal, onJobQueued } = {}) {
  const formData = new FormData();
  formData.append('files', fileA);
  formData.append('files', fileB);

  const res = await fetch(`${API_BASE}/api/analyze-joined`, {
    method: 'POST',
    body: formData,
  });

  const body = await res.json();

  // Same queued-job contract as the combined endpoint: poll the job id, and
  // stop polling (never the job) when the joining view is left.
  if (res.status === 202) {
    if (!body.job_id) throw new Error('The server queued this join but returned no job id.');
    if (onJobQueued) onJobQueued(body.job_id);
    const state = await pollJob(body.job_id, 'The files could not be joined.', { signal });
    if (!state.result) throw new Error('The join finished, but its result is no longer available.');
    return state.result;
  }

  if (!res.ok) {
    const message = typeof body.detail === 'string'
      ? body.detail
      : 'The files could not be joined.';
    throw new Error(message);
  }

  return body;
}

export async function compareFiles(fileA, fileB, { signal, onJobQueued } = {}) {
  const formData = new FormData();
  formData.append('file_a', fileA);
  formData.append('file_b', fileB);

  const res = await fetch(`${API_BASE}/api/compare`, {
    method: 'POST',
    body: formData,
  });

  const body = await res.json();

  if (res.status === 202) {
    if (!body.job_id) throw new Error('The server queued this comparison but returned no job id.');
    // A queued comparison is an ordinary analysis job row (job_type "compare"),
    // polled through the same /api/jobs/{id} and carrying the same `result`
    // field, so it takes the same signal and the same resume path as
    // analyzeFile: leaving the comparing view stops this loop, and the job id
    // is what lets the view resume checking it.
    if (onJobQueued) onJobQueued(body.job_id);
    const state = await pollJob(body.job_id, 'The files could not be compared.', { signal });
    if (!state.result) throw new Error('The comparison finished, but its result is no longer available.');
    return state.result;
  }

  if (!res.ok) {
    const message = typeof body.detail === 'string'
      ? body.detail
      : 'The files could not be compared.';
    throw new Error(message);
  }

  return body;
}


export const SAMPLE_DATASETS = [
  {
    id: 'sales',
    label: 'Sales',
    filename: 'demo-sales-data.csv',
    description: '600 orders — regions, categories, profit, and discounts',
  },
  {
    id: 'healthcare',
    label: 'Healthcare',
    filename: 'sample-healthcare-data.csv',
    description: '1,200 patient records — conditions, admissions, and billing',
  },
  {
    id: 'manufacturing',
    label: 'Manufacturing',
    filename: 'sample-manufacturing-data.csv',
    description: '1,500 production records — defect rates, downtime, and output',
  },
];

export async function loadSampleFile(filename) {
  const res = await fetch(`/${filename}`);
  if (!res.ok) throw new Error('Could not load that sample dataset.');
  const blob = await res.blob();
  return new File([blob], filename, { type: 'text/csv' });
}

// The server looked at what is about to be PUBLISHED and found personal data. `findings`
// are column names and kinds only (never values) -- see app/share_guard.py.
export class PersonalDataError extends Error {
  constructor(message, findings) {
    super(message);
    this.name = 'PersonalDataError';
    this.findings = Array.isArray(findings) ? findings : [];
  }
}

// `acknowledge` is the deliberate "share it as is" decision (the dialog's "Continue without
// masking"). It is sent only when true, so an ordinary request is byte-for-byte what it was.
// Returns { url, token, revokeToken }: the URL is what gets pasted, and the other two are
// kept in this tab so the link can be revoked before its 24 hours are up. `revokeToken` is
// the creator's proof of ownership and is deliberately NOT part of the URL.
export async function createShareLink(fileName, kpis, v2, { acknowledge = false } = {}) {
  const body = { file_name: fileName, kpis: kpis || {}, v2 };
  if (acknowledge) body.acknowledge_personal_data = true;
  const res = await fetch(`${API_BASE}/api/share`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  });

  if (!res.ok) {
    let message = 'The share link could not be created.';
    let detail = null;
    try {
      detail = await res.json();
      if (typeof detail.detail === 'string') message = detail.detail;
    } catch (e) { /* non-JSON error body -- keep the default message */ }
    if (res.status === 409 && detail?.code === 'personal_data') throw new PersonalDataError(message, detail.findings);
    throw new Error(message);
  }

  const data = await res.json();
  return {
    url: `${window.location.origin}${data.share_path}`,
    token: data.token,
    revokeToken: data.revoke_token || null,
  };
}

// Deletes a link created in this tab. Both parts are needed: the URL token says WHICH
// link, and the revoke token proves you are the one who made it (the URL alone is public,
// which is why it cannot also be the credential). 204 on success; a wrong key is a 403.
export async function revokeShareLink(token, revokeToken) {
  const res = await fetch(`${API_BASE}/api/share/${encodeURIComponent(token)}`, {
    method: 'DELETE',
    headers: { 'X-Share-Revoke': revokeToken },
  });

  if (!res.ok) {
    let message = 'The share link could not be revoked.';
    try {
      const body = await res.json();
      if (typeof body.detail === 'string') message = body.detail;
    } catch (e) { /* non-JSON error body -- keep the default message */ }
    throw new Error(message);
  }
}

export async function fetchSharedAnalysis(token) {
  const res = await fetch(`${API_BASE}/api/share/${token}`);
  if (!res.ok) {
    let message = 'This share link has expired or doesn\'t exist.';
    try {
      const body = await res.json();
      if (typeof body.detail === 'string') message = body.detail;
    } catch (e) { /* non-JSON error body -- keep the default message */ }
    throw new Error(message);
  }
  return res.json();
}

export async function downloadCleanedCsv(sourceFile, fileName) {
  const formData = new FormData();
  formData.append('file', sourceFile);

  let res = await fetch(`${API_BASE}/api/export/cleaned-csv`, {
    method: 'POST',
    body: formData,
  });

  if (res.status === 202) {
    const body = await res.json();
    if (!body.job_id) throw new Error('The server queued this export but returned no job id.');
    res = await fetchJobArtifact(body.job_id, 'The cleaned CSV could not be generated.');
  }

  if (!res.ok) {
    let message = 'The cleaned CSV could not be generated.';
    try {
      const body = await res.json();
      if (typeof body.detail === 'string') message = body.detail;
    } catch (e) { /* non-JSON error body -- keep the default message */ }
    throw new Error(message);
  }

  let summary = null;
  try {
    const raw = res.headers.get('x-clean-summary');
    if (raw) summary = JSON.parse(raw);
  } catch (e) { /* summary is a nice-to-have, not worth failing the download over */ }

  const blob = await res.blob();
  const safeName = (fileName || 'datalens-data').replace(/\.[^/.]+$/, '').replace(/[^\w-]+/g, '_');
  const url = URL.createObjectURL(blob);
  const a = document.createElement('a');
  a.href = url;
  a.download = `${safeName}_cleaned.csv`;
  document.body.appendChild(a);
  a.click();
  a.remove();
  URL.revokeObjectURL(url);

  return summary;
}

export async function exportPdf(fileName, v2) {
  // filterable_data exists purely for client-side chart filtering and can
  // be a large payload on big datasets; the PDF generator never reads it,
  // so there's no reason to upload it on every export.
  const { filterable_data, ...v2ForExport } = v2;

  let res = await fetch(`${API_BASE}/api/export/pdf`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ file_name: fileName, v2: v2ForExport }),
  });

  if (res.status === 202) {
    const body = await res.json();
    if (!body.job_id) throw new Error('The server queued this export but returned no job id.');
    res = await fetchJobArtifact(body.job_id, 'The PDF report could not be generated.');
  }

  if (!res.ok) {
    let message = 'The PDF report could not be generated.';
    try {
      const body = await res.json();
      if (typeof body.detail === 'string') message = body.detail;
    } catch (e) { /* non-JSON error body -- keep the default message */ }
    throw new Error(message);
  }

  const blob = await res.blob();
  const safeName = (fileName || 'datalens-report').replace(/\.[^/.]+$/, '').replace(/[^\w-]+/g, '_');
  const url = URL.createObjectURL(blob);
  const a = document.createElement('a');
  a.href = url;
  a.download = `${safeName}_report.pdf`;
  document.body.appendChild(a);
  a.click();
  a.remove();
  URL.revokeObjectURL(url);
}

// The dashboard keeps its filters as { dateColumn, dateFrom, dateTo,
// dimensionFilters: { column: Set } }. Sets don't survive JSON, and "no filters"
// should be sent as null so the generated script says so instead of listing
// empty conditions.
export function serializeFilters(filters) {
  if (!filters) return null;
  const dimensionFilters = {};
  for (const [col, allowed] of Object.entries(filters.dimensionFilters || {})) {
    const values = allowed ? Array.from(allowed) : [];
    if (values.length) dimensionFilters[col] = values;
  }
  const hasDate = !!(filters.dateFrom || filters.dateTo);
  if (!hasDate && Object.keys(dimensionFilters).length === 0) return null;
  const out = { dimensionFilters };
  if (hasDate) {
    out.dateColumn = filters.dateColumn;
    if (filters.dateFrom) out.dateFrom = filters.dateFrom;
    if (filters.dateTo) out.dateTo = filters.dateTo;
  }
  return out;
}

// Seasonality, Period Comparison, "Why did it change?" and Robustness for the rows currently in view
// (filter bar applied). The server runs the same analysis code as the upload; see filtered_reports.py.
export async function fetchFilteredReports(payload, { signal } = {}) {
  const res = await fetch(`${API_BASE}/api/filtered-reports`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
    signal,
  });
  if (!res.ok) {
    let message = 'The reports could not be updated for your filters.';
    try {
      const body = await res.json();
      if (typeof body.detail === 'string') message = body.detail;
    } catch (e) { /* non-JSON error body -- keep the default message */ }
    throw new Error(message);
  }
  return res.json();
}

// A directed A-vs-B question. The server only gets the two groups' values (the
// rows the dashboard is showing); an unusable question comes back as
// { available: false, note } rather than an error, so the panel can say why.
export async function runHypothesisTest(payload) {
  const res = await fetch(`${API_BASE}/api/hypothesis-test`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  });
  if (!res.ok) {
    let message = 'The test could not be run.';
    try {
      const body = await res.json();
      if (typeof body.detail === 'string') message = body.detail;
    } catch (e) { /* non-JSON error body -- keep the default message */ }
    throw new Error(message);
  }
  return res.json();
}

// "Show the code": a pandas script that reproduces this analysis. The server
// only needs column names and the analysis definitions, never the row data, so
// the rows are dropped here (they can be the largest part of the result).
export async function exportCode(fileName, v2, filters) {
  const v2ForExport = v2.filterable_data ? { ...v2, filterable_data: { ...v2.filterable_data, rows: [] } } : v2;

  let res = await fetch(`${API_BASE}/api/export/code`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ file_name: fileName, v2: v2ForExport, filters: serializeFilters(filters) }),
  });

  if (res.status === 202) {
    const body = await res.json();
    if (!body.job_id) throw new Error('The server queued this export but returned no job id.');
    res = await fetchJobArtifact(body.job_id, 'The script could not be generated.');
  }

  if (!res.ok) {
    let message = 'The script could not be generated.';
    try {
      const body = await res.json();
      if (typeof body.detail === 'string') message = body.detail;
    } catch (e) { /* non-JSON error body -- keep the default message */ }
    throw new Error(message);
  }

  const blob = await res.blob();
  const safeName = (fileName || 'datalens').replace(/\.[^/.]+$/, '').replace(/[^\w-]+/g, '_').replace(/^_+|_+$/g, '') || 'datalens';
  const url = URL.createObjectURL(blob);
  const a = document.createElement('a');
  a.href = url;
  a.download = `${safeName}_datalens.py`;
  document.body.appendChild(a);
  a.click();
  a.remove();
  URL.revokeObjectURL(url);
}

export async function exportHtml(fileName, v2) {
  const { filterable_data, ...v2ForExport } = v2;

  let res = await fetch(`${API_BASE}/api/export/html`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ file_name: fileName, v2: v2ForExport }),
  });

  if (res.status === 202) {
    const body = await res.json();
    if (!body.job_id) throw new Error('The server queued this export but returned no job id.');
    res = await fetchJobArtifact(body.job_id, 'The HTML report could not be generated.');
  }

  if (!res.ok) {
    let message = 'The HTML report could not be generated.';
    try {
      const body = await res.json();
      if (typeof body.detail === 'string') message = body.detail;
    } catch (e) { /* non-JSON error body -- keep the default message */ }
    throw new Error(message);
  }

  const blob = await res.blob();
  const safeName = (fileName || 'datalens-report').replace(/\.[^/.]+$/, '').replace(/[^\w-]+/g, '_');
  const url = URL.createObjectURL(blob);
  const a = document.createElement('a');
  a.href = url;
  a.download = `${safeName}_report.html`;
  document.body.appendChild(a);
  a.click();
  a.remove();
  URL.revokeObjectURL(url);
}
