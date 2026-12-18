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
  {
    id: 'shtc-canonical-guardian',
    area: 'SHTC 100k+ Index Desync, Gap/Dropout Masking & Autonomous Backbone Defense',
    lineRef: 'chartpro995.py:5650, 5984 | signal_hit_timing.py | backbone_guardian.py',
    symptom: 'SHTC live_dry jumped to 100k+ vs TopCard Below, hits like 155.09x failed to reset or update stats cleanly, multi-hour feed outages bled into indicators/gaps, and Bets Vol dropouts skewed Volume MA.',
    rootCause:
      'update_shtc_residuals bootstrapped a 2,500-row local slice every 20s and then passed 103k global round_idx to observe_crash(), skipping intermediate rounds; reorder sorting kept stale round_idx; indicators lacked segment breaks.',
    resolution:
      'Enforced canonical global round_idx across TopCard, SHTC, and feed_reliability.py; added full JSONL archive hydration, immediate cache invalidation on hits, outage gap-censoring (>180s), Bets Vol dropout masking, purged walk-forward study tooling, 1u DP risk-of-ruin sizing, and autonomous BackboneGuardian CUSUM/KS/ACF posture control.',
  },
  {
    id: 'shtc-signal-assimilation',
    area: 'Intelligence-Pipeline SHTC Weighting, Right-Censoring & Walk-Forward Kill-Switch',
    lineRef: 'chartpro995.py:1735, 2618, 5827 | signal_hit_timing.py | backbone_guardian.py',
    symptom: 'SHTC existed solely as a passive shadow UI table while AGMEngine.select_secondary_panel_cashout scored targets with an uncalibrated fixed 0.30 overdelay heuristic and BackboneGuardian only froze on STAND-DOWN.',
    rootCause:
      'AGMEngine never consumed SHTC causal features (shrunk gap_z, right-censored survival percentile, regime_drift_z, cascade compression, small-n reliability_weight) or Guardian CAUTIOUS/DEFENSIVE scaling inside target ranking/sizing; Guardian lacked Schmitt-trigger boundary hysteresis.',
    resolution:
      'Implemented CausalSignalCalibrator with BH-FDR & OOS EV Kill-Switch, right-censored empirical survival percentiles, Schmitt hysteresis/dwell damping in BackboneGuardian, SHTC/Guardian assimilation in AGMEngine, enriched SHTC table columns (gap_z, pct%, drift), and --ablation walk-forward benchmarking.',
  },
  {
    id: 'config-wave-precedence',
    area: 'Hierarchical Config Contract, Legacy YAML Conflicts & Wave/Sub-2x Modeling',
    lineRef: 'cockpit_config.py | chartpro995.py:947, 2538 | backbone_guardian.py:1508',
    symptom: 'AGMEngine opened config_enhanced.yaml inline on hot-path ticks and clobbered loaded overload/cooldown settings; 103k+ whole-archive averages washed out active sub-2x grind cycles and spike waves.',
    rootCause:
      'No 3-tier precedence contract separated immutable invariants, slow winsorized baselines, and wave/session-adaptive dynamic parameters; flat averages mixed single-wave outliers with active waves.',
    resolution:
      'Engineered cockpit_config.py (ImmutableInvariants -> AnchoredReferenceBands -> WaveSessionTracker + LiveDynamicConfig), cached conflict-audited YAML loading, dual-timescale winsorized baselines, anti-whipsaw hysteresis, and --config-ablation validation.',
  },
  {
    id: 'triangle-100x-shadow',
    area: 'Right-Triangle >=100x Geometry, Scale-Invariant Chart Points & Panel 2 Shadow Mode',
    lineRef: 'triangle_100x_research.py | backbone_guardian.py | chartpro995.py:1813, 2301',
    symptom: 'Visual ascent triangles across Log/Linear charts risked aspect-ratio bias and hindsight anchoring; Panel 2 lacked a causal shadow scorer to safely test ambitious 2x–100x targets without bypassing risk gates.',
    rootCause:
      'No canonical normalization separated visual pixel distortion from true Δx/Δy slope math, and no OOS-tracked Shadow Mode isolated ambitious ascent triggers from live bankroll exposure under SUB2X_GRIND or Kill-Switch locks.',
    resolution:
      'Created triangle_100x_research.py (scale-invariant Δx̃/Δỹ math, H* & archetype frequency tables, JSON/HTML visual overlays, purged WF + BH-FDR) and wired TriangleShadowScorer into backbone_guardian.py & chartpro995.py.',
  },
  {
    id: 'deep-cold-loss-free-protection',
    area: 'Deep-Cold Ceiling Breaks (m >= 12), Loss-Free Recovery & Principal/24h Shielding',
    lineRef: 'cockpit_config.py | backbone_guardian.py | chartpro995.py | deep_cold_forensics.py',
    symptom: 'T=4/M=12 broke on 16->17+ cold runs, Overload Gate stalled in pooled class 8, winning deep steps settled in net loss under ChaosStepAdv dampening + gross Vault splits, and realized profits re-scaled future stakes.',
    rootCause:
      'Soft-double dampeners (<1.0x) and pre-surplus Vault/P2 skims dropped winning step recovery below cumulative sequence drawdown; tripling/auto_scale re-exposed profits; T=4+M=12 capped survival at 16 cold rounds.',
    resolution:
      'Enforced loss-free step recovery (net >= +target_profit), pure-surplus Vault/P2 splitting, disable_profit_stake_rescaling lock, Break-Even Principal Shield, Rolling 24h 75% Profit-Retention Cap, prioritized M=16 + capital-gated 17/18, DeepColdRadar, and deep_cold_forensics.py.',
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
      'Run verify_suite.py to validate SHTC canonical round_idx parity, outage gap censoring, BackboneGuardian CUSUM/KS defense, DrawingStore persistence, and HistoryChunkIndex paging.',
      'Run TypeScript verification suite validating Wilder RSI/MACD warm-up, 2D cursor-anchored zoom invariants, and 65,000-round buffer rollover.',
    ],
  },
];

