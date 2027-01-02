import { describe, it, expect, vi, beforeEach } from 'vitest';
import fs from 'node:fs';
import path from 'node:path';
import {
  analyzeFile, resumeAnalysisJob, analyzeCombined, analyzeJoined, compareFiles, loadSampleFile, SAMPLE_DATASETS,
  createShareLink, revokeShareLink, fetchSharedAnalysis, exportPdf, exportHtml, exportCode, serializeFilters, runHypothesisTest, PersonalDataError, downloadCleanedCsv,
} from './api';

function reply({ ok = true, status = 200, body = {}, blob = new Blob(['x']), headers = {} } = {}) {
  return {
    ok, status,
    json: async () => body,
    blob: async () => blob,
    headers: { get: (k) => headers[k.toLowerCase()] ?? null },
  };
}
const stubFetch = (response) => {
  const fn = vi.fn().mockResolvedValue(response);
  vi.stubGlobal('fetch', fn);
  return fn;
};
const csv = (name) => new File(['a,b\n1,2'], name, { type: 'text/csv' });

describe('analyzeFile', () => {
  it('posts the file to /api/analyze and returns the parsed body', async () => {
    const fetchFn = stubFetch(reply({ body: { ok: 1 } }));
    const out = await analyzeFile(csv('a.csv'));
    expect(out).toEqual({ ok: 1 });
    const [url, init] = fetchFn.mock.calls[0];
    expect(url).toBe('/api/analyze');
    expect(init.method).toBe('POST');
    expect(init.body.get('file').name).toBe('a.csv');
    expect(init.body.has('column_overrides')).toBe(false);
  });

  it('sends column overrides as JSON only when there are some', async () => {
    const fetchFn = stubFetch(reply());
    await analyzeFile(csv('a.csv'), { Amount: 'FINANCIAL_METRIC' });
    expect(JSON.parse(fetchFn.mock.calls[0][1].body.get('column_overrides'))).toEqual({ Amount: 'FINANCIAL_METRIC' });
    await analyzeFile(csv('a.csv'), {});
    expect(fetchFn.mock.calls[1][1].body.has('column_overrides')).toBe(false);
  });

  it("surfaces the server's own message when it sends a string detail", async () => {
    stubFetch(reply({ ok: false, status: 400, body: { detail: 'File too large.' } }));
    await expect(analyzeFile(csv('a.csv'))).rejects.toThrow('File too large.');
  });

  it('falls back to a generic message for a FastAPI validation error (detail is a list)', async () => {
    stubFetch(reply({ ok: false, status: 422, body: { detail: [{ loc: ['body', 'file'], msg: 'field required' }] } }));
    await expect(analyzeFile(csv('a.csv'))).rejects.toThrow('The file could not be analyzed. Check that it is a valid file.');
  });
});

describe('queued analysis (202, job id, polling)', () => {
  it('polls /api/jobs/{id} until the job completes and returns its result', async () => {
    const fetchFn = vi.fn()
      .mockResolvedValueOnce(reply({ status: 202, body: { job_id: 'job-1', status: 'queued' } }))
      .mockResolvedValueOnce(reply({ body: { job_id: 'job-1', status: 'processing', progress: 40, poll_after_seconds: 0.01 } }))
      .mockResolvedValueOnce(reply({ body: { job_id: 'job-1', status: 'completed', result: { kpis: { revenue: 1 } } } }));
    vi.stubGlobal('fetch', fetchFn);

    const out = await analyzeFile(csv('a.csv'));

    expect(out).toEqual({ kpis: { revenue: 1 } });
    expect(fetchFn.mock.calls.map((call) => call[0]))
      .toEqual(['/api/analyze', '/api/jobs/job-1', '/api/jobs/job-1']);
  });

  it('turns a failed job into an Error carrying the worker message', async () => {
    const fetchFn = vi.fn()
      .mockResolvedValueOnce(reply({ status: 202, body: { job_id: 'job-2' } }))
      .mockResolvedValueOnce(reply({
        body: { job_id: 'job-2', status: 'failed', error: { message: "Unsupported file type '.txt'." } },
      }));
    vi.stubGlobal('fetch', fetchFn);

    await expect(analyzeFile(csv('a.csv'))).rejects.toThrow("Unsupported file type");
    expect(fetchFn).toHaveBeenCalledTimes(2);
  });

  it('refuses a 202 with no job id instead of polling an undefined id', async () => {
    stubFetch(reply({ status: 202, body: {} }));
    await expect(analyzeFile(csv('a.csv'))).rejects.toThrow('returned no job id');
  });

  it('keeps polling a long-running job instead of reporting a failure when the old window expired', async () => {
    // A job can run for an hour (the worker's hard limit) and wait behind others
    // before that. The browser used to give up after 15 minutes and report the
    // still-running job as a failure; only the server's terminal state may do that.
    vi.useFakeTimers();
    try {
      const fetchFn = vi.fn()
        .mockResolvedValueOnce(reply({ status: 202, body: { job_id: 'job-slow' } }));
      for (let i = 0; i < 40; i += 1) {
        fetchFn.mockResolvedValueOnce(reply({
          body: { job_id: 'job-slow', status: 'processing', progress: 50, poll_after_seconds: 30 },
        }));
      }
      fetchFn.mockResolvedValueOnce(reply({ body: { job_id: 'job-slow', status: 'completed', result: { ok: true } } }));
      vi.stubGlobal('fetch', fetchFn);

      const analysis = analyzeFile(csv('a.csv'));
      // 40 polls 30 s apart is 20 minutes, well past the removed 15-minute cap.
      await vi.advanceTimersByTimeAsync(2 * 60 * 60 * 1000);

      await expect(analysis).resolves.toEqual({ ok: true });
      expect(fetchFn.mock.calls.filter(([url]) => url === '/api/jobs/job-slow')).toHaveLength(41);
    } finally {
      vi.useRealTimers();
    }
  });

  it('says the result is gone instead of resolving with nothing', async () => {
    const fetchFn = vi.fn()
      .mockResolvedValueOnce(reply({ status: 202, body: { job_id: 'job-3' } }))
      .mockResolvedValueOnce(reply({ body: { job_id: 'job-3', status: 'completed', result: null } }));
    vi.stubGlobal('fetch', fetchFn);
    await expect(analyzeFile(csv('a.csv'))).rejects.toThrow('no longer available');
  });
});

