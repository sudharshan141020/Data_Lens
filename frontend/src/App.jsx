import { useState, useEffect, useMemo, useRef } from 'react';
import Sidebar from './components/Sidebar';
import MappingSummary from './components/MappingSummary';
import UploadZone from './components/UploadZone';
import ExecutiveSummary from './components/ExecutiveSummary';
import IntelligentDashboard from './components/IntelligentDashboard';
import StoryMode from './components/StoryMode';
import StoryPresentation from './components/StoryPresentation';
import AnalysisExplorerV2 from './components/AnalysisExplorerV2';
import FindingsPanel from './components/FindingsPanel';
import WeakPointsPanel from './components/WeakPointsPanel';
import DeepDivePanel from './components/DeepDivePanel';
import QueryBuilderPanel from './components/QueryBuilderPanel';
import HypothesisTestPanel from './components/HypothesisTestPanel';
import { useFilteredReports } from './useFilteredReports';
import DriftBanner from './components/DriftBanner';
import JoinBanner from './components/JoinBanner';
import SensitiveDataBanner from './components/SensitiveDataBanner';
import SensitiveExportDialog from './components/SensitiveExportDialog';
import { needsGuard, getSensitiveReport, maskV2, reportFromServerFindings } from './sensitiveUtils';
import { findMatchingSnapshot, computeDrift, saveSnapshot } from './snapshotUtils';
import WorkflowSteps from './components/WorkflowSteps';
import TopBar from './components/TopBar';
import ExportMenu from './components/ExportMenu';
import FilterBar from './components/FilterBar';
import SearchBar from './components/SearchBar';
import SampleGallery from './components/SampleGallery';
import { analyzeFile, resumeAnalysisJob, analyzeCombined, analyzeJoined, compareFiles, downloadCleanedCsv, loadSampleFile, exportPdf, exportHtml, createShareLink, revokeShareLink, fetchSharedAnalysis, exportCode, PersonalDataError } from './api';
import { exportAnalysisToExcel } from './exportReport';
import { buildFindingsText } from './findingsText';
import CompareView from './components/CompareView';
import AnalyzingView from './components/AnalyzingView';
import { applyFilters, recomputeAnalysis } from './filterUtils';
import { buildSearchIndex } from './searchUtils';

function makeId() {
  return (crypto.randomUUID && crypto.randomUUID()) || `${Date.now()}-${Math.random().toString(16).slice(2)}`;
}

// Pinned sessions first (most-recently-pinned first within that group),
// then everyone else in upload order.
function sortSessions(sessions) {
  const pinned = sessions.filter((s) => s.pinned);
  const rest = sessions.filter((s) => !s.pinned);
  return [...pinned, ...rest];
}

