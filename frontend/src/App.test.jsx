import { describe, it, expect, vi } from 'vitest';
import { render, screen, fireEvent, act, within } from '@testing-library/react';
import App from './App';
import analysis from './test/fixtures/analysis.json';
import { expectNoRawEscapes } from './test/helpers';

// The whole app, rendered from a REAL backend response (captured by
// scripts/regenerate_frontend_fixture.py and kept honest by
// tests/test_frontend_fixture_contract.py). Only the network is faked.

function stubBackend() {
  const fetchFn = vi.fn(async (url) => {
    if (url === '/api/analyze') return { ok: true, status: 200, json: async () => analysis };
    return { ok: false, status: 404, json: async () => ({ detail: `unexpected request in test: ${url}` }) };
  });
  vi.stubGlobal('fetch', fetchFn);
  return fetchFn;
}

const escape = () => fireEvent.keyDown(window, { key: 'Escape' });
const onHeroPage = () => screen.queryByText('Automated Data Intelligence');

async function uploadSalesCsv() {
  const input = document.querySelector('input[type="file"]');
  const file = new File(['Order Date,Sales\n2024-01-01,1'], 'sales.csv', { type: 'text/csv' });
  fireEvent.change(input, { target: { files: [file] } });
  await screen.findByText('Ask Your Own Question', {}, { timeout: 8000 });
}