// A poll can fail for reasons that say nothing about the job: a dropped network,
// an HTTP 5xx, or a body that is not the job row at all (a proxy's error page).
// Those are retried; only the job row may report the analysis as failed.
describe('transient polling failures and the polling interval', () => {
  const jobPolls = (fetchFn, id) => fetchFn.mock.calls.filter(([url]) => url === `/api/jobs/${id}`).length;

  async function withFakeTimers(run) {
    vi.useFakeTimers();
    try { await run(); } finally { vi.useRealTimers(); }
  }

  // Each of these is one failed poll, followed by a good one and then completion.
  const transientFailure = {
    'a dropped connection': () => { throw new TypeError('Failed to fetch'); },
    'an HTTP 5xx response': () => reply({ ok: false, status: 503, body: {} }),
    'a body that is not the job row': () => ({
      ok: true, status: 200, json: async () => { throw new SyntaxError('Unexpected token <'); },
    }),
  };

  it.each(Object.entries(transientFailure))(
    'retries %s and still resolves when the job completes',
    (_label, failOnce) => withFakeTimers(async () => {
      let polls = 0;
      const fetchFn = vi.fn(async (url) => {
        if (url === '/api/analyze') return reply({ status: 202, body: { job_id: 'job-retry' } });
        polls += 1;
        if (polls === 1) return failOnce();
        if (polls === 2) return reply({ body: { job_id: 'job-retry', status: 'queued', poll_after_seconds: 1 } });
        return reply({ body: { job_id: 'job-retry', status: 'completed', result: { ok: true } } });
      });
      vi.stubGlobal('fetch', fetchFn);

      const analysis = analyzeFile(csv('a.csv'));
      await vi.advanceTimersByTimeAsync(60_000);

      await expect(analysis).resolves.toEqual({ ok: true });
      expect(polls).toBe(3);
      expect(fetchFn).toHaveBeenCalledTimes(4);
    }),
  );

  it('stops after five consecutive transient failures without calling the job failed', () => withFakeTimers(async () => {
    let polls = 0;
    const fetchFn = vi.fn(async (url) => {
      if (url === '/api/analyze') return reply({ status: 202, body: { job_id: 'job-down' } });
      polls += 1;
      return reply({ ok: false, status: 500, body: {} });
    });
    vi.stubGlobal('fetch', fetchFn);

    const analysis = analyzeFile(csv('a.csv'));
    const settled = analysis.catch((error) => error);
    await vi.advanceTimersByTimeAsync(60_000);

    const error = await settled;
    expect(error).toBeInstanceOf(Error);
    expect(error.message).toMatch(/may still be running/i);
    expect(error.message).toMatch(/could not be checked/i);
    expect(error.message).not.toMatch(/analysis failed/i);
    expect(polls).toBe(5);
    expect(fetchFn).toHaveBeenCalledTimes(6);

    // It stopped asking rather than polling for ever.
    await vi.advanceTimersByTimeAsync(10 * 60_000);
    expect(polls).toBe(5);
  }));

  it('a valid job row resets the consecutive-failure count', () => withFakeTimers(async () => {
    let polls = 0;
    const fetchFn = vi.fn(async (url) => {
      if (url === '/api/analyze') return reply({ status: 202, body: { job_id: 'job-flaky' } });
      polls += 1;
      // Four failures, a good poll, four more failures, a good poll: never five in a row.
      if (polls === 5 || polls === 10) {
        return reply({ body: { job_id: 'job-flaky', status: 'processing', poll_after_seconds: 1 } });
      }
      if (polls === 11) return reply({ body: { job_id: 'job-flaky', status: 'completed', result: { ok: true } } });
      return reply({ ok: false, status: 500, body: {} });
    });
    vi.stubGlobal('fetch', fetchFn);

    const analysis = analyzeFile(csv('a.csv'));
    await vi.advanceTimersByTimeAsync(10 * 60_000);

    await expect(analysis).resolves.toEqual({ ok: true });
    expect(polls).toBe(11);
  }));

  it('does not poll faster than the 500 ms floor when the server hint is zero', () => withFakeTimers(async () => {
    let polls = 0;
    const fetchFn = vi.fn(async (url) => {
      if (url === '/api/analyze') return reply({ status: 202, body: { job_id: 'job-floor' } });
      polls += 1;
      if (polls === 1) return reply({ body: { job_id: 'job-floor', status: 'queued', poll_after_seconds: 0 } });
      return reply({ body: { job_id: 'job-floor', status: 'completed', result: { ok: true } } });
    });
    vi.stubGlobal('fetch', fetchFn);

    const analysis = analyzeFile(csv('a.csv'));
    await vi.advanceTimersByTimeAsync(499);
    expect(polls).toBe(1);

    await vi.advanceTimersByTimeAsync(501); // t = 1000 ms: the fallback, not a 0 ms loop
    await expect(analysis).resolves.toEqual({ ok: true });
    expect(polls).toBe(2);
  }));

  it.each([undefined, -5, 0.001, '1', Infinity, NaN])(
    'a %s polling hint cannot cause rapid polling',
    (hint) => withFakeTimers(async () => {
      let polls = 0;
      const queued = { job_id: 'job-hint', status: 'queued' };
      if (hint !== undefined) queued.poll_after_seconds = hint;
      const fetchFn = vi.fn(async (url) => {
        if (url === '/api/analyze') return reply({ status: 202, body: { job_id: 'job-hint' } });
        polls += 1;
        if (polls === 1) return reply({ body: queued });
        return reply({ body: { job_id: 'job-hint', status: 'completed', result: { ok: true } } });
      });
      vi.stubGlobal('fetch', fetchFn);

      const analysis = analyzeFile(csv('a.csv'));
      await vi.advanceTimersByTimeAsync(499);
      expect(polls).toBe(1);

      await vi.advanceTimersByTimeAsync(2_000);
      await expect(analysis).resolves.toEqual({ ok: true });
      expect(polls).toBe(2);
    }),
  );

  it('keeps the ×1.5 growth and the 30-second ceiling', () => withFakeTimers(async () => {
    let complete = false;
    const fetchFn = vi.fn(async (url) => {
      if (url === '/api/analyze') return reply({ status: 202, body: { job_id: 'job-growth' } });
      if (complete) return reply({ body: { job_id: 'job-growth', status: 'completed', result: { ok: true } } });
      return reply({ body: { job_id: 'job-growth', status: 'processing', poll_after_seconds: 10 } });
    });
    vi.stubGlobal('fetch', fetchFn);

    const analysis = analyzeFile(csv('a.csv'));

    // Waits: 10 s, 15 s (1.5 ×), 22.5 s, then 30 s (1.5 × 22.5 s would be 33.75 s).
    await vi.advanceTimersByTimeAsync(9_999);
    expect(jobPolls(fetchFn, 'job-growth')).toBe(1);
    await vi.advanceTimersByTimeAsync(1); // t = 10 s
    expect(jobPolls(fetchFn, 'job-growth')).toBe(2);
    await vi.advanceTimersByTimeAsync(14_999); // t = 24.999 s
    expect(jobPolls(fetchFn, 'job-growth')).toBe(2);
    await vi.advanceTimersByTimeAsync(1); // t = 25 s
    expect(jobPolls(fetchFn, 'job-growth')).toBe(3);
    await vi.advanceTimersByTimeAsync(22_500); // t = 47.5 s
    expect(jobPolls(fetchFn, 'job-growth')).toBe(4);
    await vi.advanceTimersByTimeAsync(30_000); // t = 77.5 s, capped
    expect(jobPolls(fetchFn, 'job-growth')).toBe(5);
    await vi.advanceTimersByTimeAsync(30_000); // t = 107.5 s, still capped
    expect(jobPolls(fetchFn, 'job-growth')).toBe(6);

    complete = true;
    await vi.advanceTimersByTimeAsync(30_000);
    await expect(analysis).resolves.toEqual({ ok: true });
  }));

  it('reports an ordinary 4xx poll response at once instead of retrying it', async () => {
    const fetchFn = vi.fn()
      .mockResolvedValueOnce(reply({ status: 202, body: { job_id: 'job-gone' } }))
      .mockResolvedValueOnce(reply({ ok: false, status: 404, body: { detail: 'Job not found.' } }));
    vi.stubGlobal('fetch', fetchFn);

    await expect(analyzeFile(csv('a.csv'))).rejects.toThrow('Job not found.');
    expect(fetchFn).toHaveBeenCalledTimes(2);
  });
});

