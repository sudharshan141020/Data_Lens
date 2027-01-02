import { describe, it, expect, vi } from 'vitest';
import { render, screen } from '@testing-library/react';
import AnalyzingView from './AnalyzingView';

// The analyzing view is mounted only while its session is loading, so mounting
// and unmounting it is what ties the polling controller to that view's life.
describe('AnalyzingView lifecycle', () => {
  const session = { id: 's1', fileName: 'sales.csv', status: 'loading' };
  const callbacks = () => ({ onLeave: vi.fn(), onResume: vi.fn() });

  it('shows which work is in progress', () => {
    render(<AnalyzingView session={session} {...callbacks()} />);
    expect(screen.getByText('Reading sales.csv…')).toBeInTheDocument();
    expect(screen.getByText('Detecting columns, computing KPIs, ranking findings')).toBeInTheDocument();
  });

  it('asks for polling to stop when the view goes away', () => {
    const onLeave = vi.fn();
    const { unmount } = render(<AnalyzingView session={session} onLeave={onLeave} onResume={vi.fn()} />);
    expect(onLeave).not.toHaveBeenCalled();

    unmount();
    expect(onLeave).toHaveBeenCalledTimes(1);
    expect(onLeave).toHaveBeenCalledWith('s1');
  });

  it('resumes checking a job that was already accepted', () => {
    const onResume = vi.fn();
    render(<AnalyzingView session={{ ...session, jobId: 'job-1' }} onLeave={vi.fn()} onResume={onResume} />);
    expect(onResume).toHaveBeenCalledTimes(1);
    expect(onResume).toHaveBeenCalledWith('s1', 'job-1');
  });

  it('does not re-run the lifecycle on a re-render with fresh callbacks', () => {
    const first = callbacks();
    const { rerender } = render(
      <AnalyzingView session={{ ...session, jobId: 'job-1' }} {...first} />,
    );
    expect(first.onResume).toHaveBeenCalledTimes(1);

    // App passes new function identities every render; that alone must not abort
    // or restart polling (and the same session arriving again must not either).
    rerender(<AnalyzingView session={{ ...session, jobId: 'job-1' }} {...callbacks()} />);

    expect(first.onResume).toHaveBeenCalledTimes(1);
    expect(first.onLeave).not.toHaveBeenCalled();
  });

  it('does not resume anything before the upload has a job id', () => {
    const onResume = vi.fn();
    render(<AnalyzingView session={session} onLeave={vi.fn()} onResume={onResume} />);
    expect(onResume).not.toHaveBeenCalled();
  });

  it('resumes the job of whichever session it is showing', () => {
    const onResume = vi.fn();
    const { rerender } = render(
      <AnalyzingView session={{ ...session, jobId: 'job-1' }} onLeave={vi.fn()} onResume={onResume} />,
    );

    rerender(<AnalyzingView session={{ ...session, id: 's2', jobId: 'job-2' }} onLeave={vi.fn()} onResume={onResume} />);

    expect(onResume).toHaveBeenLastCalledWith('s2', 'job-2');
  });
});
