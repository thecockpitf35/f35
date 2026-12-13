import React, { useEffect, useState } from 'react';
import {
  Check,
  CheckCircle2,
  Copy,
  Download,
  FileCode2,
  GitBranch,
  Layers,
  ShieldCheck,
  Zap,
} from 'lucide-react';
import { COCKPIT_BADGE_FALLBACK_URI, COCKPIT_BADGE_SRC } from './SplashScreen';

interface AuditItem {
  id: string;
  area: string;
  lineRef: string;
  symptom: string;
  rootCause: string;
  resolution: string;
}

const AUDIT_FINDINGS: AuditItem[] = [
  {
    id: 'hist-cap',
    area: 'Historical Truncation & Dropdown Dead-End',
    lineRef: 'chartpro995.py:4514, 5269',
    symptom: 'Searching "5000" shows "No options found"; selecting "All" still caps at 1,000 points.',
    rootCause:
      'points-limit only exposed [All, 100, 300, 1000], and update_chart forced calc_limit = max(points_limit or 1000, 1000).',
    resolution:
      'Expanded options through 50,000 + All (-1), honored points_limit directly, and paired with HistoryChunkIndex lazy backward loading.',
  },
  {
    id: 'byte-window',
    area: 'Discarded Older Archive Chunks',
    lineRef: 'chartpro995.py:302, 495–529',
    symptom: 'Cannot pan or zoom back across full session history.',
    rootCause:
      'MAX_ROWS_IN_MEMORY = 8000 and initial 3.5 MB tail seek dropped earlier records with no backward pagination.',
    resolution:
      'Built HistoryChunkIndex with 1,000-line byte-offset checkpoints, 50,000-row bounded ring buffer, and on-demand ensure_history_loaded().',
  },
  {
    id: 'timeline-gaps',
    area: 'Stretched Multi-Hour Gaps & Linear Scale',
    lineRef: 'chartpro995.py:5286, 5329',
    symptom: 'Offline periods (e.g. 12:00–17:20) stretch across 60% of the chart; -200 to 600 linear padding flattens 1x–5x moves.',
    rootCause:
      'Raw datetime X-axis renders wall-clock emptiness as flat lines; Y-axis defaulted to unrestricted linear auto-range.',
    resolution:
      'Added Compressed Round Index timeline toggle (eliminating gaps while showing timestamps on hover/ticks) + Log/Linear Y-axis toggle.',
  },
  {
    id: 'rsi-macd',
    area: 'SMA RSI Artifact & Missing MACD',
    lineRef: 'chartpro995.py:602–608',
    symptom: 'RSI shows artificial 50-line plateaus and jitter; MACD pane is absent.',
    rootCause:
      'compute_rsi used simple rolling mean with min_periods=1 and .fillna(50) rather than Wilder smoothing with strict warm-up.',
    resolution:
      'Implemented compute_wilder_rsi (strict NaN warm-up + RSI-MA) and full compute_macd (12, 26, 9 EMA + histogram) with synced crosshairs.',
  },
  {
    id: 'vol-colors',
    area: 'Dead Directional Volume Coloring',
    lineRef: 'chartpro995.py:617',
    symptom: 'Volume bars render uniformly blue; Players renders as a flat area trace.',
    rootCause:
      'directional_bar_colors() was defined but never wired into traces; comparison direction and boundaries were undocumented.',
    resolution:
      'Implemented compute_directional_volume_colors() for both Total Bets and Player Count with explicit prev (i vs i-1) / next (i+1 vs i) modes.',
  },
  {
    id: 'feed-contention',
    area: 'Synchronous Callback I/O & Lock Contention',
    lineRef: 'chartpro995.py:454, 5811, 6170',
    symptom: 'UI stalls on live refresh, potential race conditions on AGM engine updates, and O(N²) CSV saves.',
    rootCause:
      'Multiple callbacks called refresh_data() synchronously with full pd.concat/sort; _engine mutated without a lock.',
    resolution:
      'Moved JSONL tailing to FeedReliabilityEngine daemon thread with dedup/reordering, exponential backoff + jitter, version gating, and _engine_lock.',
  },
  {
    id: 'cursor-zoom-dropdown',
    area: 'Cursor-Anchored 2D Zoom & Dropdown View Deck',
    lineRef: 'chartpro995.py:3777, 5312 | ChartCanvas.tsx:1268',
    symptom: 'Long vertical page scrolling across 6 analytical modules; wheel zoom in time mode drifted from cursor; Y-axis zoom centered instead of cursor-anchoring.',
    rootCause:
      'Monolithic stacked layout forced vertical scroll; time-axis wheel zoom scaled linearly on array indices rather than timestamps; chart lacked adaptive uirevision keys across mode switches.',
    resolution:
      'Added persistent Dashboard View Dropdown (All Overview / individual panels) keeping Dash callbacks mounted, plus exact 2D cursor-anchored X (index & time) and Y (log & linear) zooming.',
  },
  {
    id: 'branding-splash-theme',
    area: 'Startup Splash Freeze (20% Lock), Backdrop, Audio & Badge Integrity',
    lineRef: 'chartpro995.py:362, 3615, 4495, 6622, 6995 | feed_reliability.py:121, 426',
    symptom: 'Splash screen stalled at 20%, "Enter Cockpit →" lagged behind HTTP queue, badge alt text flashed when asset path missed, and >8 MB archives churned 2 MB catch-up chunks.',
    rootCause:
      'update_agm & save_csv replayed 4,000+ historical rows into CSVs under _engine_lock on tick 1 without in-flight guards; update_startup_splash blocked on refresh_data(); FeedReliabilityEngine stopped initial scan at 8 MB.',
    resolution:
      'Added fast AGMEngine.warm_start catch-up, CSV cold-start tail sync, non-blocking per-callback in-flight locks, tail-first EOF chunk indexing in feed_reliability.py, lock-free splash-interval + 0 ms clientside dismissal, full-screen F-35 backdrop + SVG badge fallback, and 3-stage fighter-pilot Web Audio / Speech comms.',
  },
];