// Leaving the analyzing view stops the browser-side polling without touching the
// job: the request in flight and the wait before the next one both end, and the
// rejection is an AbortError the UI ignores, not a "job failed" message.
describe('stopping polling when the analyzing view is left', () => {
  async function withFakeTimers(run) {
    vi.useFakeTimers();
    try { await run(); } finally { vi.useRealTimers(); }
  }

  it('aborts the request in flight and stops the loop', () => withFakeTimers(async () => {
    const controller = new AbortController();
    let polls = 0;
    const fetchFn = vi.fn((url, init) => {
      if (url === '/api/analyze') return Promise.resolve(reply({ status: 202, body: { job_id: 'job-abort' } }));
      polls += 1;
      // A real fetch rejects with an AbortError once its signal fires mid-request.
      return new Promise((resolve, reject) => {
        init.signal.addEventListener('abort', () => reject(new DOMException('aborted', 'AbortError')), { once: true });
      });
    });
    vi.stubGlobal('fetch', fetchFn);

    const analysis = analyzeFile(csv('a.csv'), undefined, { signal: controller.signal });
    const settled = analysis.catch((error) => error);
    await vi.advanceTimersByTimeAsync(0);

    expect(polls).toBe(1);
    expect(fetchFn.mock.calls[1][1].signal).toBe(controller.signal);

    controller.abort();
    const error = await settled;

    // Not the polling-failure message: the job was never asked about and never failed.
    expect(error.name).toBe('AbortError');
    expect(error.message).not.toMatch(/may still be running|failed/i);
    expect(polls).toBe(1);

    await vi.advanceTimersByTimeAsync(10 * 60_000);
    expect(polls).toBe(1);
  }));

  it('interrupts the wait before the next poll so no extra request is sent', () => withFakeTimers(async () => {
    const controller = new AbortController();
    let polls = 0;
    const fetchFn = vi.fn(async (url) => {
      if (url === '/api/analyze') return reply({ status: 202, body: { job_id: 'job-wait' } });
      polls += 1;
      return reply({ body: { job_id: 'job-wait', status: 'processing', poll_after_seconds: 30 } });
    });
    vi.stubGlobal('fetch', fetchFn);

    const analysis = analyzeFile(csv('a.csv'), undefined, { signal: controller.signal });
    const settled = analysis.catch((error) => error);
    await vi.advanceTimersByTimeAsync(5_000); // the 30 s wait is now pending

    expect(polls).toBe(1);
    expect(vi.getTimerCount()).toBe(1);

    controller.abort();
    const error = await settled;

    expect(error.name).toBe('AbortError');
    expect(vi.getTimerCount()).toBe(0); // the wait was cleared, not left dangling
    await vi.advanceTimersByTimeAsync(60_000);
    expect(polls).toBe(1);
  }));

  it('sends no request at all when the signal was already aborted', () => withFakeTimers(async () => {
    const controller = new AbortController();
    controller.abort();
    const onJobQueued = vi.fn();
    let polls = 0;
    const fetchFn = vi.fn(async (url) => {
      if (url === '/api/analyze') return reply({ status: 202, body: { job_id: 'job-early' } });
      polls += 1;
      return reply({ body: { job_id: 'job-early', status: 'processing' } });
    });
    vi.stubGlobal('fetch', fetchFn);

    const analysis = analyzeFile(csv('a.csv'), undefined, { signal: controller.signal, onJobQueued });

    await expect(analysis).rejects.toMatchObject({ name: 'AbortError' });
    expect(polls).toBe(0);
    // The upload was still accepted, so its id is remembered for a later visit.
    expect(onJobQueued).toHaveBeenCalledWith('job-early');
    expect(fetchFn).toHaveBeenCalledTimes(1);
  }));

  it('resumes the same job from its id when the view comes back', async () => {
    const fetchFn = vi.fn(async () => reply({
      body: { job_id: 'job-resume', status: 'completed', result: { ok: true } },
    }));
    vi.stubGlobal('fetch', fetchFn);

    await expect(resumeAnalysisJob('job-resume', {})).resolves.toEqual({ ok: true });
    expect(fetchFn.mock.calls[0][0]).toBe('/api/jobs/job-resume');
  });

  it('still reports a genuine polling failure when the signal never fires', () => withFakeTimers(async () => {
    const controller = new AbortController(); // never aborted
    let polls = 0;
    const fetchFn = vi.fn(async (url) => {
      if (url === '/api/analyze') return reply({ status: 202, body: { job_id: 'job-sick' } });
      polls += 1;
      return reply({ ok: false, status: 503, body: {} });
    });
    vi.stubGlobal('fetch', fetchFn);

    const analysis = analyzeFile(csv('a.csv'), undefined, { signal: controller.signal });
    const settled = analysis.catch((error) => error);
    await vi.advanceTimersByTimeAsync(60_000);
    const error = await settled;

    // The signal only changes what an abort does, not the retry rules.
    expect(error.name).not.toBe('AbortError');
    expect(error.message).toMatch(/may still be running/i);
    expect(polls).toBe(5);
  }));
});