export default function App() {
  const [sessions, setSessions] = useState([]);
  const [activeId, setActiveId] = useState(null);
  const [uploadError, setUploadError] = useState(null);
  const [combineMode, setCombineMode] = useState(false);
  const [selectedForCombine, setSelectedForCombine] = useState([]);
  const [compareMode, setCompareMode] = useState(false);
  const [joinMode, setJoinMode] = useState(false);
  const [selectedForJoin, setSelectedForJoin] = useState([]);
  const [dismissedDriftFor, setDismissedDriftFor] = useState(null);
  const [presentingStory, setPresentingStory] = useState(false);
  const [exportGuard, setExportGuard] = useState(null); // { action, baseV2, report, variant, resolve, reject } while the personal-data dialog is open
  const [selectedForCompare, setSelectedForCompare] = useState([]);
  const [sampleLoadingId, setSampleLoadingId] = useState(null);
  const [pdfLoading, setPdfLoading] = useState(false);
  const [pdfError, setPdfError] = useState(null);
  const [filters, setFilters] = useState(null);
  const [jumpTarget, setJumpTarget] = useState(null);
  const jumpNonceRef = useRef(0);
  const [sharedLoadState, setSharedLoadState] = useState(null); // null | 'loading' | 'error'
  const [sharedLoadError, setSharedLoadError] = useState(null);
  // Share links created in this tab, by session id: { url, token, revokeToken }.
  // Deliberately memory-only -- the revoke token is the only proof this browser made
  // the link, and it is not something to leave lying around in storage.
  const [shareLinks, setShareLinks] = useState({});

  // One browser-side polling run per session, by session id. Leaving a session's
  // analyzing view stops its run (see AnalyzingView); the job keeps running on
  // the server, and showing the session again resumes checking the stored job id.
  const analysisRuns = useRef(new Map());

  const stopAnalysisPolling = (sessionId) => {
    const controller = analysisRuns.current.get(sessionId);
    if (!controller) return;
    analysisRuns.current.delete(sessionId);
    controller.abort();
  };

  // The run that settles a session's status. An abort is expected there -- the
  // view was left while the job kept running -- so it is not an error to show.
  const trackAnalysis = (sessionId, run) => {
    const controller = new AbortController();
    analysisRuns.current.set(sessionId, controller);
    const settle = (patch) => setSessions((prev) => prev.map((s) => (
      s.id === sessionId ? { ...s, ...patch } : s
    )));
    run(controller.signal)
      .then((data) => settle({ status: 'ready', result: data }))
      .catch((e) => {
        if (e?.name === 'AbortError') return; // left the view: still running, not failed
        settle({ status: 'error', error: e.message });
      })
      .finally(() => {
        if (analysisRuns.current.get(sessionId) === controller) analysisRuns.current.delete(sessionId);
      });
  };

  // Does nothing if this session is already being polled, so the view mounting
  // over a live run cannot end up polling the same job twice.
  const resumeAnalysis = (sessionId, jobId) => {
    if (analysisRuns.current.has(sessionId)) return;
    trackAnalysis(sessionId, (signal) => resumeAnalysisJob(jobId, { signal }));
  };

  useEffect(() => {
    // A share link looks like /share/<token> -- the SPA catch-all on the
    // backend already serves index.html for any non-API path, so this is
    // the only piece needed to make the link actually work: read the
    // token off the URL once on mount, fetch the stored snapshot, and
    // drop it into `sessions` as a normal (read-only) session. Reusing
    // the existing session/dashboard rendering this way means the shared
    // view gets every panel, filter, and export option for free, with no
    // separate rendering path to keep in sync.
    const match = window.location.pathname.match(/^\/share\/([\w-]+)/);
    if (!match) return;
    const token = match[1];
    setSharedLoadState('loading');
    fetchSharedAnalysis(token)
      .then((data) => {
        const sharedId = `shared-${token}`;
        setSessions([{
          id: sharedId,
          fileName: data.file_name,
          status: 'ready',
          result: { kpis: data.kpis, v2: data.v2 },
          error: null,
          pinned: false,
          sourceFile: null,
          isShared: true,
        }]);
        setActiveId(sharedId);
        setSharedLoadState(null);
      })
      .catch((e) => {
        setSharedLoadError(e.message || "This share link has expired or doesn't exist.");
        setSharedLoadState('error');
      });
  }, []);

  const handleJumpToAnalysis = (analysisId) => {
    jumpNonceRef.current += 1;
    setJumpTarget({ id: analysisId, nonce: jumpNonceRef.current });
  };

  useEffect(() => {
    setFilters(null); // a filter set for one dataset's columns doesn't apply to another
  }, [activeId]);

  useEffect(() => {
    // Escape goes back to the landing/home view — skipped while typing in
    // a text field so it can still blur/clear that field locally instead
    // of blowing away the current session, and skipped entirely while the
    // Story presentation overlay is open, since that overlay has its own
    // Escape-to-close behavior and shouldn't also navigate home underneath
    // itself.
    const handleKeyDown = (e) => {
      if (e.key !== 'Escape') return;
      if (presentingStory || exportGuard) return;
      const tag = document.activeElement?.tagName;
      if (tag === 'INPUT' || tag === 'TEXTAREA' || document.activeElement?.isContentEditable) return;
      setActiveId(null);
    };
    window.addEventListener('keydown', handleKeyDown);
    return () => window.removeEventListener('keydown', handleKeyDown);
  }, [presentingStory, exportGuard]);

  const handleFilesSelected = (files, errorMsg) => {
    setUploadError(errorMsg || null);
    if (!files.length) return;

    const newSessions = files.map((file) => ({
      id: makeId(),
      fileName: file.name,
      status: 'loading',
      result: null,
      error: null,
      pinned: false,
      sourceFile: file, // kept in memory so this file can be resent later for combining
      isCombined: false,
    }));

    setSessions((prev) => [...prev, ...newSessions]);
    setActiveId(newSessions[0].id);

    files.forEach((file, idx) => {
      const sessionId = newSessions[idx].id;
      const rememberJob = (jobId) => setSessions((prev) => prev.map((s) => (
        s.id === sessionId ? { ...s, jobId } : s
      )));
      trackAnalysis(sessionId, (signal) => analyzeFile(file, undefined, { signal, onJobQueued: rememberJob }));
    });
  };

  const [remappingId, setRemappingId] = useState(null);
  const [remapError, setRemapError] = useState(null);

  const handleRemapColumn = (sessionId, legacyRole, newColumn) => {
    const session = sessions.find((s) => s.id === sessionId);
    if (!session?.sourceFile) return; // combined sessions have no single source file to resend

    const nextOverrides = { ...(session.columnOverrides || {}), [legacyRole]: newColumn };
    setRemapError(null);
    setRemappingId(sessionId);

    analyzeFile(session.sourceFile, nextOverrides)
      .then((data) => {
        setSessions((prev) => prev.map((s) => (
          s.id === sessionId ? { ...s, result: data, columnOverrides: nextOverrides } : s
        )));
      })
      .catch((e) => setRemapError(e.message || 'Could not apply that column mapping.'))
      .finally(() => setRemappingId(null));
  };

  const handleRemove = (id) => {
    // A removed session has no view and can never be shown again, so leaving the
    // analyzing view is not the only way its polling should end.
    stopAnalysisPolling(id);
    setSessions((prev) => {
      const next = prev.filter((s) => s.id !== id);
      if (id === activeId) {
        setActiveId(next.length ? next[next.length - 1].id : null);
      }
      return next;
    });
    setSelectedForCombine((prev) => prev.filter((sid) => sid !== id));
    setSelectedForJoin((prev) => prev.filter((sid) => sid !== id));
  };

  const handleTogglePin = (id) => {
    setSessions((prev) => prev.map((s) => (
      s.id === id ? { ...s, pinned: !s.pinned } : s
    )));
  };

  // Personal-data guard. Resolves with { v2, acknowledged }: the v2 that is allowed to leave the
  // app (untouched, or a masked copy) and whether the person deliberately chose to share it as
  // is. `acknowledged` is what the server needs to accept a share it would otherwise refuse.
  // Rejects with { cancelled: true } when they back out. The session's own data is never
  // changed -- only the copy that is about to be shared or exported.
  //
  // Normally the dialog opens only when the upload-time scan found something. It also opens
  // when the SERVER refused a share (`report` given): it checks what is actually about to be
  // published and can find what the first scan did not.
  const guardedChoice = (session, action, { baseV2, report, variant } = {}) => new Promise((resolve, reject) => {
    const v2 = baseV2 || session.result.v2;
    if (!report && !needsGuard(v2)) { resolve({ v2, acknowledged: false }); return; }
    setExportGuard({ action, baseV2: v2, report: report || getSensitiveReport(v2), variant, resolve, reject });
  });

  const closeExportGuard = (columns) => {
    const g = exportGuard;
    if (!g) return;
    setExportGuard(null);
    if (columns === null) { g.reject(Object.assign(new Error('cancelled'), { cancelled: true })); return; }
    if (columns.length) g.resolve({ v2: maskV2(g.baseV2, columns).v2, acknowledged: false });
    else g.resolve({ v2: g.baseV2, acknowledged: true });   // "continue without masking" is a deliberate decision
  };

  const handleExportPdf = async (session) => {
    setPdfError(null);
    try {
      const { v2 } = await guardedChoice(session, 'pdf');
      setPdfLoading(true);
      await exportPdf(session.fileName, v2);
    } catch (err) {
      if (!err?.cancelled) setPdfError(err.message || 'The PDF report could not be generated.');
    } finally {
      setPdfLoading(false);
    }
  };

  const handleCopyFindings = async (session) => {
    const text = buildFindingsText(session);
    if (!text) return false;
    try {
      await navigator.clipboard.writeText(text);
      return true;
    } catch {
      return false;
    }
  };

  const handleDownloadCleanedCsv = async (session) => {
    if (!session?.sourceFile) throw new Error('No source file available for this session.');
    await downloadCleanedCsv(session.sourceFile, session.fileName);
  };

  const handleExportHtml = async (session) => {
    try {
      const { v2 } = await guardedChoice(session, 'html');
      await exportHtml(session.fileName, v2);
    } catch (err) {
      if (!err?.cancelled) throw err;
    }
  };

  const handleCreateShareLink = async (session) => {
    try {
      let attempt = {};
      for (;;) {
        const choice = await guardedChoice(session, 'share', attempt);
        try {
          const link = await createShareLink(session.fileName, session.result.kpis, choice.v2, { acknowledge: choice.acknowledged });
          setShareLinks((prev) => ({ ...prev, [session.id]: link }));
          return link.url;
        } catch (err) {
          if (!(err instanceof PersonalDataError)) throw err;
          // The server checked the payload itself and found personal data the scan did not.
          // Ask again with what it found, keeping any masking already applied.
          attempt = { baseV2: choice.v2, report: reportFromServerFindings(err.findings), variant: 'server' };
        }
      }
    } catch (err) {
      if (err?.cancelled) throw new Error('Share cancelled \u2014 nothing was uploaded.');
      throw err;
    }
  };

  // The revoke token only exists in this tab, so a link created on another device (or
  // before a reload) has nothing here to prove ownership with -- that is the point.
  const handleRevokeShareLink = async (session) => {
    const link = shareLinks[session.id];
    if (!link?.revokeToken) throw new Error('This link can no longer be revoked from this tab.');
    await revokeShareLink(link.token, link.revokeToken);
    setShareLinks((prev) => {
      const next = { ...prev };
      delete next[session.id];
      return next;
    });
  };

  const handleToggleCombineMode = () => {
    setCombineMode((m) => !m);
    setSelectedForCombine([]);
  };

  const handleToggleSelect = (id) => {
    setSelectedForCombine((prev) => (
      prev.includes(id) ? prev.filter((sid) => sid !== id) : [...prev, id]
    ));
  };

  const handleCombine = () => {
    const chosen = sessions.filter((s) => (
      selectedForCombine.includes(s.id) && s.status === 'ready' && s.sourceFile
    ));
    if (chosen.length < 2) return;

    const combinedId = makeId();
    const combinedName = `Combined: ${chosen.map((s) => s.fileName).join(' + ')}`;

    setSessions((prev) => [...prev, {
      id: combinedId,
      fileName: combinedName,
      status: 'loading',
      result: null,
      error: null,
      pinned: false,
      sourceFile: null,
      isCombined: true,
    }]);
    setActiveId(combinedId);
    setCombineMode(false);
    setSelectedForCombine([]);

    // Deliberately not trackAnalysis: /api/analyze-combined answers inline
    // (no 202, no job id), so there is no polling loop to stop or resume.
    analyzeCombined(chosen.map((s) => s.sourceFile))
      .then((data) => {
        setSessions((prev) => prev.map((s) => (
          s.id === combinedId ? { ...s, status: 'ready', result: data } : s
        )));
      })
      .catch((e) => {
        setSessions((prev) => prev.map((s) => (
          s.id === combinedId ? { ...s, status: 'error', error: e.message } : s
        )));
      });
  };

  const handleToggleCompareMode = () => {
    setCompareMode((m) => !m);
    setSelectedForCompare([]);
  };

  const handleToggleSelectForCompare = (id) => {
    setSelectedForCompare((prev) => {
      if (prev.includes(id)) return prev.filter((sid) => sid !== id);
      if (prev.length >= 2) return prev; // capped at exactly two
      return [...prev, id];
    });
  };

  const handleCompare = () => {
    const chosen = sessions.filter((s) => (
      selectedForCompare.includes(s.id) && s.status === 'ready' && s.sourceFile
    ));
    if (chosen.length !== 2) return;

    const compareId = makeId();
    const compareName = `Compare: ${chosen[0].fileName} vs ${chosen[1].fileName}`;

    setSessions((prev) => [...prev, {
      id: compareId,
      fileName: compareName,
      status: 'loading',
      result: null,
      error: null,
      pinned: false,
      sourceFile: null,
      isComparison: true,
    }]);
    setActiveId(compareId);
    setCompareMode(false);
    setSelectedForCompare([]);

    // A queued comparison polls like any other analysis: leaving the comparing
    // view stops the browser-side loop, and the stored job id resumes it.
    const rememberJob = (jobId) => setSessions((prev) => prev.map((s) => (
      s.id === compareId ? { ...s, jobId } : s
    )));
    trackAnalysis(compareId, (signal) => compareFiles(
      chosen[0].sourceFile, chosen[1].sourceFile, { signal, onJobQueued: rememberJob },
    ));
  };

  const handleToggleJoinMode = () => {
    setJoinMode((m) => !m);
    setSelectedForJoin([]);
  };

  const handleToggleSelectForJoin = (id) => {
    setSelectedForJoin((prev) => {
      if (prev.includes(id)) return prev.filter((sid) => sid !== id);
      if (prev.length >= 2) return prev; // capped at exactly two
      return [...prev, id];
    });
  };

  const handleJoin = () => {
    const chosen = sessions.filter((s) => (
      selectedForJoin.includes(s.id) && s.status === 'ready' && s.sourceFile
    ));
    if (chosen.length !== 2) return;

    const joinId = makeId();
    const joinName = `Join: ${chosen[0].fileName} + ${chosen[1].fileName}`;

    setSessions((prev) => [...prev, {
      id: joinId,
      fileName: joinName,
      status: 'loading',
      result: null,
      error: null,
      pinned: false,
      sourceFile: null,
      isJoined: true,
    }]);
    setActiveId(joinId);
    setJoinMode(false);
    setSelectedForJoin([]);

    // Inline like combine: nothing is queued, so nothing needs a controller.
    analyzeJoined(chosen[0].sourceFile, chosen[1].sourceFile)
      .then((data) => {
        setSessions((prev) => prev.map((s) => (
          s.id === joinId ? { ...s, status: 'ready', result: data } : s
        )));
      })
      .catch((e) => {
        setSessions((prev) => prev.map((s) => (
          s.id === joinId ? { ...s, status: 'error', error: e.message } : s
        )));
      });
  };

  const handleTrySample = (sample) => {
    setSampleLoadingId(sample.id);
    loadSampleFile(sample.filename)
      .then((file) => handleFilesSelected([file], null))
      .catch((e) => setUploadError(e.message))
      .finally(() => setSampleLoadingId(null));
  };

  const displaySessions = sortSessions(sessions);
  const activeSession = sessions.find((s) => s.id === activeId);
  const isSharedMode = !!activeSession?.isShared;

  const filterableData = activeSession?.result?.v2?.filterable_data;
  const hasActiveFilters = !!(filters && (
    filters.dateFrom || filters.dateTo ||
    Object.values(filters.dimensionFilters || {}).some((s) => s && s.size > 0)
  ));

  const filteredRows = useMemo(() => {
    if (!filterableData?.available) return [];
    if (!hasActiveFilters) return filterableData.rows;
    return applyFilters(filterableData.rows, filters);
  }, [filterableData, filters, hasActiveFilters]);

  // Seasonality, Period Comparison, "Why did it change?" and Robustness follow the filter bar by being recomputed
  // on the server for exactly the rows in view (see filtered_reports.py).
  const filteredReports = useFilteredReports({ v2: activeSession?.result?.v2, rows: filteredRows, active: hasActiveFilters });

  // Snapshot/drift: is there a previously-saved snapshot (this browser only)
  // that looks like an earlier version of the dataset now active? Only for
  // a genuine single-file upload, ready, with filterable_data available
  // (same requirement buildSnapshot itself has), and not dismissed already.
  const isPlainSession = activeSession?.status === 'ready' && activeSession.sourceFile
    && !activeSession.isCombined && !activeSession.isComparison && !activeSession.isJoined && !isSharedMode;
  const driftMatch = useMemo(() => {
    if (!isPlainSession || dismissedDriftFor === activeId) return null;
    return findMatchingSnapshot(activeSession);
  }, [isPlainSession, activeSession, activeId, dismissedDriftFor]);
  const drift = useMemo(() => {
    if (!driftMatch) return null;
    return computeDrift(driftMatch.snapshot, activeSession);
  }, [driftMatch, activeSession]);

  const displayedTopAnalyses = useMemo(() => {
    const raw = activeSession?.result?.v2?.top_analyses || [];
    if (!hasActiveFilters) return raw;
    return raw.map((a) => recomputeAnalysis(a, filteredRows));
  }, [activeSession, hasActiveFilters, filteredRows]);

  const displayedAllAnalyses = useMemo(() => {
    const raw = activeSession?.result?.v2?.all_analyses || [];
    if (!hasActiveFilters) return raw;
    return raw.map((a) => recomputeAnalysis(a, filteredRows));
  }, [activeSession, hasActiveFilters, filteredRows]);

  const searchIndex = useMemo(() => {
    if (!activeSession?.result?.v2) return [];
    return buildSearchIndex(activeSession.result.v2);
  }, [activeSession]);

  if (sharedLoadState === 'loading') {
    return (
      <div className="app-shell">
        <TopBar />
        <main className="app-main-area centered">
          <div className="empty-state">
            <p className="dim-sub">Loading shared analysis…</p>
          </div>
        </main>
      </div>
    );
  }

  if (sharedLoadState === 'error') {
    return (
      <div className="app-shell">
        <TopBar />
        <main className="app-main-area centered">
          <div className="empty-state">
            <p className="upload-error">{sharedLoadError}</p>
            <a href="/" className="upload-browse-btn" style={{ display: 'inline-block', marginTop: 12 }}>Analyze your own data</a>
          </div>
        </main>
      </div>
    );
  }

  return (
    <div className="app-shell">
      <TopBar />

      {sessions.length > 0 && !isSharedMode && (
        <Sidebar
          sessions={displaySessions}
          activeId={activeId}
          onSelect={setActiveId}
          onRemove={handleRemove}
          onFilesSelected={handleFilesSelected}
          uploadError={uploadError}
          onTogglePin={handleTogglePin}
          combineMode={combineMode}
          onToggleCombineMode={handleToggleCombineMode}
          selectedForCombine={selectedForCombine}
          onToggleSelect={handleToggleSelect}
          onCombine={handleCombine}
          compareMode={compareMode}
          onToggleCompareMode={handleToggleCompareMode}
          selectedForCompare={selectedForCompare}
          joinMode={joinMode}
          onToggleJoinMode={handleToggleJoinMode}
          selectedForJoin={selectedForJoin}
          onToggleSelectForJoin={handleToggleSelectForJoin}
          onJoin={handleJoin}
          onToggleSelectForCompare={handleToggleSelectForCompare}
          onCompare={handleCompare}
          onLogoClick={() => setActiveId(null)}
        />
      )}

      <main className={`app-main-area ${sessions.length === 0 ? 'centered' : ''}`}>
        {isSharedMode && (
          <p className="dim-sub" style={{ padding: '10px 16px', borderBottom: '1px solid var(--border-soft)', marginBottom: 4 }}>
            You're viewing a shared analysis (read-only) — <a href="/">analyze your own data</a>
          </p>
        )}
        {!activeSession && (
          <div className="empty-state">
            <div className="hero">
              <div className="brand">
                <span className="brand-mark" />
                <span className="brand-name">DATALENS</span>
              </div>
              <p className="hero-kicker">Automated Data Intelligence</p>
              <p className="hero-desc">
                Upload any Excel, CSV, JSON, or Parquet file and instantly surface trends,
                correlations, outliers, and concrete recommendations — ranked
                by how much they actually matter. Works on any dataset;
                sales files unlock deeper findings like profit risk and
                customer concentration automatically.
              </p>
            </div>

            <UploadZone onFilesSelected={handleFilesSelected} error={uploadError} />

            <SampleGallery onTrySample={handleTrySample} loadingId={sampleLoadingId} />

            <WorkflowSteps />

            <ul className="trust-list">
              <li>✓ Automatic column detection — works on files it's never seen</li>
              <li>✓ Rule-based, ranked findings — no AI calls, nothing sent to third parties</li>
              <li>✓ Nothing stored — each file is processed in memory and discarded</li>
            </ul>

            <p className="tech-line dim-sub">
              Powered by <span className="mono">React • FastAPI • Python • pandas</span>
            </p>
          </div>
        )}

        {activeSession && activeSession.status === 'loading' && (
          <AnalyzingView
            session={activeSession}
            onLeave={stopAnalysisPolling}
            onResume={resumeAnalysis}
          />
        )}

        {activeSession && activeSession.status === 'error' && (
          <div className="session-loading">
            <p className="upload-title" style={{ color: 'var(--red)' }}>Couldn't analyze {activeSession.fileName}</p>
            <p className="dim-sub">{activeSession.error}</p>
          </div>
        )}

        {activeSession && activeSession.status === 'ready' && activeSession.isComparison && (
          <CompareView data={activeSession.result} />
        )}

        {activeSession && activeSession.status === 'ready' && !activeSession.isComparison && (
          <div className="dashboard">
            {activeSession.isCombined && (
              <p className="dim-sub" style={{ marginBottom: 12 }}>
                Merged from {activeSession.result.source_files?.join(', ')}
              </p>
            )}

            {activeSession.isJoined && <JoinBanner info={activeSession.result.join_info} />}

            <SensitiveDataBanner v2={activeSession.result.v2} />

            <div className="export-row">
              <ExportMenu
                onExportExcel={() => exportAnalysisToExcel(activeSession)}
                onExportPdf={() => handleExportPdf(activeSession)}
                onCopyFindings={() => handleCopyFindings(activeSession)}
                onDownloadCleanedCsv={activeSession.sourceFile ? () => handleDownloadCleanedCsv(activeSession) : null}
                onExportHtml={() => handleExportHtml(activeSession)}
                onExportCode={isPlainSession ? () => exportCode(activeSession.fileName, activeSession.result.v2, filters) : null}
                onCreateShareLink={() => handleCreateShareLink(activeSession)}
                onRevokeShareLink={shareLinks[activeSession.id]?.revokeToken ? () => handleRevokeShareLink(activeSession) : null}
                onSaveSnapshot={isPlainSession ? () => saveSnapshot(activeSession) : null}
                pdfLoading={pdfLoading}
              />
            </div>
            {pdfError && <p className="export-error">{pdfError}</p>}

            <ExecutiveSummary fileName={activeSession.fileName} v2={activeSession.result.v2} />

            <MappingSummary
              result={activeSession.result}
              onRemap={(role, col) => handleRemapColumn(activeSession.id, role, col)}
              remapping={remappingId === activeSession.id}
              remapError={remapError}
            />

            <SearchBar index={searchIndex} onJumpToAnalysis={handleJumpToAnalysis} />

            <FilterBar
              filterableData={filterableData}
              filters={filters}
              onChange={setFilters}
              filteredCount={filteredRows.length}
              totalCount={filterableData?.rows?.length || 0}
            />

            {driftMatch && (
              <DriftBanner match={driftMatch} drift={drift} onDismiss={() => setDismissedDriftFor(activeId)} />
            )}

            <IntelligentDashboard topAnalyses={displayedTopAnalyses} tickNum="02" filtersActive={hasActiveFilters} />

            <StoryMode story={activeSession.result.v2.story} tickNum="03" onPresent={() => setPresentingStory(true)} />
            {presentingStory && (
              <StoryPresentation story={activeSession.result.v2.story} onClose={() => setPresentingStory(false)} />
            )}

            <QueryBuilderPanel filterableData={filterableData} rows={filteredRows} tickNum="04" />

            <HypothesisTestPanel filterableData={filterableData} rows={filteredRows} tickNum={null} />

            <div className="dashboard-grid">
              <AnalysisExplorerV2 analyses={displayedAllAnalyses} tickNum="05" filtersActive={hasActiveFilters} jumpTarget={jumpTarget} />
              <FindingsPanel findings={activeSession.result.v2.findings} tickNum="06" />
              <WeakPointsPanel weakPoints={activeSession.result.v2.weak_points} tickNum="07" />
              <DeepDivePanel v2={activeSession.result.v2} tickNum="08" filtered={hasActiveFilters ? filteredReports : null} totalRows={filterableData?.rows?.length || 0} />
            </div>
          </div>
        )}
      </main>

      {exportGuard && (
        <SensitiveExportDialog
          action={exportGuard.action}
          report={exportGuard.report}
          variant={exportGuard.variant}
          onConfirm={({ columns }) => closeExportGuard(columns)}
          onCancel={() => closeExportGuard(null)}
        />
      )}
    </div>
  );
}