const VERIFICATION_ITEMS = [
  {
    category: 'Full-History Navigation & Scaling',
    checks: [
      'Select 5,000, 15,000, or All (-1) points without "No options found" or silent 1,000-row clamping.',
      'Wheel-zoom over any X point in both Compressed Rounds and Wall-Clock Time modes and confirm the point under the cursor stays stationary.',
      'Hold Shift+Wheel or wheel/drag the right Y-axis gutter and confirm vertical Log/Linear scaling anchors at cursor height.',
      'Switch the Analytics & Dash View Dropdown between All Overview and individual panels (Counters/SHTC, Stats, Markov Advisor, AGM/NRO, Distribution) without losing state.',
    ],
  },
  {
    category: 'Interactive Drawing Tools & Persistence',
    checks: [
      'Create a Trend Line (2-click), Horizontal S/R Level (1-click), and S/R Zone box (2-click) with optional Magnet Snap.',
      'Select and drag endpoints or bodies; verify coordinates stay locked across pan, zoom, and log/linear toggles.',
      'Reload the page and verify drawings persist automatically.',
    ],
  },
  {
    category: 'Indicators & Directional Volume Bars',
    checks: [
      'Verify RSI uses Wilder smoothing with clean warm-up omission (no flat-50 start) and configurable RSI/MA periods.',
      'Verify MACD renders MACD line, Signal line, and +/- Histogram with zero-line and synchronized crosshair readout.',
      'Switch Volume Metric between Total Bets and Player Count and verify Green (>), Red (<), and Neutral (=) coloring.',
      'Verify "vs Prev (i-1)" keeps bar[0] neutral and "vs Next (i+1)" keeps bar[N-1] neutral with zero off-by-one ambiguity.',
    ],
  },
  {
    category: 'Live Feed Reliability & Backpressure',
    checks: [
      'Run sustained live ticks and verify smooth canvas rendering via spike-preserving Min-Max decimation.',
      'Trigger Simulate Outage to observe fault isolation, exponential backoff with jitter, STALE warning, and automatic recovery.',
      'Trigger Inject Duplicate to verify deduplication counter increments without polluting series or indicators.',
    ],
  },
  {
    category: 'Codebase Harmony & Live Deployment Readiness',
    checks: [
      'Confirm zero missing Dash layout/callback IDs across chartpro995.py (AST verified: 106 layout IDs, 0 missing).',
      'Verify atexit + try/finally cleanup stops FeedReliabilityEngine daemon thread cleanly on exit.',
      'Run verify_suite.py to validate DrawingStore JSON persistence, HistoryChunkIndex paging/truncation recovery, and dedup/reorder buffer.',
      'Run TypeScript verification suite validating Wilder RSI/MACD warm-up, 2D cursor-anchored zoom invariants, and 65,000-round buffer rollover.',
    ],
  },
];