describe('multi-file endpoints', () => {
  it('analyzeCombined sends every file under "files"', async () => {
    const fetchFn = stubFetch(reply());
    await analyzeCombined([csv('a.csv'), csv('b.csv'), csv('c.csv')]);
    expect(fetchFn.mock.calls[0][0]).toBe('/api/analyze-combined');
    expect(fetchFn.mock.calls[0][1].body.getAll('files').map((f) => f.name)).toEqual(['a.csv', 'b.csv', 'c.csv']);
  });

  it('analyzeJoined sends exactly two files, in order, to /api/analyze-joined', async () => {
    const fetchFn = stubFetch(reply());
    await analyzeJoined(csv('orders.csv'), csv('customers.csv'));
    expect(fetchFn.mock.calls[0][0]).toBe('/api/analyze-joined');
    expect(fetchFn.mock.calls[0][1].body.getAll('files').map((f) => f.name)).toEqual(['orders.csv', 'customers.csv']);
  });

  it('analyzeJoined passes through the "no shared key" explanation so the user sees why', async () => {
    const detail = "Couldn't find a column shared between these two files that looks like a real join key.";
    stubFetch(reply({ ok: false, status: 400, body: { detail } }));
    await expect(analyzeJoined(csv('a.csv'), csv('b.csv'))).rejects.toThrow(detail);
  });

  it('each falls back to its own generic message', async () => {
    stubFetch(reply({ ok: false, status: 500, body: {} }));
    await expect(analyzeCombined([csv('a.csv')])).rejects.toThrow('The files could not be combined.');
    await expect(analyzeJoined(csv('a.csv'), csv('b.csv'))).rejects.toThrow('The files could not be joined.');
    await expect(compareFiles(csv('a.csv'), csv('b.csv'))).rejects.toThrow('The files could not be compared.');
  });

  it('compareFiles uses file_a / file_b', async () => {
    const fetchFn = stubFetch(reply());
    await compareFiles(csv('jan.csv'), csv('feb.csv'));
    const body = fetchFn.mock.calls[0][1].body;
    expect([body.get('file_a').name, body.get('file_b').name]).toEqual(['jan.csv', 'feb.csv']);
  });
});

// /api/compare answers 202 in queued mode and inherits the same job lifecycle:
// a job id, the same /api/jobs/{id} row and the same `result` field, and
// therefore the same abort-and-resume treatment. Combined and joined take the
// same path below.
describe('a queued comparison (202, job id, polling)', () => {
  async function withFakeTimers(run) {
    vi.useFakeTimers();
    try { await run(); } finally { vi.useRealTimers(); }
  }

  it('follows the job id to /api/jobs/{id} and returns that job\'s result', async () => {
    const fetchFn = vi.fn()
      .mockResolvedValueOnce(reply({ status: 202, body: { job_id: 'job-cmp', status: 'queued' } }))
      .mockResolvedValueOnce(reply({
        body: { job_id: 'job-cmp', status: 'completed', result: { result_a: {}, result_b: {}, diff: { name_a: 'jan.csv' } } },
      }));
    vi.stubGlobal('fetch', fetchFn);
    const onJobQueued = vi.fn();

    const out = await compareFiles(csv('jan.csv'), csv('feb.csv'), { onJobQueued });

    expect(out).toEqual({ result_a: {}, result_b: {}, diff: { name_a: 'jan.csv' } });
    expect(fetchFn.mock.calls.map((call) => call[0])).toEqual(['/api/compare', '/api/jobs/job-cmp']);
    // Remembered before the first poll, so a view left immediately can resume it.
    expect(onJobQueued).toHaveBeenCalledWith('job-cmp');
  });

  it('sends no poll at all when its signal was already aborted, and the upload still hands over the job id', async () => {
    const controller = new AbortController();
    controller.abort();
    const onJobQueued = vi.fn();
    let polls = 0;
    const fetchFn = vi.fn(async (url) => {
      if (url === '/api/compare') return reply({ status: 202, body: { job_id: 'job-cmp-early' } });
      polls += 1;
      return reply({ body: { job_id: 'job-cmp-early', status: 'processing' } });
    });
    vi.stubGlobal('fetch', fetchFn);

    const comparison = compareFiles(csv('jan.csv'), csv('feb.csv'), { signal: controller.signal, onJobQueued });

    await expect(comparison).rejects.toMatchObject({ name: 'AbortError' });
    expect(polls).toBe(0);
    expect(onJobQueued).toHaveBeenCalledWith('job-cmp-early');
  });

  it('stops on a mid-poll abort instead of reporting a failed comparison', () => withFakeTimers(async () => {
    const controller = new AbortController();
    const fetchFn = vi.fn((url, init) => {
      if (url === '/api/compare') return Promise.resolve(reply({ status: 202, body: { job_id: 'job-cmp-abort' } }));
      return new Promise((resolve, reject) => {
        init.signal.addEventListener('abort', () => reject(new DOMException('aborted', 'AbortError')), { once: true });
      });
    });
    vi.stubGlobal('fetch', fetchFn);

    const comparison = compareFiles(csv('jan.csv'), csv('feb.csv'), { signal: controller.signal });
    const settled = comparison.catch((error) => error);
    await vi.advanceTimersByTimeAsync(0);

    expect(fetchFn.mock.calls[1][1].signal).toBe(controller.signal);
    controller.abort();
    const error = await settled;

    expect(error.name).toBe('AbortError');
    expect(error.message).not.toMatch(/could not be compared/i);
    await vi.advanceTimersByTimeAsync(10 * 60_000);
    expect(fetchFn.mock.calls.filter(([url]) => url.startsWith('/api/jobs/'))).toHaveLength(1);
  }));

  it('names the comparison when a queued one fails with no message of its own', async () => {
    const fetchFn = vi.fn()
      .mockResolvedValueOnce(reply({ status: 202, body: { job_id: 'job-cmp-bad' } }))
      .mockResolvedValueOnce(reply({ body: { job_id: 'job-cmp-bad', status: 'failed' } }));
    vi.stubGlobal('fetch', fetchFn);

    await expect(compareFiles(csv('jan.csv'), csv('feb.csv'))).rejects.toThrow('The files could not be compared.');
  });

  it('is resumed by the same helper and job endpoint as any other queued analysis', async () => {
    const fetchFn = vi.fn(async () => reply({
      body: { job_id: 'job-cmp', status: 'completed', result: { result_a: {}, result_b: {}, diff: { name_a: 'a' } } },
    }));
    vi.stubGlobal('fetch', fetchFn);

    await expect(resumeAnalysisJob('job-cmp', {})).resolves.toEqual({ result_a: {}, result_b: {}, diff: { name_a: 'a' } });
    expect(fetchFn.mock.calls[0][0]).toBe('/api/jobs/job-cmp');
  });
});