describe('App (integration, real backend response)', () => {
  it('starts on the landing page, and uploading a file produces the full dashboard from the real response', async () => {
    const fetchFn = stubBackend();
    const { container } = render(<App />);

    expect(onHeroPage()).toBeInTheDocument();
    expect(screen.getByText('Drop your data files here')).toBeInTheDocument();

    await uploadSalesCsv();

    expect(fetchFn).toHaveBeenCalledWith('/api/analyze', expect.objectContaining({ method: 'POST' }));
    expect(onHeroPage()).not.toBeInTheDocument();
    expect(screen.getByText('Key Analyses')).toBeInTheDocument();
    expect(screen.getByText('The Story')).toBeInTheDocument();
    expect(screen.getByText('Weak Points')).toBeInTheDocument();

    // real content from the captured response reached the screen
    expect(screen.getByText('Furniture is actually losing money')).toBeInTheDocument();
    expect(within(screen.getByRole('complementary')).getByText('sales.csv')).toBeInTheDocument();

    // and nothing anywhere on the page is a leaked escape sequence
    expectNoRawEscapes(container);
  });

  it('Present opens the walkthrough; Escape closes ONLY the walkthrough; a second Escape then goes home', async () => {
    stubBackend();
    render(<App />);
    await uploadSalesCsv();

    fireEvent.click(screen.getByRole('button', { name: /present/i }));
    expect(screen.getByRole('dialog', { name: /story presentation/i })).toBeInTheDocument();

    escape();
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
    expect(screen.getByText('Ask Your Own Question')).toBeInTheDocument(); // still on the dashboard
    expect(onHeroPage()).not.toBeInTheDocument();

    escape();
    expect(onHeroPage()).toBeInTheDocument(); // now it navigates home
    expect(screen.queryByText('Ask Your Own Question')).not.toBeInTheDocument();
  });

  it('the DATALENS logo goes home but keeps the analysis in the sidebar, and re-opening it restores the dashboard', async () => {
    stubBackend();
    render(<App />);
    await uploadSalesCsv();

    fireEvent.click(screen.getByRole('button', { name: /datalens/i }));
    expect(onHeroPage()).toBeInTheDocument();
    const sidebar = screen.getByRole('complementary');
    fireEvent.click(within(sidebar).getByText('sales.csv'));
    expect(await screen.findByText('Ask Your Own Question')).toBeInTheDocument();
  });

  it('Escape does nothing while typing in a text field', async () => {
    stubBackend();
    render(<App />);
    await uploadSalesCsv();

    const field = document.createElement('input');
    document.body.appendChild(field);
    field.focus();
    escape();
    expect(onHeroPage()).not.toBeInTheDocument();
    field.remove();
  });

  it('the query builder re-queries the real data and relabels itself', async () => {
    stubBackend();
    render(<App />);
    await uploadSalesCsv();

    // It starts on the first measure by the first dimension the backend listed
    // (read from the response itself, not assumed).
    const { measure_columns: measures, dimension_columns: dims } = analysis.v2.filterable_data;
    expect(screen.getByText(`Total of ${measures[0]}, by ${dims[0]}`)).toBeInTheDocument();

    const other = dims[1];
    fireEvent.change(screen.getByLabelText('Broken down by'), { target: { value: other } });
    expect(screen.getByText(`Total of ${measures[0]}, by ${other}`)).toBeInTheDocument();
    fireEvent.change(screen.getByLabelText('Aggregation'), { target: { value: 'count' } });
    expect(screen.getByText(`Count of records, by ${other}`)).toBeInTheDocument();
  });

  it('save snapshot, then analysing the same data again, offers a "what changed" banner', async () => {
    stubBackend();
    render(<App />);
    await uploadSalesCsv();

    fireEvent.click(screen.getByRole('button', { name: /export/i }));
    fireEvent.click(screen.getByRole('menuitem', { name: /save snapshot/i }));
    expect(Object.keys(localStorage).some((k) => k.startsWith('datalens_snapshot::'))).toBe(true);

    escape(); // back to the landing page
    await uploadSalesCsv();
    expect(await screen.findByText(/updated version of/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'View what changed' }));
    expect(screen.getByText('Measures')).toBeInTheDocument();
  });

  it('Export > Python script downloads a script for the uploaded file, sending no row data', async () => {
    const fetchFn = vi.fn(async (url) => {
      if (url === '/api/analyze') return { ok: true, status: 200, json: async () => analysis };
      if (url === '/api/export/code') return { ok: true, status: 200, blob: async () => new Blob(['print(1)']) };
      return { ok: false, status: 404, json: async () => ({ detail: `unexpected request in test: ${url}` }) };
    });
    vi.stubGlobal('fetch', fetchFn);
    URL.createObjectURL = vi.fn(() => 'blob:fake');
    URL.revokeObjectURL = vi.fn();
    const click = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(function () { click.lastDownload = this.download; });

    render(<App />);
    await uploadSalesCsv();

    fireEvent.click(screen.getByRole('button', { name: /export/i }));
    // the click starts an async chain (request, blob, download, state change); act() waits for all of it
    await act(async () => { fireEvent.click(screen.getByRole('menuitem', { name: /python script/i })); });
    await vi.waitFor(() => expect(fetchFn).toHaveBeenCalledWith('/api/export/code', expect.anything()));

    const sent = JSON.parse(fetchFn.mock.calls.find((c) => c[0] === '/api/export/code')[1].body);
    expect(sent.file_name).toBe('sales.csv');
    expect(sent.filters).toBeNull();
    expect(sent.v2.filterable_data.rows).toEqual([]);
    expect(sent.v2.top_analyses.length).toBeGreaterThan(0);
    await vi.waitFor(() => expect(click.lastDownload).toBe('sales_datalens.py'));
  });

  it('Test a Hypothesis sends only the two chosen groups\' rows and shows the verdict', async () => {
    const result = {
      available: true, kind: 'numeric', group_a: 'West', group_b: 'East', group_column: 'Region', outcome_column: 'Sales',
      test: { id: 'welch_t', name: "Welch's t-test", why: 'Both groups have at least 30 rows.' },
      statistic_label: 'Difference in means (B \u2212 A)', difference: 1, interval: [-1, 3], interval_method: '95% interval',
      p_value: 0.4, significant: false, effect_size: { name: "Cohen's d", value: 0.1, label: 'negligible' },
      stats: { West: { n: 3, mean: 1, median: 1, std: 1 }, East: { n: 3, mean: 2, median: 2, std: 1 } },
      cross_check: { test: 'Mann-Whitney U', p_value: 0.5, agrees: true },
      headline: 'No clear difference in Sales between West and East.', caveats: ['Assumes independent rows.'],
    };
    const fetchFn = vi.fn(async (url) => {
      if (url === '/api/analyze') return { ok: true, status: 200, json: async () => analysis };
      if (url === '/api/hypothesis-test') return { ok: true, status: 200, json: async () => result };
      return { ok: false, status: 404, json: async () => ({ detail: `unexpected request in test: ${url}` }) };
    });
    vi.stubGlobal('fetch', fetchFn);

    render(<App />);
    await uploadSalesCsv();

    expect(await screen.findByRole('heading', { name: 'Test a Hypothesis' })).toBeInTheDocument();
    expect(fetchFn).not.toHaveBeenCalledWith('/api/hypothesis-test', expect.anything());   // never runs by itself
    fireEvent.click(screen.getByRole('button', { name: /run test/i }));
    expect(await screen.findByText('No clear difference in Sales between West and East.')).toBeInTheDocument();

    const call = fetchFn.mock.calls.find((c) => c[0] === '/api/hypothesis-test');
    const sent = JSON.parse(call[1].body);
    expect(sent.groups.length).toBeGreaterThan(0);
    expect(new Set(sent.groups)).toEqual(new Set([sent.group_a, sent.group_b]));
    expect(sent.groups).toHaveLength(sent.outcomes.length);
    expect(Object.keys(sent)).not.toContain('rows');
  });

  it('Share link: when the server refuses with personal data the first scan missed, it asks again and then shares with an acknowledgement', async () => {
    const shareBodies = [];
    const fetchFn = vi.fn(async (url, init) => {
      if (url === '/api/analyze') return { ok: true, status: 200, json: async () => analysis };
      if (url === '/api/share') {
        const body = JSON.parse(init.body);
        shareBodies.push(body);
        if (!body.acknowledge_personal_data) {
          return { ok: false, status: 409, json: async () => ({
            detail: 'This result appears to contain personal data.', code: 'personal_data',
            findings: [{ column: null, kind: 'email', label: 'email address', confidence: 'high', source: 'text', maskable: false }],
          }) };
        }
        return { ok: true, status: 200, json: async () => ({ token: 't', expires_at: 1, share_path: '/share/t' }) };
      }
      return { ok: false, status: 404, json: async () => ({ detail: `unexpected request in test: ${url}` }) };
    });
    vi.stubGlobal('fetch', fetchFn);
    Object.assign(navigator, { clipboard: { writeText: vi.fn().mockResolvedValue(undefined) } });

    render(<App />);
    await uploadSalesCsv();

    fireEvent.click(screen.getByRole('button', { name: /export/i }));
    await act(async () => { fireEvent.click(screen.getByRole('menuitem', { name: /share link/i })); });

    // 1) the upload-time scan flags Customer ID: the person masks it
    const first = await screen.findByRole('dialog', { name: 'Personal data may be included' });
    expect(first).toHaveTextContent("You're about to create");
    await act(async () => { fireEvent.click(within(first).getByRole('button', { name: /mask 1 selected/i })); });

    // the masked copy went to the server WITHOUT an acknowledgement, and the server refused it
    await vi.waitFor(() => expect(shareBodies).toHaveLength(1));
    expect(shareBodies[0]).not.toHaveProperty('acknowledge_personal_data');
    expect(shareBodies[0].v2.sensitive_data.columns.find((c) => c.column === 'Customer ID').masked).toBe(true);

    // 2) the dialog opens again, this time with what the SERVER found
    const second = await screen.findByRole('dialog', { name: 'Personal data may be included' });
    expect(second).toHaveTextContent('The server checked what is about to be shared');
    expect(second).toHaveTextContent('email address in the result text');
    await act(async () => { fireEvent.click(within(second).getByRole('button', { name: /continue without masking/i })); });

    // 3) a deliberate "share as is" is sent as an acknowledgement, and the link is created
    await vi.waitFor(() => expect(shareBodies).toHaveLength(2));
    expect(shareBodies[1].acknowledge_personal_data).toBe(true);
    expect(shareBodies[1].v2.sensitive_data.columns.find((c) => c.column === 'Customer ID').masked).toBe(true);   // earlier masking is kept
    await vi.waitFor(() => expect(navigator.clipboard.writeText).toHaveBeenCalledWith(expect.stringContaining('/share/t')));
  });

  it('Share link: cancelling the server\'s second question uploads nothing further', async () => {
    const shareBodies = [];
    vi.stubGlobal('fetch', vi.fn(async (url, init) => {
      if (url === '/api/analyze') return { ok: true, status: 200, json: async () => analysis };
      if (url === '/api/share') {
        shareBodies.push(JSON.parse(init.body));
        return { ok: false, status: 409, json: async () => ({ detail: 'x', code: 'personal_data', findings: [{ column: null, kind: 'email', label: 'email address', confidence: 'high', source: 'text', maskable: false }] }) };
      }
      return { ok: false, status: 404, json: async () => ({ detail: 'unexpected' }) };
    }));
    render(<App />);
    await uploadSalesCsv();
    fireEvent.click(screen.getByRole('button', { name: /export/i }));
    await act(async () => { fireEvent.click(screen.getByRole('menuitem', { name: /share link/i })); });
    await act(async () => { fireEvent.click(within(await screen.findByRole('dialog')).getByRole('button', { name: /mask 1 selected/i })); });
    await vi.waitFor(() => expect(shareBodies).toHaveLength(1));
    const second = await screen.findByText(/The server checked what is about to be shared/);
    await act(async () => { fireEvent.click(within(second.closest('[role="dialog"]')).getByRole('button', { name: 'Cancel' })); });
    await new Promise((r) => setTimeout(r, 50));
    expect(shareBodies).toHaveLength(1);                                    // nothing further was sent
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
  });

  it('Share link: the revoke key from creation is what the Export menu uses to delete that link', async () => {
    const shareLinks = [];
    const deletes = [];
    vi.stubGlobal('fetch', vi.fn(async (url, init) => {
      if (url === '/api/analyze') return { ok: true, status: 200, json: async () => analysis };
      if (url === '/api/share') {
        shareLinks.push(JSON.parse(init.body));
        return { ok: true, status: 200, json: async () => ({ token: 'tok_1', expires_at: 1, revoke_token: 'rev_1', share_path: '/share/tok_1' }) };
      }
      if (url === '/api/share/tok_1') {
        deletes.push(init);
        return { ok: true, status: 204 };
      }
      return { ok: false, status: 404, json: async () => ({ detail: 'unexpected' }) };
    }));
    Object.assign(navigator, { clipboard: { writeText: vi.fn().mockResolvedValue(undefined) } });

    render(<App />);
    await uploadSalesCsv();

    // Nothing to revoke until this tab creates a link.
    fireEvent.click(screen.getByRole('button', { name: /export/i }));
    expect(screen.queryByRole('menuitem', { name: /revoke share link/i })).not.toBeInTheDocument();
    await act(async () => { fireEvent.click(screen.getByRole('menuitem', { name: /share link/i })); });

    // The fixture has Customer ID, so the personal-data dialog asks first; masking is enough.
    const dialog = await screen.findByRole('dialog', { name: 'Personal data may be included' });
    await act(async () => { fireEvent.click(within(dialog).getByRole('button', { name: /mask 1 selected/i })); });
    await vi.waitFor(() => expect(shareLinks).toHaveLength(1));
    await vi.waitFor(() => expect(navigator.clipboard.writeText).toHaveBeenCalledWith(expect.stringContaining('/share/tok_1')));

    // Now the item exists, and deleting uses the URL token + the separate revoke key.
    fireEvent.click(screen.getByRole('button', { name: /export/i }));
    await act(async () => { fireEvent.click(screen.getByRole('menuitem', { name: /revoke share link/i })); });
    expect(deletes).toHaveLength(1);
    expect(deletes[0].method).toBe('DELETE');
    expect(deletes[0].headers).toEqual({ 'X-Share-Revoke': 'rev_1' });

    // And it is gone: this tab holds no key for that link any more.
    fireEvent.click(screen.getByRole('button', { name: /export/i }));
    expect(screen.queryByRole('menuitem', { name: /revoke share link/i })).not.toBeInTheDocument();
  });

  it('leaving the analyzing view stops polling without calling the job failed', async () => {
    const jobPolls = [];
    vi.stubGlobal('fetch', vi.fn(async (url) => {
      if (url === '/api/analyze') {
        return { ok: true, status: 202, json: async () => ({ job_id: 'job-quiet', status: 'queued' }) };
      }
      if (url === '/api/jobs/job-quiet') {
        jobPolls.push(url);
        return { ok: true, status: 200, json: async () => ({ job_id: 'job-quiet', status: 'processing', poll_after_seconds: 0.5 }) };
      }
      return { ok: false, status: 404, json: async () => ({ detail: `unexpected request in test: ${url}` }) };
    }));

    render(<App />);
    const input = document.querySelector('input[type="file"]');
    fireEvent.change(input, { target: { files: [new File(['a,b\n1,2'], 'sales.csv', { type: 'text/csv' })] } });

    // The analyzing view is up and its polling has started.
    await screen.findByText(/Reading sales\.csv/);
    await vi.waitFor(() => expect(jobPolls.length).toBeGreaterThan(0));

    escape(); // home: the analyzing view unmounts
    expect(screen.queryByText(/Reading sales\.csv/)).not.toBeInTheDocument();

    const pollsWhenLeft = jobPolls.length;
    await new Promise((r) => setTimeout(r, 1300)); // room for two 500 ms polls, if it kept going

    expect(jobPolls).toHaveLength(pollsWhenLeft);
    // Still running, not failed: leaving the view never becomes an error.
    expect(screen.getByText('Analyzing…')).toBeInTheDocument();
    expect(screen.queryByText(/Couldn't analyze/)).not.toBeInTheDocument();
  });

  describe('one polling run per session', () => {
    // A queued backend whose jobs never finish, so where the requests go and how
    // many arrive is the whole observable behavior. Every job waits 500 ms, the floor.
    function stubQueuedBackend() {
      const polls = {}; // job id -> number of polls
      let queued = 0;
      vi.stubGlobal('fetch', vi.fn(async (url) => {
        if (url === '/api/analyze') {
          queued += 1;
          const jobId = `job-${queued}`;
          polls[jobId] = 0;
          return { ok: true, status: 202, json: async () => ({ job_id: jobId, status: 'queued' }) };
        }
        const jobId = url.replace('/api/jobs/', '');
        if (polls[jobId] !== undefined) {
          polls[jobId] += 1;
          return { ok: true, status: 200, json: async () => ({ job_id: jobId, status: 'processing', poll_after_seconds: 0.5 }) };
        }
        return { ok: false, status: 404, json: async () => ({ detail: `unexpected request in test: ${url}` }) };
      }));
      return polls;
    }

    // Two uploads at once: sales.csv is shown, costs.csv polls with no view.
    async function uploadTwoFiles(polls) {
      render(<App />);
      const input = document.querySelector('input[type="file"]');
      const files = [
        new File(['a,b\n1,2'], 'sales.csv', { type: 'text/csv' }),
        new File(['c,d\n3,4'], 'costs.csv', { type: 'text/csv' }),
      ];
      fireEvent.change(input, { target: { files } });

      await screen.findByText(/Reading sales\.csv/);
      await vi.waitFor(() => {
        expect(polls['job-1']).toBeGreaterThan(0);
        expect(polls['job-2']).toBeGreaterThan(0);
      });
      await new Promise((r) => setTimeout(r, 100)); // let a request already in flight land
    }

    it('removing a session that is still loading stops its polling and no other', async () => {
      const polls = stubQueuedBackend();
      await uploadTwoFiles(polls);

      fireEvent.click(screen.getByRole('button', { name: 'Remove costs.csv' }));
      expect(screen.queryByText('costs.csv')).not.toBeInTheDocument();
      await new Promise((r) => setTimeout(r, 100));

      const removedWhenDropped = polls['job-2'];
      const keptWhenDropped = polls['job-1'];
      await new Promise((r) => setTimeout(r, 1300)); // room for two more 500 ms polls

      // No view, and no session left to show again: nothing keeps asking about job-2.
      expect(polls['job-2']).toBe(removedWhenDropped);
      // The session on screen is not affected by another one going away.
      expect(polls['job-1']).toBeGreaterThan(keptWhenDropped);
    });

    it('switching sessions stops only the one you left, and coming back resumes it once', async () => {
      const polls = stubQueuedBackend();
      await uploadTwoFiles(polls);

      const sidebar = screen.getByRole('complementary');
      fireEvent.click(within(sidebar).getByText('costs.csv'));
      await screen.findByText(/Reading costs\.csv/);
      await new Promise((r) => setTimeout(r, 100));

      const leftWhenSwitched = polls['job-1'];
      const shownWhenSwitched = polls['job-2'];
      await new Promise((r) => setTimeout(r, 1300));

      expect(polls['job-1']).toBe(leftWhenSwitched); // the session no longer on screen
      expect(polls['job-2']).toBeGreaterThan(shownWhenSwitched); // the one that is

      // Back to sales.csv: the job id stored at 202 is picked up again, from one run.
      fireEvent.click(within(sidebar).getByText('sales.csv'));
      await screen.findByText(/Reading sales\.csv/);
      await vi.waitFor(() => expect(polls['job-1']).toBeGreaterThan(leftWhenSwitched));

      const resumedAt = polls['job-1'];
      await new Promise((r) => setTimeout(r, 1300));
      const growth = polls['job-1'] - resumedAt;
      // One poller asks twice in this window; polling the same job twice would ask four times.
      expect(growth).toBeGreaterThanOrEqual(1);
      expect(growth).toBeLessThanOrEqual(3);
    });
  });

  // /api/compare is queued in worker mode, unlike /api/analyze-combined and
  // /api/analyze-joined, which always answer inline. So a comparing session is
  // the one multi-file flow that has a browser-side polling loop to stop.
  describe('a comparison that is queued', () => {
    // Uploads answer inline (two ready sessions to compare); only /api/compare queues.
    function stubCompareBackend() {
      let polls = 0;
      vi.stubGlobal('fetch', vi.fn(async (url) => {
        if (url === '/api/analyze') return { ok: true, status: 200, json: async () => analysis };
        if (url === '/api/compare') {
          return { ok: true, status: 202, json: async () => ({ job_id: 'job-cmp', status: 'queued' }) };
        }
        if (url === '/api/jobs/job-cmp') {
          polls += 1;
          return { ok: true, status: 200, json: async () => ({ job_id: 'job-cmp', status: 'processing', poll_after_seconds: 0.5 }) };
        }
        return { ok: false, status: 404, json: async () => ({ detail: `unexpected request in test: ${url}` }) };
      }));
      return () => polls;
    }

    async function startComparison(polls) {
      render(<App />);
      const input = document.querySelector('input[type="file"]');
      fireEvent.change(input, {
        target: {
          files: [
            new File(['a,b\n1,2'], 'jan.csv', { type: 'text/csv' }),
            new File(['a,b\n3,4'], 'feb.csv', { type: 'text/csv' }),
          ],
        },
      });
      await screen.findByText('Ask Your Own Question', {}, { timeout: 8000 });

      fireEvent.click(screen.getByRole('button', { name: /compare two files/i }));
      const boxes = screen.getAllByRole('checkbox');
      fireEvent.click(boxes[0]);
      fireEvent.click(boxes[1]);
      fireEvent.click(screen.getByRole('button', { name: /compare selected \(2\/2\)/i }));

      await screen.findByText(/Comparing files…/);
      await vi.waitFor(() => expect(polls()).toBeGreaterThan(0));
      await new Promise((r) => setTimeout(r, 100)); // let a request in flight land
    }

    const compareName = 'Compare: jan.csv vs feb.csv';

    it('stops polling when the comparing view is left, without failing it', async () => {
      const polls = stubCompareBackend();
      await startComparison(polls);

      escape(); // home: the comparing view unmounts
      expect(screen.queryByText(/Comparing files…/)).not.toBeInTheDocument();

      const whenLeft = polls();
      await new Promise((r) => setTimeout(r, 1300)); // room for two 500 ms polls

      expect(polls()).toBe(whenLeft);
      // Still running, not failed: leaving a view is never an error.
      expect(screen.getByText('Analyzing…')).toBeInTheDocument();
      expect(screen.queryByText('Failed')).not.toBeInTheDocument();
    });

    it('resumes the same comparison job once when the session is shown again', async () => {
      const polls = stubCompareBackend();
      await startComparison(polls);

      escape();
      const whenLeft = polls();
      await new Promise((r) => setTimeout(r, 700));
      expect(polls()).toBe(whenLeft); // stopped while away

      fireEvent.click(within(screen.getByRole('complementary')).getByText(compareName));
      await screen.findByText(/Comparing files…/);
      await vi.waitFor(() => expect(polls()).toBeGreaterThan(whenLeft));

      const resumedAt = polls();
      await new Promise((r) => setTimeout(r, 1300));
      const growth = polls() - resumedAt;
      // One poller asks once or twice here; polling the same job twice would ask more.
      expect(growth).toBeGreaterThanOrEqual(1);
      expect(growth).toBeLessThanOrEqual(3);
      expect(screen.getByText(/Comparing files…/)).toBeInTheDocument(); // no error state
    });

    it('stops polling when the comparing session is removed while loading', async () => {
      const polls = stubCompareBackend();
      await startComparison(polls);

      fireEvent.click(screen.getByRole('button', { name: `Remove ${compareName}` }));
      expect(screen.queryByText(compareName)).not.toBeInTheDocument();
      await new Promise((r) => setTimeout(r, 100));

      const whenRemoved = polls();
      await new Promise((r) => setTimeout(r, 1300));

      expect(polls()).toBe(whenRemoved);
    });
  });

  // /api/analyze-combined and /api/analyze-joined answer 202 in worker mode, so a
  // combining or joining session is a real polling run with a stored job id.
  describe('a combined or joined analysis that is queued', () => {
    const KINDS = [
      [
        'combine',
        {
          start: /combine files/i,
          run: /combine selected/i,
          name: 'Combined: jan.csv + feb.csv',
          analyzing: /Combining files…/,
          inline: { ...analysis, source_files: ['jan.csv', 'feb.csv'] },
        },
      ],
      [
        'join',
        {
          start: /join two files/i,
          run: /join selected/i,
          name: 'Join: jan.csv + feb.csv',
          analyzing: /Finding a shared key and joining files…/,
          inline: {
            ...analysis,
            join_info: {
              fact_file: 'jan.csv', dimension_file: 'feb.csv',
              key_in_fact_file: 'Customer ID', key_in_dimension_file: 'Customer ID',
              matched_rows: 2, total_rows: 2, match_rate_pct: 100, unmatched_rows: 0,
              shared_column_names: [],
            },
          },
        },
      ],
    ];
    const csvFiles = () => [
      new File(['a,b\n1,2'], 'jan.csv', { type: 'text/csv' }),
      new File(['a,b\n3,4'], 'feb.csv', { type: 'text/csv' }),
    ];
    const jobUrl = (url) => url.replace('/api/jobs/', '');

    // Uploads answer inline (two ready sessions to pick from); only the combined
    // or joined call queues, on a job that never finishes during the test.
    // `extraUpload` makes the next upload queue too, for the switching case.
    function stubMixBackend({ extraUpload = false } = {}) {
      const polls = { 'job-mix': 0, 'job-upload': 0 };
      let uploads = 0;
      vi.stubGlobal('fetch', vi.fn(async (url) => {
        if (url === '/api/analyze') {
          uploads += 1;
          if (extraUpload && uploads === 3) {
            return { ok: true, status: 202, json: async () => ({ job_id: 'job-upload', status: 'queued' }) };
          }
          return { ok: true, status: 200, json: async () => analysis };
        }
        if (url === '/api/analyze-combined' || url === '/api/analyze-joined') {
          return { ok: true, status: 202, json: async () => ({ job_id: 'job-mix', status: 'queued' }) };
        }
        const id = jobUrl(url);
        if (polls[id] !== undefined) {
          polls[id] += 1;
          return { ok: true, status: 200, json: async () => ({ job_id: id, status: 'processing', poll_after_seconds: 0.5 }) };
        }
        return { ok: false, status: 404, json: async () => ({ detail: `unexpected request in test: ${url}` }) };
      }));
      return polls;
    }

    async function startMix(kind, polls) {
      const k = KINDS.find(([name]) => name === kind)[1];
      render(<App />);
      const input = document.querySelector('input[type="file"]');
      fireEvent.change(input, { target: { files: csvFiles() } });
      await screen.findByText('Ask Your Own Question', {}, { timeout: 8000 });

      fireEvent.click(screen.getByRole('button', { name: k.start }));
      const boxes = screen.getAllByRole('checkbox');
      fireEvent.click(boxes[0]);
      fireEvent.click(boxes[1]);
      fireEvent.click(screen.getByRole('button', { name: k.run }));

      await screen.findByText(k.analyzing);
      await vi.waitFor(() => expect(polls['job-mix']).toBeGreaterThan(0));
      await new Promise((r) => setTimeout(r, 100)); // let a request in flight land
    }

    it.each(KINDS.map(([kind]) => [kind]))('%s: leaving the analyzing view stops its polling without failing it', async (kind) => {
      const k = KINDS.find(([name]) => name === kind)[1];
      const polls = stubMixBackend();
      await startMix(kind, polls);

      escape(); // home: the analyzing view unmounts
      expect(screen.queryByText(k.analyzing)).not.toBeInTheDocument();

      const whenLeft = polls['job-mix'];
      await new Promise((r) => setTimeout(r, 1300)); // room for two 500 ms polls

      expect(polls['job-mix']).toBe(whenLeft);
      // Still running, not failed: an intentional abort is never an error.
      expect(screen.getByText('Analyzing…')).toBeInTheDocument();
      expect(screen.queryByText('Failed')).not.toBeInTheDocument();
    });

    it.each(KINDS.map(([kind]) => [kind]))('%s: returning to the session resumes the same job once', async (kind) => {
      const k = KINDS.find(([name]) => name === kind)[1];
      const polls = stubMixBackend();
      await startMix(kind, polls);

      escape();
      const whenLeft = polls['job-mix'];
      await new Promise((r) => setTimeout(r, 700));
      expect(polls['job-mix']).toBe(whenLeft); // stopped while away

      fireEvent.click(within(screen.getByRole('complementary')).getByText(k.name));
      await screen.findByText(k.analyzing);
      await vi.waitFor(() => expect(polls['job-mix']).toBeGreaterThan(whenLeft));

      const resumedAt = polls['job-mix'];
      await new Promise((r) => setTimeout(r, 1300));
      const growth = polls['job-mix'] - resumedAt;
      // One poller asks once or twice here; polling the same job twice would ask more.
      expect(growth).toBeGreaterThanOrEqual(1);
      expect(growth).toBeLessThanOrEqual(3);
    });

    it.each(KINDS.map(([kind]) => [kind]))('%s: removing the loading session stops its polling', async (kind) => {
      const k = KINDS.find(([name]) => name === kind)[1];
      const polls = stubMixBackend();
      await startMix(kind, polls);

      fireEvent.click(screen.getByRole('button', { name: `Remove ${k.name}` }));
      expect(screen.queryByText(k.name)).not.toBeInTheDocument();
      await new Promise((r) => setTimeout(r, 100));

      const whenRemoved = polls['job-mix'];
      await new Promise((r) => setTimeout(r, 1300));
      expect(polls['job-mix']).toBe(whenRemoved);
    });

    it('a repeated resume does not add a second poller for the same job', async () => {
      const polls = stubMixBackend();
      await startMix('combine', polls);
      const name = KINDS[0][1].name;
      const sidebar = screen.getByRole('complementary');

      escape();
      fireEvent.click(within(sidebar).getByText(name));
      await screen.findByText(/Combining files…/);
      escape();
      fireEvent.click(within(sidebar).getByText(name));
      await screen.findByText(/Combining files…/);
      await vi.waitFor(() => expect(polls['job-mix']).toBeGreaterThan(0));

      const resumedAt = polls['job-mix'];
      await new Promise((r) => setTimeout(r, 1300));
      const growth = polls['job-mix'] - resumedAt;
      // Two or more pollers on the same job would ask four times or more.
      expect(growth).toBeGreaterThanOrEqual(1);
      expect(growth).toBeLessThanOrEqual(3);
    });

    it('switching from a queued combination leaves another session\'s polling alone', async () => {
      const polls = stubMixBackend({ extraUpload: true });
      await startMix('combine', polls);

      const sidebar = screen.getByRole('complementary');
      const input = document.querySelector('input[type="file"]');
      fireEvent.change(input, { target: { files: [new File(['c,d\n5,6'], 'costs.csv', { type: 'text/csv' })] } });
      await screen.findByText(/Reading costs\.csv…/);
      await vi.waitFor(() => expect(polls['job-upload']).toBeGreaterThan(0));
      await new Promise((r) => setTimeout(r, 100));

      const mixWhenSwitched = polls['job-mix'];
      const uploadWhenSwitched = polls['job-upload'];
      await new Promise((r) => setTimeout(r, 1300));

      expect(polls['job-mix']).toBe(mixWhenSwitched); // its view is gone
      expect(polls['job-upload']).toBeGreaterThan(uploadWhenSwitched); // the one on screen

      // And going back to the combined session picks up the same job again.
      fireEvent.click(within(sidebar).getByText(KINDS[0][1].name));
      await screen.findByText(/Combining files…/);
      await vi.waitFor(() => expect(polls['job-mix']).toBeGreaterThan(mixWhenSwitched));
    });

    it.each(KINDS.map(([kind]) => [kind]))('%s: an inline 200 still shows its dashboard with no job polling', async (kind) => {
      const k = KINDS.find(([name]) => name === kind)[1];
      const fetchFn = vi.fn(async (url) => {
        if (url === '/api/analyze') return { ok: true, status: 200, json: async () => analysis };
        if (url === '/api/analyze-combined' || url === '/api/analyze-joined') {
          return { ok: true, status: 200, json: async () => k.inline };
        }
        return { ok: false, status: 404, json: async () => ({ detail: `unexpected request in test: ${url}` }) };
      });
      vi.stubGlobal('fetch', fetchFn);

      render(<App />);
      const input = document.querySelector('input[type="file"]');
      fireEvent.change(input, { target: { files: csvFiles() } });
      await screen.findByText('Ask Your Own Question', {}, { timeout: 8000 });

      fireEvent.click(screen.getByRole('button', { name: k.start }));
      const boxes = screen.getAllByRole('checkbox');
      fireEvent.click(boxes[0]);
      fireEvent.click(boxes[1]);
      fireEvent.click(screen.getByRole('button', { name: k.run }));

      expect(await screen.findByText('Key Analyses', {}, { timeout: 8000 })).toBeInTheDocument();
      expect(fetchFn.mock.calls.filter(([url]) => url.startsWith('/api/jobs/'))).toHaveLength(0);
    });
  });

  describe('the reports that follow the filter bar', () => {
    const rows = analysis.v2.filterable_data.rows;
    const westRows = rows.filter((r) => r.Region === 'West');
    const FULL_HEADLINE = analysis.v2.drivers.comparisons[0].headline;
    const FILTERED_HEADLINE = 'WEST ONLY: Sales fell 12% among the rows in view.';

    const stub = ({ fail = false } = {}) => {
      const fetchFn = vi.fn(async (url) => {
        if (url === '/api/analyze') return { ok: true, status: 200, json: async () => analysis };
        if (url === '/api/filtered-reports') {
          if (fail) return { ok: false, status: 500, json: async () => ({ detail: 'The reports could not be updated for your filters.' }) };
          return { ok: true, status: 200, json: async () => ({
            available: true, rows_used: westRows.length,
            seasonality: analysis.v2.seasonality, period_comparison: analysis.v2.period_comparison,
            drivers: { ...analysis.v2.drivers, comparisons: [{ ...analysis.v2.drivers.comparisons[0], headline: FILTERED_HEADLINE }] },
            robustness: analysis.v2.robustness,
          }) };
        }
        return { ok: false, status: 404, json: async () => ({ detail: `unexpected request in test: ${url}` }) };
      });
      vi.stubGlobal('fetch', fetchFn);
      return fetchFn;
    };
    const calls = (fetchFn) => fetchFn.mock.calls.filter((c) => c[0] === '/api/filtered-reports');
    const filterToWest = async () => {
      fireEvent.click(screen.getByRole('button', { name: /^Region/ }));
      await act(async () => { fireEvent.click(screen.getByLabelText('West')); });
    };
    const openPatterns = () => fireEvent.click(screen.getByText('Patterns'));

    it('with no filter on, the server is never asked and the upload-time reports are shown', async () => {
      const fetchFn = stub();
      render(<App />);
      await uploadSalesCsv();
      openPatterns();
      await new Promise((r) => setTimeout(r, 500));
      expect(calls(fetchFn)).toHaveLength(0);
      expect(screen.getByText(FULL_HEADLINE)).toBeInTheDocument();
    });

    it('filtering to one region sends exactly those rows and shows the answer for them', async () => {
      const fetchFn = stub();
      render(<App />);
      await uploadSalesCsv();
      await filterToWest();
      openPatterns();

      expect(await screen.findByText(FILTERED_HEADLINE)).toBeInTheDocument();
      expect(calls(fetchFn)).toHaveLength(1);
      const body = JSON.parse(calls(fetchFn)[0][1].body);
      expect(body.columns.Region).toHaveLength(westRows.length);
      expect(new Set(body.columns.Region)).toEqual(new Set(['West']));
      expect(body.measure_aggregations).toEqual(analysis.v2.filterable_data.measure_aggregations);
      expect(body.metric_column).toBe(analysis.v2.drivers.metric);

      expect(screen.queryByText(FULL_HEADLINE)).not.toBeInTheDocument();
      expect(screen.getByRole('status')).toHaveTextContent(`describe the ${westRows.length} of ${rows.length} rows you are looking at`);
    });

    it('clearing the filter brings the upload-time reports back, with no note', async () => {
      stub();
      render(<App />);
      await uploadSalesCsv();
      await filterToWest();
      openPatterns();
      await screen.findByText(FILTERED_HEADLINE);

      await act(async () => { fireEvent.click(screen.getByRole('button', { name: /reset/i })); });
      expect(await screen.findByText(FULL_HEADLINE)).toBeInTheDocument();
      expect(screen.queryByText(FILTERED_HEADLINE)).not.toBeInTheDocument();
      expect(screen.queryByRole('status')).not.toBeInTheDocument();
    });

    it('if the server cannot update them, the full-data reports stay and the person is told', async () => {
      stub({ fail: true });
      render(<App />);
      await uploadSalesCsv();
      await filterToWest();
      openPatterns();
      expect(await screen.findByText(/Those four panels show the full dataset instead/)).toBeInTheDocument();
      expect(screen.getByText(FULL_HEADLINE)).toBeInTheDocument();
    });
  });
});