const PYTHON_FILES = [
  {
    name: 'chartpro995.py',
    role: 'Upgraded Dash application integrating startup splash & badge, non-glare Dark/Light themes, view dropdown, engine lock, lazy chunks, MACD, Wilder RSI, directional volume, and drawings',
  },
  {
    name: 'feed_reliability.py',
    role: 'Background daemon JSONL tailer, 1,000-line byte-offset chunk index, 50k ring buffer, dedup/reorder, exponential backoff + jitter',
  },
  {
    name: 'chart_indicators.py',
    role: 'Wilder RSI, MACD, Bollinger Bands, Min-Max spike-preserving decimation, and explicit prev/next directional volume coloring',
  },
  {
    name: 'drawing_tools.py',
    role: 'Thread-safe JSON DrawingStore for trend lines, horizontal S/R levels, S/R zones, and Plotly relayout edit synchronization',
  },
  {
    name: 'verify_suite.py',
    role: 'Automated Python verification suite covering AST layout IDs, DrawingStore CRUD/persistence, HistoryChunkIndex paging & rotation recovery, and dedup/reorder stress tests',
  },
];

interface AuditAndCodeViewProps {
  mode: 'audit' | 'python';
}

export const AuditAndCodeView: React.FC<AuditAndCodeViewProps> = ({ mode }) => {
  const [selectedFile, setSelectedFile] = useState(PYTHON_FILES[0].name);
  const [codeMap, setCodeMap] = useState<Record<string, string>>({});
  const [loading, setLoading] = useState(false);
  const [copied, setCopied] = useState(false);
  const [checkedMap, setCheckedMap] = useState<Record<string, boolean>>({});

  useEffect(() => {
    if (mode !== 'python') return;
    if (codeMap[selectedFile]) return;
    let cancelled = false;
    setLoading(true);
    fetch(`/python_upgrade/${selectedFile}`)
      .then((res) => res.text())
      .then((txt) => {
        if (!cancelled) {
          setCodeMap((prev) => ({ ...prev, [selectedFile]: txt }));
          setLoading(false);
        }
      })
      .catch(() => {
        if (!cancelled) setLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [mode, selectedFile, codeMap]);

  const activeCode = codeMap[selectedFile] || '';

  const handleCopy = () => {
    if (!activeCode) return;
    navigator.clipboard.writeText(activeCode);
    setCopied(true);
    setTimeout(() => setCopied(false), 1800);
  };

  const triggerBlobDownload = (filename: string, content: string) => {
    const blob = new Blob([content], { type: 'text/x-python;charset=utf-8' });
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = filename;
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  };

  const handleDownloadSelected = async () => {
    let txt = codeMap[selectedFile];
    if (!txt) {
      const res = await fetch(`/python_upgrade/${selectedFile}`);
      txt = await res.text();
      setCodeMap((prev) => ({ ...prev, [selectedFile]: txt }));
    }
    if (txt) triggerBlobDownload(selectedFile, txt);
  };

  const handleDownloadAll = async () => {
    for (const f of PYTHON_FILES) {
      let txt = codeMap[f.name];
      if (!txt) {
        const res = await fetch(`/python_upgrade/${f.name}`);
        txt = await res.text();
        setCodeMap((prev) => ({ ...prev, [f.name]: txt }));
      }
      if (txt) {
        triggerBlobDownload(f.name, txt);
        await new Promise((r) => setTimeout(r, 180));
      }
    }
  };

  if (mode === 'audit') {
    return (
      <div className="h-full overflow-y-auto bg-slate-50 dark:bg-[#0f131d] px-6 py-8">
        <div className="mx-auto max-w-6xl space-y-10">
          {/* Architecture Baseline */}
          <section className="space-y-4">
            <div className="flex flex-wrap items-center justify-between gap-4 border-b border-[#d5dde8] pb-4 dark:border-[#2d364a]">
              <div className="space-y-1">
                <h2 className="text-xl font-bold tracking-tight text-[#162032] dark:text-[#e4e9f2]">
                  Architecture Audit & Root-Cause Diagnosis
                </h2>
                <p className="text-sm text-[#526075] dark:text-[#9aa7bd]">
                  End-to-end engineering analysis of <span className="font-mono-num">chartpro995.py</span> comparing the legacy Dash polling loop against the upgraded multi-threaded ring-buffer, splash bootstrap, and Plotly/Canvas pipeline.
                </p>
              </div>
              <img
                src={COCKPIT_BADGE_SRC}
                alt="The Cockpit Armageddon v15.3"
                onError={(e) => {
                  if (e.currentTarget.src !== COCKPIT_BADGE_FALLBACK_URI) {
                    e.currentTarget.src = COCKPIT_BADGE_FALLBACK_URI;
                  }
                }}
                className="h-14 w-14 rounded-full border border-amber-500/40 bg-[#0e131e] object-contain shadow-md"
              />
            </div>

            <div className="grid grid-cols-1 gap-4 md:grid-cols-3">
              <div className="rounded-lg border border-slate-200 dark:border-slate-800 bg-white dark:bg-[#131722] p-5">
                <div className="flex items-center gap-2 text-xs font-semibold uppercase tracking-wider text-blue-600 dark:text-blue-400">
                  <Layers className="h-4 w-4" />
                  Data Ingestion & Ring Buffer
                </div>
                <p className="mt-2 text-sm leading-relaxed text-slate-600 dark:text-slate-300">
                  Moved JSONL file tailing and JSON parsing onto a dedicated background daemon thread backed by a 50,000-row ring buffer, 1,000-line byte-offset checkpoints, and a 25,000-key deduplication & reordering window.
                </p>
              </div>
              <div className="rounded-lg border border-slate-200 dark:border-slate-800 bg-white dark:bg-[#131722] p-5">
                <div className="flex items-center gap-2 text-xs font-semibold uppercase tracking-wider text-emerald-600 dark:text-emerald-400">
                  <Zap className="h-4 w-4" />
                  Decimation & Dirty Gating
                </div>
                <p className="mt-2 text-sm leading-relaxed text-slate-600 dark:text-slate-300">
                  Replaced unconditional full-DataFrame redraws with monotonic version gating and spike-preserving Min-Max bucket decimation (~2,000 points max per viewport) so 500x spikes are never averaged away.
                </p>
              </div>
              <div className="rounded-lg border border-slate-200 dark:border-slate-800 bg-white dark:bg-[#131722] p-5">
                <div className="flex items-center gap-2 text-xs font-semibold uppercase tracking-wider text-amber-600 dark:text-amber-400">
                  <ShieldCheck className="h-4 w-4" />
                  Fault Isolation & Locking
                </div>
                <p className="mt-2 text-sm leading-relaxed text-slate-600 dark:text-slate-300">
                  Added truncated exponential backoff with full jitter on file/socket errors, stale-feed age alerts (&gt;15s), and a dedicated <span className="font-mono-num">_engine_lock</span> serializing Dash callback access to <span className="font-mono-num">AGMEngine</span>.
                </p>
              </div>
            </div>

            {/* Findings Table */}
            <div className="overflow-hidden rounded-lg border border-slate-200 dark:border-slate-800 bg-white dark:bg-[#131722]">
              <table className="w-full text-left text-sm">
                <thead className="border-b border-slate-200 dark:border-slate-800 bg-slate-50 dark:bg-[#181c28] text-xs font-semibold uppercase tracking-wider text-slate-500 dark:text-slate-400">
                  <tr>
                    <th className="px-4 py-3">Component / Line</th>
                    <th className="px-4 py-3">Observed Bug / Bottleneck</th>
                    <th className="px-4 py-3">Root Cause</th>
                    <th className="px-4 py-3">Implemented Fix</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-slate-200 dark:divide-slate-800">
                  {AUDIT_FINDINGS.map((item) => (
                    <tr key={item.id} className="align-top hover:bg-slate-50/60 dark:hover:bg-slate-800/30">
                      <td className="px-4 py-3.5 font-medium text-slate-900 dark:text-slate-100">
                        <div>{item.area}</div>
                        <div className="mt-1 font-mono-num text-xs text-blue-600 dark:text-blue-400">
                          {item.lineRef}
                        </div>
                      </td>
                      <td className="px-4 py-3.5 text-slate-600 dark:text-slate-300">{item.symptom}</td>
                      <td className="px-4 py-3.5 text-slate-600 dark:text-slate-300">{item.rootCause}</td>
                      <td className="px-4 py-3.5 text-emerald-700 dark:text-emerald-400">{item.resolution}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </section>

          {/* Directional Volume Contract */}
          <section className="rounded-lg border border-slate-200 dark:border-slate-800 bg-white dark:bg-[#131722] p-5">
            <div className="flex items-center gap-2 text-sm font-bold text-slate-900 dark:text-slate-100">
              <GitBranch className="h-4 w-4 text-blue-600 dark:text-blue-400" />
              Directional Volume Coloring Specification (Zero Off-By-One Ambiguity)
            </div>
            <div className="mt-3 grid grid-cols-1 gap-4 text-sm md:grid-cols-2">
              <div className="rounded border border-slate-200 dark:border-slate-800 bg-slate-50 dark:bg-[#0f131d] p-4">
                <div className="font-semibold text-slate-900 dark:text-slate-100">
                  Mode A: <span className="font-mono-num text-blue-600 dark:text-blue-400">prev</span> (Default)
                </div>
                <p className="mt-1.5 text-slate-600 dark:text-slate-300">
                  Compares <span className="font-mono-num">bar[i]</span> against prior bar <span className="font-mono-num">bar[i - 1]</span>. Green when <span className="font-mono-num">v[i] &gt; v[i-1]</span>, Red when <span className="font-mono-num">v[i] &lt; v[i-1]</span>, Neutral Gray when equal. Boundary <span className="font-mono-num">i = 0</span> has no predecessor and renders Neutral Gray.
                </p>
              </div>
              <div className="rounded border border-slate-200 dark:border-slate-800 bg-slate-50 dark:bg-[#0f131d] p-4">
                <div className="font-semibold text-slate-900 dark:text-slate-100">
                  Mode B: <span className="font-mono-num text-blue-600 dark:text-blue-400">next</span> (Forward Look)
                </div>
                <p className="mt-1.5 text-slate-600 dark:text-slate-300">
                  Compares next bar <span className="font-mono-num">bar[i + 1]</span> against <span className="font-mono-num">bar[i]</span>. Green when <span className="font-mono-num">v[i+1] &gt; v[i]</span>, Red when <span className="font-mono-num">v[i+1] &lt; v[i]</span>, Neutral Gray when equal. Boundary <span className="font-mono-num">i = N - 1</span> (live latest bar) renders Neutral Gray until <span className="font-mono-num">i + 1</span> arrives.
                </p>
              </div>
            </div>
          </section>

          {/* Interactive Verification Checklist */}
          <section className="space-y-4">
            <h3 className="text-lg font-bold text-slate-900 dark:text-slate-100">
              Engineering Verification Checklist
            </h3>
            <div className="grid grid-cols-1 gap-4 md:grid-cols-2">
              {VERIFICATION_ITEMS.map((group) => (
                <div
                  key={group.category}
                  className="rounded-lg border border-slate-200 dark:border-slate-800 bg-white dark:bg-[#131722] p-5"
                >
                  <div className="text-sm font-bold text-slate-900 dark:text-slate-100">
                    {group.category}
                  </div>
                  <div className="mt-3 space-y-2.5">
                    {group.checks.map((chk, idx) => {
                      const key = `${group.category}-${idx}`;
                      const checked = !!checkedMap[key];
                      return (
                        <label
                          key={key}
                          className="flex cursor-pointer items-start gap-2.5 text-sm text-slate-600 dark:text-slate-300"
                        >
                          <input
                            type="checkbox"
                            checked={checked}
                            onChange={() =>
                              setCheckedMap((prev) => ({ ...prev, [key]: !prev[key] }))
                            }
                            className="mt-1 h-4 w-4 rounded border-slate-300 text-blue-600 focus:ring-blue-500"
                          />
                          <span className={checked ? 'line-through opacity-65' : ''}>{chk}</span>
                        </label>
                      );
                    })}
                  </div>
                </div>
              ))}
            </div>
          </section>
        </div>
      </div>
    );
  }

  return (
    <div className="flex h-full flex-col bg-slate-50 dark:bg-[#0f131d] md:flex-row">
      {/* Module List Sidebar */}
      <aside className="w-full shrink-0 border-b border-slate-200 dark:border-slate-800 bg-white dark:bg-[#131722] p-4 md:w-80 md:border-b-0 md:border-r">
        <div className="text-xs font-semibold uppercase tracking-wider text-slate-500 dark:text-slate-400">
          Drop-in Python Upgrade Modules
        </div>
        <div className="mt-3 space-y-2">
          {PYTHON_FILES.map((f) => {
            const active = f.name === selectedFile;
            return (
              <button
                key={f.name}
                type="button"
                onClick={() => setSelectedFile(f.name)}
                className={`w-full rounded-lg border p-3 text-left transition ${
                  active
                    ? 'border-blue-500 bg-blue-50/70 dark:border-blue-500/70 dark:bg-blue-950/30'
                    : 'border-slate-200 dark:border-slate-800 hover:bg-slate-50 dark:hover:bg-slate-800/40'
                }`}
              >
                <div className="flex items-center gap-2 font-mono-num text-sm font-semibold text-slate-900 dark:text-slate-100">
                  <FileCode2 className="h-4 w-4 text-blue-600 dark:text-blue-400" />
                  {f.name}
                </div>
                <p className="mt-1 text-xs leading-relaxed text-slate-500 dark:text-slate-400">
                  {f.role}
                </p>
              </button>
            );
          })}
        </div>

        <div className="mt-5 rounded-lg border border-slate-200 dark:border-slate-800 bg-slate-50 dark:bg-[#0f131d] p-3.5 text-xs text-slate-600 dark:text-slate-400">
          <div className="flex items-center gap-1.5 font-semibold text-slate-900 dark:text-slate-200">
            <CheckCircle2 className="h-3.5 w-3.5 text-emerald-500" />
            Verified via py_compile &amp; verify_suite.py
          </div>
          <p className="mt-1 leading-relaxed">
            Place all modules in the same directory, execute <span className="font-mono-num">python verify_suite.py</span>, then launch <span className="font-mono-num">python chartpro995.py</span> (supports <span className="font-mono-num">--manual</span>, <span className="font-mono-num">--smoke</span>, and <span className="font-mono-num">--backtest</span>).
          </p>
        </div>
      </aside>

      {/* Code Viewer */}
      <div className="flex min-w-0 flex-1 flex-col">
        <div className="flex items-center justify-between border-b border-slate-200 dark:border-slate-800 bg-white dark:bg-[#131722] px-5 py-3">
          <div className="flex items-center gap-3">
            <span className="font-mono-num text-sm font-semibold text-slate-900 dark:text-slate-100">
              {selectedFile}
            </span>
            <span className="font-mono-num text-xs text-slate-500 dark:text-slate-400">
              {activeCode ? `${activeCode.split('\n').length.toLocaleString()} lines` : ''}
            </span>
          </div>
          <div className="flex items-center gap-2">
            <button
              type="button"
              onClick={handleCopy}
              className="inline-flex items-center gap-1.5 rounded-md border border-slate-200 dark:border-slate-700 bg-white dark:bg-[#1e222d] px-3 py-1.5 text-xs font-medium text-slate-700 dark:text-slate-200 hover:bg-slate-50 dark:hover:bg-slate-800"
            >
              {copied ? <Check className="h-3.5 w-3.5 text-emerald-500" /> : <Copy className="h-3.5 w-3.5" />}
              {copied ? 'Copied' : 'Copy'}
            </button>
            <button
              type="button"
              onClick={handleDownloadSelected}
              className="inline-flex items-center gap-1.5 rounded-md bg-blue-600 px-3 py-1.5 text-xs font-medium text-white hover:bg-blue-700"
            >
              <Download className="h-3.5 w-3.5" />
              Download .py
            </button>
            <button
              type="button"
              onClick={handleDownloadAll}
              className="inline-flex items-center gap-1.5 rounded-md border border-blue-600/40 bg-blue-600/10 px-3 py-1.5 text-xs font-medium text-blue-600 dark:text-blue-400 hover:bg-blue-600/20"
            >
              <Download className="h-3.5 w-3.5" />
              Download All (5)
            </button>
          </div>
        </div>
        <div className="min-h-0 flex-1 overflow-auto bg-[#0d1117] p-5">
          {loading ? (
            <div className="font-mono-num text-xs text-slate-400">Loading {selectedFile}...</div>
          ) : (
            <pre className="font-mono-num text-xs leading-relaxed text-slate-200">
              <code>{activeCode}</code>
            </pre>
          )}
        </div>
      </div>
    </div>
  );
};