// /api/analyze-combined and /api/analyze-joined answer inline by default and
// 202 in worker mode. Both shapes must keep working from the same client.
describe('a queued combination (202, job id, polling)', () => {
  async function withFakeTimers(run) {
    vi.useFakeTimers();
    try { await run(); } finally { vi.useRealTimers(); }
  }

  const combinedResult = { source_files: ['a.csv', 'b.csv'], kpis: { rows: 2 } };

  it('returns an inline 200 payload unchanged, with no poll', async () => {
    const fetchFn = stubFetch(reply({ body: combinedResult }));

    await expect(analyzeCombined([csv('a.csv'), csv('b.csv')])).resolves.toEqual(combinedResult);
    expect(fetchFn.mock.calls.map((call) => call[0])).toEqual(['/api/analyze-combined']);
  });

  it('follows the job id to /api/jobs/{id} and remembers it before the first poll', async () => {
    const fetchFn = vi.fn()
      .mockResolvedValueOnce(reply({ status: 202, body: { job_id: 'job-mix', status: 'queued' } }))
      .mockResolvedValueOnce(reply({
        body: { job_id: 'job-mix', status: 'completed', result: combinedResult },
      }));
    vi.stubGlobal('fetch', fetchFn);
    const onJobQueued = vi.fn();

    const out = await analyzeCombined([csv('a.csv'), csv('b.csv')], { onJobQueued });

    expect(out).toEqual(combinedResult);
    expect(fetchFn.mock.calls.map((call) => call[0])).toEqual(['/api/analyze-combined', '/api/jobs/job-mix']);
    expect(onJobQueued).toHaveBeenCalledWith('job-mix');
  });

  it('sends no poll at all when its signal was already aborted, and still hands over the job id', async () => {
    const controller = new AbortController();
    controller.abort();
    const onJobQueued = vi.fn();
    let polls = 0;
    const fetchFn = vi.fn(async (url) => {
      if (url === '/api/analyze-combined') return reply({ status: 202, body: { job_id: 'job-mix-early' } });
      polls += 1;
      return reply({ body: { job_id: 'job-mix-early', status: 'processing' } });
    });
    vi.stubGlobal('fetch', fetchFn);

    const combination = analyzeCombined([csv('a.csv'), csv('b.csv')], { signal: controller.signal, onJobQueued });

    await expect(combination).rejects.toMatchObject({ name: 'AbortError' });
    expect(polls).toBe(0);
    expect(onJobQueued).toHaveBeenCalledWith('job-mix-early');
  });

  it('stops on a mid-poll abort instead of reporting a failed combination', () => withFakeTimers(async () => {
    const controller = new AbortController();
    const fetchFn = vi.fn((url, init) => {
      if (url === '/api/analyze-combined') return Promise.resolve(reply({ status: 202, body: { job_id: 'job-mix-abort' } }));
      return new Promise((resolve, reject) => {
        init.signal.addEventListener('abort', () => reject(new DOMException('aborted', 'AbortError')), { once: true });
      });
    });
    vi.stubGlobal('fetch', fetchFn);

    const combination = analyzeCombined([csv('a.csv'), csv('b.csv')], { signal: controller.signal });
    const settled = combination.catch((error) => error);
    await vi.advanceTimersByTimeAsync(0);

    expect(fetchFn.mock.calls[1][1].signal).toBe(controller.signal);
    controller.abort();
    const error = await settled;

    expect(error.name).toBe('AbortError');
    expect(error.message).not.toMatch(/could not be combined/i);
    await vi.advanceTimersByTimeAsync(10 * 60_000);
    expect(fetchFn.mock.calls.filter(([url]) => url.startsWith('/api/jobs/'))).toHaveLength(1);
  }));

  it('keeps the combined failure message when a queued job fails with none of its own', async () => {
    const fetchFn = vi.fn()
      .mockResolvedValueOnce(reply({ status: 202, body: { job_id: 'job-mix-bad' } }))
      .mockResolvedValueOnce(reply({ body: { job_id: 'job-mix-bad', status: 'failed' } }));
    vi.stubGlobal('fetch', fetchFn);

    await expect(analyzeCombined([csv('a.csv'), csv('b.csv')])).rejects.toThrow('The files could not be combined.');
  });
});