const PYTHON_FILES = [
  {
    name: 'chartpro995.py',
    role: 'Upgraded Dash application integrating startup splash & badge, non-glare Dark/Light themes, view dropdown, canonical SHTC/TopCard parity, BackboneGuardian posture control, lazy chunks, MACD, Wilder RSI, directional volume, and drawings',
  },
  {
    name: 'signal_hit_timing.py',
    role: 'Canonical Signal-Hit Timing Calibrator (SHTC) with unified round_idx tracking, instant cache invalidation on hits, outage gap censoring (>180s), and full-archive JSONL hydration',
  },
  {
    name: 'backbone_guardian.py',
    role: 'Phase 2 Empirical Archive Analyzer (purged walk-forward + BH FDR + LCB), closed-form/DP 1u Risk-of-Ruin campaign sizing for 50x/100x, and autonomous CUSUM/KS/ACF BackboneGuardian',
  },
  {
    name: 'feed_reliability.py',
    role: 'Background daemon JSONL tailer, 1,000-line byte-offset chunk index, 50k ring buffer, dedup/reorder with monotonic round_idx normalization, gap/dropout flags, exponential backoff + jitter',
  },
  {
    name: 'chart_indicators.py',
    role: 'Wilder RSI, MACD, Bollinger Bands with feed-outage segment isolation, Min-Max spike-preserving decimation, and dropout-safe directional volume coloring',
  },
  {
    name: 'drawing_tools.py',
    role: 'Thread-safe JSON DrawingStore for trend lines, horizontal S/R levels, S/R zones, and Plotly relayout edit synchronization',
  },
  {
    name: 'cockpit_config.py',
    role: '3-tier config precedence contract (ImmutableInvariants -> AnchoredReferenceBands -> LiveDynamicConfig), mtime-cached config_enhanced.yaml conflict resolver, winsorized baselines, and Wave/Session/Sub-2x Cycle tracker',
  },
  {
    name: 'triangle_100x_research.py',
    role: 'Leak-free right-triangle >=100x research engine: scale-invariant Adjacent/Opposite/Hypotenuse geometry, H* & archetype frequency tables, chart-point JSON/HTML overlays, and purged WF + BH-FDR Panel 2 upgrade audit',
  },
  {
    name: 'deep_cold_forensics.py',
    role: 'Causal m>=12 deep-cold ceiling forensics, geometric tail probability bounds, terminal-log parser, and Before vs. After capital-protection walk-forward stress simulator',
  },
  {
    name: 'verify_suite.py',
    role: 'Automated Python verification suite covering AST layout IDs, config precedence/wave modeling, deep-cold M=16/17/18 & loss-free recovery, Principal Shield, 24h retention, SHTC parity, and BackboneGuardian',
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
              Download All ({PYTHON_FILES.length})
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
