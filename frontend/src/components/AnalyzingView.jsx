import { useEffect, useRef } from 'react';

// The view shown while one session's analysis is in flight. It is mounted
// exactly while that session is loading, so its unmount means the person left
// the view (another session, the home screen, or the app itself).
//
// The browser-side polling belongs to that lifecycle: leaving stops it, and
// showing the session again resumes checking from the job id the upload stored.
// Neither touches the job -- it keeps running on the server, and its row stays
// the only authority on whether it succeeded.
export default function AnalyzingView({ session, onLeave, onResume }) {
  const { id, jobId } = session;

  // The callbacks are read through a ref so App passing a new function identity
  // on every render cannot re-run these effects (and so cannot abort polling
  // just because the component re-rendered).
  const callbacks = useRef({ onLeave, onResume });
  callbacks.current = { onLeave, onResume };

  useEffect(() => () => callbacks.current.onLeave(id), [id]);

  useEffect(() => {
    if (jobId) callbacks.current.onResume(id, jobId);
  }, [id, jobId]);

  const title = session.isCombined ? 'Combining files…'
    : session.isComparison ? 'Comparing files…'
      : session.isJoined ? 'Finding a shared key and joining files…'
        : `Reading ${session.fileName}…`;

  return (
    <div className="session-loading">
      <p className="upload-title">{title}</p>
      <p className="dim-sub">Detecting columns, computing KPIs, ranking findings</p>
    </div>
  );
}