describe('a queued join (202, job id, polling)', () => {
  async function withFakeTimers(run) {
    vi.useFakeTimers();
    try { await run(); } finally { vi.useRealTimers(); }
  }

  const joinedResult = { join_info: { key: 'Customer ID' }, kpis: { rows: 4 } };

  it('returns an inline 200 payload unchanged, with no poll', async () => {
    const fetchFn = stubFetch(reply({ body: joinedResult }));

    await expect(analyzeJoined(csv('orders.csv'), csv('customers.csv'))).resolves.toEqual(joinedResult);
    expect(fetchFn.mock.calls.map((call) => call[0])).toEqual(['/api/analyze-joined']);
  });

  it('follows the job id to /api/jobs/{id} and remembers it before the first poll', async () => {
    const fetchFn = vi.fn()
      .mockResolvedValueOnce(reply({ status: 202, body: { job_id: 'job-join', status: 'queued' } }))
      .mockResolvedValueOnce(reply({
        body: { job_id: 'job-join', status: 'completed', result: joinedResult },
      }));
    vi.stubGlobal('fetch', fetchFn);
    const onJobQueued = vi.fn();

    const out = await analyzeJoined(csv('orders.csv'), csv('customers.csv'), { onJobQueued });

    expect(out).toEqual(joinedResult);
    expect(fetchFn.mock.calls.map((call) => call[0])).toEqual(['/api/analyze-joined', '/api/jobs/job-join']);
    expect(onJobQueued).toHaveBeenCalledWith('job-join');
  });

  it('sends no poll at all when its signal was already aborted, and still hands over the job id', async () => {
    const controller = new AbortController();
    controller.abort();
    const onJobQueued = vi.fn();
    let polls = 0;
    const fetchFn = vi.fn(async (url) => {
      if (url === '/api/analyze-joined') return reply({ status: 202, body: { job_id: 'job-join-early' } });
      polls += 1;
      return reply({ body: { job_id: 'job-join-early', status: 'processing' } });
    });
    vi.stubGlobal('fetch', fetchFn);

    const joined = analyzeJoined(csv('orders.csv'), csv('customers.csv'), { signal: controller.signal, onJobQueued });

    await expect(joined).rejects.toMatchObject({ name: 'AbortError' });
    expect(polls).toBe(0);
    expect(onJobQueued).toHaveBeenCalledWith('job-join-early');
  });

  it('stops on a mid-poll abort instead of reporting a failed join', () => withFakeTimers(async () => {
    const controller = new AbortController();
    const fetchFn = vi.fn((url, init) => {
      if (url === '/api/analyze-joined') return Promise.resolve(reply({ status: 202, body: { job_id: 'job-join-abort' } }));
      return new Promise((resolve, reject) => {
        init.signal.addEventListener('abort', () => reject(new DOMException('aborted', 'AbortError')), { once: true });
      });
    });
    vi.stubGlobal('fetch', fetchFn);

    const joined = analyzeJoined(csv('orders.csv'), csv('customers.csv'), { signal: controller.signal });
    const settled = joined.catch((error) => error);
    await vi.advanceTimersByTimeAsync(0);

    expect(fetchFn.mock.calls[1][1].signal).toBe(controller.signal);
    controller.abort();
    const error = await settled;

    expect(error.name).toBe('AbortError');
    expect(error.message).not.toMatch(/could not be joined/i);
    await vi.advanceTimersByTimeAsync(10 * 60_000);
    expect(fetchFn.mock.calls.filter(([url]) => url.startsWith('/api/jobs/'))).toHaveLength(1);
  }));

  it('keeps the joined failure message when a queued job fails with none of its own', async () => {
    const fetchFn = vi.fn()
      .mockResolvedValueOnce(reply({ status: 202, body: { job_id: 'job-join-bad' } }))
      .mockResolvedValueOnce(reply({ body: { job_id: 'job-join-bad', status: 'failed' } }));
    vi.stubGlobal('fetch', fetchFn);

    await expect(analyzeJoined(csv('orders.csv'), csv('customers.csv'))).rejects.toThrow('The files could not be joined.');
  });
});

describe('sample datasets', () => {
  it('each sample has a unique id and a .csv filename', () => {
    const ids = SAMPLE_DATASETS.map((s) => s.id);
    expect(new Set(ids).size).toBe(ids.length);
    SAMPLE_DATASETS.forEach((s) => expect(s.filename).toMatch(/\.csv$/));
  });

  it.each(SAMPLE_DATASETS.map((s) => [s.filename]))('%s actually ships in public/ (otherwise the gallery button 404s)', (filename) => {
    expect(fs.existsSync(path.join(process.cwd(), 'public', filename))).toBe(true);
  });

  it('loadSampleFile fetches from the site root and returns a CSV File with that name', async () => {
    const fetchFn = stubFetch(reply({ blob: new Blob(['a,b\n1,2']) }));
    const file = await loadSampleFile('demo-sales-data.csv');
    expect(fetchFn).toHaveBeenCalledWith('/demo-sales-data.csv');
    expect(file).toBeInstanceOf(File);
    expect(file.name).toBe('demo-sales-data.csv');
    expect(file.type).toBe('text/csv');
  });

  it('loadSampleFile gives a friendly error when the file is missing', async () => {
    stubFetch(reply({ ok: false, status: 404 }));
    await expect(loadSampleFile('nope.csv')).rejects.toThrow('Could not load that sample dataset.');
  });
});

describe('share links', () => {
  beforeEach(() => { vi.stubGlobal('location', { ...window.location, origin: 'https://datalens.example' }); });

  it('builds an absolute URL from the origin and the returned path, keeping the tokens apart', async () => {
    const fetchFn = stubFetch(reply({ body: { token: 'abc123', revoke_token: 'rev', share_path: '/s/abc123' } }));
    const link = await createShareLink('sales.csv', null, { a: 1 });
    expect(link).toEqual({ url: 'https://datalens.example/s/abc123', token: 'abc123', revokeToken: 'rev' });
    expect(link.revokeToken).not.toBe(link.token);
    expect(JSON.parse(fetchFn.mock.calls[0][1].body)).toMatchObject({ file_name: 'sales.csv', kpis: {} });
  });

  it('revokes with the URL token in the path and the revoke token in the header', async () => {
    const fetchFn = stubFetch(reply({ ok: true, status: 204 }));
    await revokeShareLink('abc', 'rev');
    const [url, init] = fetchFn.mock.calls[0];
    expect(url).toBe('/api/share/abc');
    expect(init.method).toBe('DELETE');
    expect(init.headers).toEqual({ 'X-Share-Revoke': 'rev' });
  });

  it('explains a refused revoke instead of failing silently', async () => {
    stubFetch(reply({ ok: false, status: 403, body: { detail: "The revoke token doesn't match this share link." } }));
    await expect(revokeShareLink('abc', 'wrong')).rejects.toThrow("doesn't match");
    stubFetch(reply({ ok: false, status: 404, body: {} }));
    await expect(revokeShareLink('abc', 'rev')).rejects.toThrow('The share link could not be revoked.');
  });

  it('surfaces a string detail, and keeps the default message when the error body is not JSON', async () => {
    stubFetch(reply({ ok: false, status: 413, body: { detail: 'Too big to share.' } }));
    await expect(createShareLink('x', {}, {})).rejects.toThrow('Too big to share.');

    vi.stubGlobal('fetch', vi.fn().mockResolvedValue({ ok: false, json: async () => { throw new SyntaxError('not json'); } }));
    await expect(createShareLink('x', {}, {})).rejects.toThrow('The share link could not be created.');
  });

  it('fetchSharedAnalysis explains an expired link by default', async () => {
    stubFetch(reply({ ok: false, status: 404, body: {} }));
    await expect(fetchSharedAnalysis('tok')).rejects.toThrow("This share link has expired or doesn't exist.");
  });
});

describe('exports', () => {
  let click;
  beforeEach(() => {
    URL.createObjectURL = vi.fn(() => 'blob:fake');
    URL.revokeObjectURL = vi.fn();
    click = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(function () { click.lastDownload = this.download; });
  });

  const V2 = { findings: [1], weak_points: [2], filterable_data: { rows: new Array(1000).fill({}) } };

  it.each([['pdf', exportPdf, '/api/export/pdf'], ['html', exportHtml, '/api/export/html']])(
    '%s export never uploads the bulky client-only filterable_data, but keeps everything else',
    async (_name, fn, endpoint) => {
      const fetchFn = stubFetch(reply());
      await fn('Q3 Sales.csv', V2);
      expect(fetchFn.mock.calls[0][0]).toBe(endpoint);
      const sent = JSON.parse(fetchFn.mock.calls[0][1].body);
      expect(sent.file_name).toBe('Q3 Sales.csv');
      expect(sent.v2).toEqual({ findings: [1], weak_points: [2] });
    },
  );

  it('names the downloaded files from a sanitised version of the dataset name', async () => {
    stubFetch(reply());
    await exportPdf('Q3 Sales.csv', V2);
    expect(click.lastDownload).toBe('Q3_Sales_report.pdf');
    await exportHtml('Q3 Sales.csv', V2);
    expect(click.lastDownload).toBe('Q3_Sales_report.html');
    expect(URL.revokeObjectURL).toHaveBeenCalledTimes(2);
  });

  it('shows the server message when an export fails', async () => {
    stubFetch(reply({ ok: false, status: 500, body: { detail: 'Renderer crashed.' } }));
    await expect(exportPdf('x', V2)).rejects.toThrow('Renderer crashed.');
    stubFetch(reply({ ok: false, status: 500, body: {} }));
    await expect(exportHtml('x', V2)).rejects.toThrow('The HTML report could not be generated.');
  });

  it('downloadCleanedCsv returns the cleaning summary from the response header and names the file', async () => {
    stubFetch(reply({ headers: { 'x-clean-summary': JSON.stringify({ rows_dropped: 3 }) } }));
    const summary = await downloadCleanedCsv(csv('raw.csv'), 'My Data.csv');
    expect(summary).toEqual({ rows_dropped: 3 });
    expect(click.lastDownload).toBe('My_Data_cleaned.csv');
  });

  it('a malformed summary header does not fail the download', async () => {
    stubFetch(reply({ headers: { 'x-clean-summary': '{not json' } }));
    await expect(downloadCleanedCsv(csv('raw.csv'), 'd.csv')).resolves.toBeNull();
  });
});

describe('serializeFilters', () => {
  it('turns the dashboard\'s Sets into arrays and keeps the date range', () => {
    expect(serializeFilters({ dateColumn: 'Order Date', dateFrom: '2024-01-01', dateTo: '2024-03-31', dimensionFilters: { Region: new Set(['West', 'East']) } }))
      .toEqual({ dateColumn: 'Order Date', dateFrom: '2024-01-01', dateTo: '2024-03-31', dimensionFilters: { Region: ['West', 'East'] } });
  });
  it('sends null when nothing is actually filtered (empty sets, blank dates, no filters at all)', () => {
    expect(serializeFilters(null)).toBeNull();
    expect(serializeFilters(undefined)).toBeNull();
    expect(serializeFilters({ dateFrom: '', dateTo: '', dimensionFilters: { Region: new Set(), Category: undefined } })).toBeNull();
  });
  it('drops empty dimension filters but keeps the ones with values, and a one-sided date range', () => {
    expect(serializeFilters({ dateColumn: 'D', dateFrom: '2024-05-01', dimensionFilters: { Region: new Set(), Category: new Set(['Tech']) } }))
      .toEqual({ dateColumn: 'D', dateFrom: '2024-05-01', dimensionFilters: { Category: ['Tech'] } });
  });
});

describe('exportCode', () => {
  let click;
  beforeEach(() => {
    URL.createObjectURL = vi.fn(() => 'blob:fake');
    URL.revokeObjectURL = vi.fn();
    click = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(function () { click.lastDownload = this.download; });
  });
  const V2 = { findings: [1], filterable_data: { available: true, date_column: 'D', dimension_columns: ['Region'], rows: new Array(1000).fill({ Region: 'West' }) } };

  it('posts the result without the row data, plus the serialised filters', async () => {
    const fetchFn = stubFetch(reply());
    await exportCode('Q3 Sales.csv', V2, { dimensionFilters: { Region: new Set(['West']) } });
    expect(fetchFn.mock.calls[0][0]).toBe('/api/export/code');
    const sent = JSON.parse(fetchFn.mock.calls[0][1].body);
    expect(sent.file_name).toBe('Q3 Sales.csv');
    expect(sent.filters).toEqual({ dimensionFilters: { Region: ['West'] } });
    expect(sent.v2.findings).toEqual([1]);
    expect(sent.v2.filterable_data.rows).toEqual([]);           // rows are not uploaded...
    expect(sent.v2.filterable_data.dimension_columns).toEqual(['Region']);   // ...but the column names the script needs are
  });

  it('does not mutate the live result (the session keeps its rows)', async () => {
    stubFetch(reply());
    await exportCode('x.csv', V2, null);
    expect(V2.filterable_data.rows).toHaveLength(1000);
  });

  it('works when the result has no filterable_data at all', async () => {
    const fetchFn = stubFetch(reply());
    await exportCode('x.csv', { findings: [] }, null);
    expect(JSON.parse(fetchFn.mock.calls[0][1].body)).toEqual({ file_name: 'x.csv', v2: { findings: [] }, filters: null });
  });

  it('names the file from a sanitised dataset name, ending in .py', async () => {
    stubFetch(reply());
    await exportCode('Q3 Sales (final).csv', V2, null);
    expect(click.lastDownload).toBe('Q3_Sales_final_datalens.py');
    expect(URL.revokeObjectURL).toHaveBeenCalled();
  });

  it('shows the server message when it fails, with a sensible default', async () => {
    stubFetch(reply({ ok: false, status: 500, body: { detail: 'Could not generate the script.' } }));
    await expect(exportCode('x', V2, null)).rejects.toThrow('Could not generate the script.');
    stubFetch(reply({ ok: false, status: 500, body: {} }));
    await expect(exportCode('x', V2, null)).rejects.toThrow('The script could not be generated.');
  });
});

describe('runHypothesisTest', () => {
  const PAYLOAD = { group_column: 'Region', outcome_column: 'Sales', group_a: 'West', group_b: 'East', groups: ['West', 'East'], outcomes: [1, 2], outcome_kind: 'auto', positive_level: null };

  it('posts the payload as JSON to the hypothesis endpoint and returns the result', async () => {
    const fetchFn = stubFetch(reply({ body: { available: true, significant: false } }));
    const out = await runHypothesisTest(PAYLOAD);
    expect(fetchFn.mock.calls[0][0]).toBe('/api/hypothesis-test');
    expect(fetchFn.mock.calls[0][1].method).toBe('POST');
    expect(JSON.parse(fetchFn.mock.calls[0][1].body)).toEqual(PAYLOAD);
    expect(out).toEqual({ available: true, significant: false });
  });

  it('passes an "unusable question" answer through untouched (available:false is not an error)', async () => {
    stubFetch(reply({ body: { available: false, note: 'Needs at least 5 rows with a value in each group; East has 3.' } }));
    expect(await runHypothesisTest(PAYLOAD)).toEqual({ available: false, note: 'Needs at least 5 rows with a value in each group; East has 3.' });
  });

  it('turns a failed request into an Error with the server message, or a default', async () => {
    stubFetch(reply({ ok: false, status: 413, body: { detail: 'Too many rows for an interactive test.' } }));
    await expect(runHypothesisTest(PAYLOAD)).rejects.toThrow('Too many rows for an interactive test.');
    stubFetch(reply({ ok: false, status: 500, body: {} }));
    await expect(runHypothesisTest(PAYLOAD)).rejects.toThrow('The test could not be run.');
  });
});

describe('createShareLink and the server-side personal-data check', () => {
  it('sends exactly what it always did when nothing is acknowledged (no extra key)', async () => {
    const fetchFn = stubFetch(reply({ body: { share_path: '/share/abc' } }));
    await createShareLink('d.csv', { a: 1 }, { x: 1 });
    expect(JSON.parse(fetchFn.mock.calls[0][1].body)).toEqual({ file_name: 'd.csv', kpis: { a: 1 }, v2: { x: 1 } });
  });

  it('sends acknowledge_personal_data only when the person deliberately chose to share as is', async () => {
    const fetchFn = stubFetch(reply({ body: { share_path: '/share/abc' } }));
    await createShareLink('d.csv', {}, { x: 1 }, { acknowledge: true });
    expect(JSON.parse(fetchFn.mock.calls[0][1].body).acknowledge_personal_data).toBe(true);
    await createShareLink('d.csv', {}, { x: 1 }, { acknowledge: false });
    expect(JSON.parse(fetchFn.mock.calls[1][1].body)).not.toHaveProperty('acknowledge_personal_data');
  });

  it('turns the server\'s 409 into a PersonalDataError carrying the findings', async () => {
    const findings = [{ column: 'Customer ID', kind: 'person_id', label: 'person identifier', confidence: 'medium', source: 'header', maskable: true }];
    stubFetch(reply({ ok: false, status: 409, body: { detail: 'This result appears to contain personal data.', code: 'personal_data', findings } }));
    const err = await createShareLink('d.csv', {}, { x: 1 }).catch((e) => e);
    expect(err).toBeInstanceOf(PersonalDataError);
    expect(err.message).toBe('This result appears to contain personal data.');
    expect(err.findings).toEqual(findings);
  });

  it('any other failure, including a 409 that is not about personal data, stays an ordinary Error', async () => {
    stubFetch(reply({ ok: false, status: 409, body: { detail: 'Conflict of some other kind', code: 'other' } }));
    const err = await createShareLink('d.csv', {}, { x: 1 }).catch((e) => e);
    expect(err).not.toBeInstanceOf(PersonalDataError);
    expect(err.message).toBe('Conflict of some other kind');
    stubFetch(reply({ ok: false, status: 400, body: { detail: 'This analysis is too large to share (20.0MB, limit 15MB).' } }));
    await expect(createShareLink('d.csv', {}, { x: 1 })).rejects.toThrow('too large to share');
  });

  it('a malformed findings field does not break the error', () => {
    expect(new PersonalDataError('x', 'nope').findings).toEqual([]);
    expect(new PersonalDataError('x', undefined).findings).toEqual([]);
  });
});
