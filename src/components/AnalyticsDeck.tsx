import React, { useMemo, useState } from 'react';
import {
  Activity,
  BarChart3,
  Brain,
  ChevronDown,
  FlaskConical,
  Gauge,
  Layers,
  Scale,
  Timer,
} from 'lucide-react';
import { COCKPIT_BADGE_SRC } from './SplashScreen';
import { RoundTick } from '../types/chart';
import {
  BacktestSweepRow,
  COUNTER_THRESHOLDS,
  DistPreset,
  DistScope,
  FrequencyGapColumn,
  NroPoint,
  computeAdvisorAnalysis,
  computeAgmAndNro,
  computeBinaryAndFrequency,
  computeDistributionAnalysis,
  computeShtcTable,
  computeStreakCounterCards,
  computeStreakStats,
  runParameterSweepBacktest,
} from '../engine/analytics';

export type AnalyticsViewKey = 'all' | 'counters' | 'stats' | 'advisor' | 'agm' | 'dist';

const LS_ANALYTICS_VIEW = 'aviator_chartpro_analytics_view_v1';

const VIEW_OPTIONS: { id: AnalyticsViewKey; label: string; short: string }[] = [
  { id: 'all', label: 'All / Overview (Every Table & Metric Panel)', short: 'All Overview' },
  { id: 'counters', label: 'Streak Counters (≥1.5x–≥500x) & SHTC Residuals', short: 'Counters & SHTC' },
  { id: 'stats', label: 'Streak Stats, Binary Sequence & Pre/Post Gaps', short: 'Stats & Pre/Post' },
  { id: 'advisor', label: 'Markov Transition Matrices & Gravity Advisor', short: 'Markov Advisor' },
  { id: 'agm', label: 'AGM Engine, Neural Regime Optimizer & Backtest', short: 'AGM & NRO' },
  { id: 'dist', label: 'Crash Multiplier Distribution & Renewal Gaps', short: 'Distribution' },
];

interface AnalyticsDeckProps {
  rows: RoundTick[];
  dark: boolean;
}

function formatRatioBadge(ratio: number, isInf: boolean) {
  if (isInf) {
    return <span className="text-slate-400 dark:text-slate-500">—</span>;
  }
  if (ratio >= 3.0) {
    return (
      <span className="inline-block rounded bg-red-500/15 px-1.5 py-0.5 font-semibold text-red-600 dark:text-red-400">
        {ratio.toFixed(2)}x
      </span>
    );
  }
  if (ratio >= 1.5) {
    return (
      <span className="inline-block rounded bg-amber-500/15 px-1.5 py-0.5 font-semibold text-amber-700 dark:text-amber-300">
        {ratio.toFixed(2)}x
      </span>
    );
  }
  if (ratio <= 0.5) {
    return <span className="font-medium text-emerald-600 dark:text-emerald-400">{ratio.toFixed(2)}x</span>;
  }
  return <span className="text-slate-700 dark:text-slate-300">{ratio.toFixed(2)}x</span>;
}

function formatTheoryGap(g: number): string {
  if (!Number.isFinite(g)) return '—';
  if (g > 100000) return g.toExponential(1);
  return g.toFixed(1);
}

const FrequencyGapTable: React.FC<{
  title: string;
  liveLabel: string;
  columns: FrequencyGapColumn[];
}> = ({ title, liveLabel, columns }) => {
  return (
    <div className="space-y-2">
      <div className="flex items-center justify-between">
        <h4 className="text-xs font-bold uppercase tracking-wider text-slate-700 dark:text-slate-300">
          {title}
        </h4>
        <span className="text-[11px] text-slate-500 dark:text-slate-400">
          Highlighted ratios: ≥1.5x Elevated · ≥3.0x Overdue
        </span>
      </div>
      <div className="overflow-x-auto rounded-md border border-slate-200 dark:border-[#2a2e39]">
        <table className="w-full border-collapse text-xs">
          <thead>
            <tr className="border-b border-slate-200 bg-slate-50 dark:border-[#2a2e39] dark:bg-[#181c28]">
              <th className="sticky left-0 z-10 min-w-[168px] border-r border-slate-200 bg-slate-50 px-3 py-2 text-left font-semibold text-slate-700 dark:border-[#2a2e39] dark:bg-[#181c28] dark:text-slate-200">
                Class (streak length)
              </th>
              {columns.map((c) => (
                <th
                  key={c.cls}
                  className="font-mono-num min-w-[64px] px-3 py-2 text-center font-semibold text-slate-700 dark:text-slate-200"
                >
                  {c.cls}
                </th>
              ))}
            </tr>
          </thead>
          <tbody className="divide-y divide-slate-200 font-mono-num dark:divide-[#2a2e39]">
            <tr>
              <td className="sticky left-0 z-10 border-r border-slate-200 bg-white px-3 py-1.5 font-sans font-semibold text-slate-700 dark:border-[#2a2e39] dark:bg-[#131722] dark:text-slate-300">
                Frequency
              </td>
              {columns.map((c) => (
                <td
                  key={c.cls}
                  className="px-3 py-1.5 text-center font-bold text-blue-600 dark:text-blue-400"
                >
                  {c.freq}
                </td>
              ))}
            </tr>
            <tr>
              <td className="sticky left-0 z-10 border-r border-slate-200 bg-white px-3 py-1.5 font-sans text-slate-600 dark:border-[#2a2e39] dark:bg-[#131722] dark:text-slate-400">
                Avg rounds between
              </td>
              {columns.map((c) => (
                <td key={c.cls} className="px-3 py-1.5 text-center">
                  {c.avg !== null ? c.avg.toFixed(1) : '—'}
                </td>
              ))}
            </tr>
            <tr>
              <td className="sticky left-0 z-10 border-r border-slate-200 bg-white px-3 py-1.5 font-sans text-slate-600 dark:border-[#2a2e39] dark:bg-[#131722] dark:text-slate-400">
                Max rounds between
              </td>
              {columns.map((c) => (
                <td key={c.cls} className="px-3 py-1.5 text-center">
                  {c.max !== null ? c.max : '—'}
                </td>
              ))}
            </tr>
            <tr>
              <td className="sticky left-0 z-10 border-r border-slate-200 bg-white px-3 py-1.5 font-sans text-slate-600 dark:border-[#2a2e39] dark:bg-[#131722] dark:text-slate-400">
                Min rounds between
              </td>
              {columns.map((c) => (
                <td key={c.cls} className="px-3 py-1.5 text-center">
                  {c.min !== null ? c.min : '—'}
                </td>
              ))}
            </tr>
            <tr>
              <td className="sticky left-0 z-10 border-r border-slate-200 bg-white px-3 py-1.5 font-sans text-slate-600 dark:border-[#2a2e39] dark:bg-[#131722] dark:text-slate-400">
                Mode rounds between
              </td>
              {columns.map((c) => (
                <td key={c.cls} className="px-3 py-1.5 text-center">
                  {c.mode !== null ? c.mode : '—'}
                </td>
              ))}
            </tr>
            <tr>
              <td className="sticky left-0 z-10 border-r border-slate-200 bg-white px-3 py-1.5 font-sans text-slate-600 dark:border-[#2a2e39] dark:bg-[#131722] dark:text-slate-400">
                Median rounds between
              </td>
              {columns.map((c) => (
                <td key={c.cls} className="px-3 py-1.5 text-center">
                  {c.median !== null ? c.median.toFixed(1) : '—'}
                </td>
              ))}
            </tr>
            <tr>
              <td className="sticky left-0 z-10 border-r border-slate-200 bg-white px-3 py-1.5 font-sans italic text-slate-500 dark:border-[#2a2e39] dark:bg-[#131722] dark:text-slate-400">
                Theoretical E[gap]
              </td>
              {columns.map((c) => (
                <td
                  key={c.cls}
                  className="px-3 py-1.5 text-center italic text-slate-500 dark:text-slate-400"
                >
                  {formatTheoryGap(c.theoryEgap)}
                </td>
              ))}
            </tr>
            <tr>
              <td className="sticky left-0 z-10 border-r border-slate-200 bg-white px-3 py-1.5 font-sans font-semibold text-slate-700 dark:border-[#2a2e39] dark:bg-[#131722] dark:text-slate-200">
                {liveLabel}
              </td>
              {columns.map((c) => (
                <td
                  key={c.cls}
                  className="px-3 py-1.5 text-center font-bold text-blue-600 dark:text-blue-400"
                >
                  {c.liveStreak}
                </td>
              ))}
            </tr>
            <tr>
              <td className="sticky left-0 z-10 border-r border-slate-200 bg-slate-50/70 px-3 py-1.5 font-sans font-semibold text-slate-700 dark:border-[#2a2e39] dark:bg-[#181c28] dark:text-slate-200">
                Live / Expected Ratio
              </td>
              {columns.map((c) => (
                <td key={c.cls} className="px-3 py-1.5 text-center">
                  {formatRatioBadge(c.ratio, !Number.isFinite(c.theoryEgap))}
                </td>
              ))}
            </tr>
          </tbody>
        </table>
      </div>
    </div>
  );
};

const NroDualSvgCharts: React.FC<{ series: NroPoint[]; dark: boolean }> = ({ series, dark }) => {
  const w = 520;
  const h = 210;
  const padL = 42;
  const padR = 14;
  const padT = 16;
  const padB = 28;
  const pw = w - padL - padR;
  const ph = h - padT - padB;

  const sampled = useMemo(() => {
    if (series.length <= 240) return series;
    const step = Math.ceil(series.length / 240);
    return series.filter((_, i) => i % step === 0 || i === series.length - 1);
  }, [series]);

  if (sampled.length < 2) {
    return (
      <div className="py-10 text-center text-xs text-slate-500">
        Awaiting sufficient rounds for NRO neural convergence plots...
      </div>
    );
  }

  let dispMin = Infinity;
  let dispMax = -Infinity;
  let errMax = 0.5;
  for (const pt of sampled) {
    dispMin = Math.min(dispMin, pt.actual, pt.predicted);
    dispMax = Math.max(dispMax, pt.actual, pt.predicted);
    errMax = Math.max(errMax, pt.absErr, pt.mae30);
  }
  const dPad = Math.max(0.4, (dispMax - dispMin) * 0.12);
  dispMin -= dPad;
  dispMax += dPad;

  const toX = (idx: number) => padL + (idx / Math.max(1, sampled.length - 1)) * pw;
  const toDispY = (v: number) =>
    padT + ph * (1 - (v - dispMin) / Math.max(1e-6, dispMax - dispMin));
  const toErrY = (v: number) => padT + ph * (1 - v / Math.max(0.2, errMax * 1.1));

  const predPath = sampled
    .map((pt, i) => `${i === 0 ? 'M' : 'L'} ${toX(i).toFixed(1)} ${toDispY(pt.predicted).toFixed(1)}`)
    .join(' ');
  const maePath = sampled
    .map((pt, i) => `${i === 0 ? 'M' : 'L'} ${toX(i).toFixed(1)} ${toErrY(pt.mae30).toFixed(1)}`)
    .join(' ');

  const gridStroke = dark ? '#262b38' : '#e2e8f0';
  const axisText = dark ? '#94a3b8' : '#64748b';

  return (
    <div className="grid grid-cols-1 gap-4 lg:grid-cols-2">
      {/* Left: Regime Transitions */}
      <div className="rounded-lg border border-slate-200 bg-white p-4 dark:border-[#2a2e39] dark:bg-[#131722]">
        <div className="mb-2 flex items-center justify-between text-xs">
          <span className="font-bold text-slate-800 dark:text-slate-100">
            Regime Transitions (Predicted vs Actual Disparity)
          </span>
          <div className="flex items-center gap-3 text-[11px]">
            <span className="inline-flex items-center gap-1 text-slate-500">
              <span className="h-2 w-2 rounded-full bg-slate-400" /> Actual
            </span>
            <span className="inline-flex items-center gap-1 text-blue-600 dark:text-blue-400">
              <span className="h-0.5 w-3 bg-blue-500" /> Predicted
            </span>
          </div>
        </div>
        <svg viewBox={`0 0 ${w} ${h}`} className="w-full">
          {[0, 0.25, 0.5, 0.75, 1].map((f) => {
            const y = padT + ph * f;
            const val = dispMax - f * (dispMax - dispMin);
            return (
              <g key={f}>
                <line x1={padL} y1={y} x2={w - padR} y2={y} stroke={gridStroke} strokeWidth={1} />
                <text x={padL - 6} y={y + 3} textAnchor="end" fontSize={10} fill={axisText}>
                  {val.toFixed(1)}
                </text>
              </g>
            );
          })}
          {sampled.map((pt, i) => (
            <circle
              key={pt.round}
              cx={toX(i)}
              cy={toDispY(pt.actual)}
              r={1.9}
              fill={dark ? '#94a3b8' : '#64748b'}
              opacity={0.55}
            />
          ))}
          <path d={predPath} fill="none" stroke="#2962ff" strokeWidth={1.7} />
          <text x={padL + pw / 2} y={h - 6} textAnchor="middle" fontSize={10} fill={axisText}>
            Round Window ({sampled[0].round} → {sampled[sampled.length - 1].round})
          </text>
        </svg>
      </div>

      {/* Right: MAE Convergence */}
      <div className="rounded-lg border border-slate-200 bg-white p-4 dark:border-[#2a2e39] dark:bg-[#131722]">
        <div className="mb-2 flex items-center justify-between text-xs">
          <span className="font-bold text-slate-800 dark:text-slate-100">
            Neural Mean Absolute Error (MAE) Convergence
          </span>
          <div className="flex items-center gap-3 text-[11px]">
            <span className="inline-flex items-center gap-1 text-rose-500">
              <span className="h-2 w-2 rounded-full bg-rose-400" /> Abs Error
            </span>
            <span className="inline-flex items-center gap-1 text-emerald-600 dark:text-emerald-400">
              <span className="h-0.5 w-3 bg-emerald-500" /> 30-Round MAE
            </span>
          </div>
        </div>
        <svg viewBox={`0 0 ${w} ${h}`} className="w-full">
          {[0, 0.25, 0.5, 0.75, 1].map((f) => {
            const y = padT + ph * f;
            const val = errMax * 1.1 * (1 - f);
            return (
              <g key={f}>
                <line x1={padL} y1={y} x2={w - padR} y2={y} stroke={gridStroke} strokeWidth={1} />
                <text x={padL - 6} y={y + 3} textAnchor="end" fontSize={10} fill={axisText}>
                  {val.toFixed(1)}
                </text>
              </g>
            );
          })}
          {sampled.map((pt, i) => (
            <circle
              key={pt.round}
              cx={toX(i)}
              cy={toErrY(pt.absErr)}
              r={1.9}
              fill="#f43f5e"
              opacity={0.45}
            />
          ))}
          <path d={maePath} fill="none" stroke="#089981" strokeWidth={2} />
          <text x={padL + pw / 2} y={h - 6} textAnchor="middle" fontSize={10} fill={axisText}>
            Round Window ({sampled[0].round} → {sampled[sampled.length - 1].round})
          </text>
        </svg>
      </div>
    </div>
  );
};

export const AnalyticsDeck: React.FC<AnalyticsDeckProps> = ({ rows, dark }) => {
  const [selectedView, setSelectedView] = useState<AnalyticsViewKey>(() => {
    try {
      const saved = localStorage.getItem(LS_ANALYTICS_VIEW) as AnalyticsViewKey | null;
      if (saved && VIEW_OPTIONS.some((v) => v.id === saved)) return saved;
    } catch {
      // ignore
    }
    return 'all';
  });

  const handleSelectView = (view: AnalyticsViewKey) => {
    setSelectedView(view);
    try {
      localStorage.setItem(LS_ANALYTICS_VIEW, view);
    } catch {
      // ignore
    }
  };

  // Interactive section controls
  const [statsThreshold, setStatsThreshold] = useState<number>(10.0);
  const [binaryThreshold, setBinaryThreshold] = useState<number>(2.0);
  const [advisorThreshold, setAdvisorThreshold] = useState<number>(2.0);
  const [advisorStrategy, setAdvisorStrategy] = useState<'conservative' | 'aggressive'>('conservative');
  const [agmMode, setAgmMode] = useState<'auto' | 'observe'>('auto');
  const [sweepRows, setSweepRows] = useState<BacktestSweepRow[] | null>(null);

  const [distPreset, setDistPreset] = useState<DistPreset>('standard');
  const [customBinsStr, setCustomBinsStr] = useState<string>(
    '1.0, 1.15, 1.3, 1.5, 2.0, 3.0, 5.0, 10.0, 30.0'
  );
  const [distScope, setDistScope] = useState<DistScope>('all');
  const [distScale, setDistScale] = useState<'linear' | 'log'>('linear');

  const showSection = (id: Exclude<AnalyticsViewKey, 'all'>) =>
    selectedView === 'all' || selectedView === id;

  // Derived computations
  const counterCards = useMemo(() => computeStreakCounterCards(rows), [rows]);
  const shtcRows = useMemo(() => computeShtcTable(rows), [rows]);
  const streakStats = useMemo(
    () => (showSection('stats') ? computeStreakStats(rows, statsThreshold) : null),
    [rows, statsThreshold, selectedView]
  );
  const binaryFreq = useMemo(
    () => (showSection('stats') ? computeBinaryAndFrequency(rows, binaryThreshold) : null),
    [rows, binaryThreshold, selectedView]
  );
  const advisorData = useMemo(
    () =>
      showSection('advisor')
        ? computeAdvisorAnalysis(rows, advisorThreshold, advisorStrategy)
        : null,
    [rows, advisorThreshold, advisorStrategy, selectedView]
  );
  const agmNro = useMemo(
    () => (showSection('agm') ? computeAgmAndNro(rows) : null),
    [rows, selectedView]
  );
  const distData = useMemo(
    () =>
      showSection('dist')
        ? computeDistributionAnalysis(rows, distPreset, customBinsStr, distScope)
        : null,
    [rows, distPreset, customBinsStr, distScope, selectedView]
  );

  const latestRound = rows[rows.length - 1];
  const last15 = useMemo(() => rows.slice(Math.max(0, rows.length - 15)), [rows]);

  return (
    <div className="h-full overflow-y-auto bg-[#f4f6f9] text-[#162032] dark:bg-[#121620] dark:text-[#e4e9f2]">
      {/* ======================== STICKY DROPDOWN VIEW BAR ======================== */}
      <div className="sticky top-0 z-30 border-b border-[#d5dde8] bg-[#fbfcfd]/95 px-4 py-2.5 backdrop-blur dark:border-[#2d364a] dark:bg-[#181e2c]/95">
        <div className="mx-auto flex max-w-[1440px] flex-wrap items-center justify-between gap-3">
          {/* Left: View Dropdown + Primary Badge Anchor */}
          <div className="flex flex-wrap items-center gap-2.5">
            <img
              src={COCKPIT_BADGE_SRC}
              alt="Cockpit Analytics Badge"
              className="h-6 w-6 rounded-full border border-amber-500/35 bg-[#0e131e] object-contain"
            />
            <div className="flex items-center gap-1.5 text-xs font-bold uppercase tracking-wider text-[#526075] dark:text-[#9aa7bd]">
              <Layers className="h-3.5 w-3.5 text-blue-600 dark:text-blue-400" />
              <span>Analytics View</span>
            </div>
            <div className="relative">
              <select
                value={selectedView}
                onChange={(e) => handleSelectView(e.target.value as AnalyticsViewKey)}
                aria-label="Analytics view selector"
                className="appearance-none rounded-md border border-[#d5dde8] bg-[#fbfcfd] py-1.5 pl-3 pr-8 text-xs font-semibold text-[#162032] shadow-sm transition hover:border-blue-500 focus:border-blue-500 focus:outline-none dark:border-[#2d364a] dark:bg-[#202738] dark:text-[#e4e9f2]"
              >
                {VIEW_OPTIONS.map((v) => (
                  <option key={v.id} value={v.id}>
                    {v.label}
                  </option>
                ))}
              </select>
              <ChevronDown className="pointer-events-none absolute right-2.5 top-2 h-3.5 w-3.5 text-slate-500" />
            </div>

            {/* Quick-jump compact segmented strip */}
            <div className="hidden items-center gap-1 rounded-md border border-slate-200 bg-slate-100/70 p-0.5 xl:flex dark:border-[#2a2e39] dark:bg-[#0f131d]">
              {VIEW_OPTIONS.map((v) => {
                const active = selectedView === v.id;
                return (
                  <button
                    key={v.id}
                    type="button"
                    onClick={() => handleSelectView(v.id)}
                    className={`rounded px-2 py-1 text-[11px] font-semibold transition ${
                      active
                        ? 'bg-blue-600 text-white'
                        : 'text-slate-600 hover:text-slate-900 dark:text-slate-400 dark:hover:text-slate-100'
                    }`}
                  >
                    {v.short}
                  </button>
                );
              })}
            </div>
          </div>

          {/* Right: Live Session Ribbon + Last 15 Crashes */}
          <div className="flex flex-wrap items-center gap-3 text-xs">
            <span className="font-mono-num text-slate-600 dark:text-slate-300">
              <strong className="text-slate-900 dark:text-white">{rows.length.toLocaleString()}</strong> rounds
              {latestRound ? ` · Latest ${latestRound.crash.toFixed(2)}x` : ''}
            </span>
            <div className="hidden items-center gap-1.5 font-mono-num text-[11px] sm:flex">
              {last15.map((r) => (
                <span
                  key={r.roundIdx}
                  className={`font-semibold ${
                    r.crash >= 10
                      ? 'text-blue-600 dark:text-blue-400'
                      : r.crash >= 2
                      ? 'text-emerald-600 dark:text-emerald-400'
                      : 'text-rose-600 dark:text-rose-400'
                  }`}
                >
                  {r.crash.toFixed(2)}x
                </span>
              ))}
            </div>
          </div>
        </div>
      </div>

      {/* ======================== SECTIONS ======================== */}
      <div className="mx-auto max-w-[1440px] space-y-6 p-4 md:p-6">
        {/* SECTION 1: Streak Counter Cards & SHTC Signal Timing Residuals */}
        {showSection('counters') && (
          <section className="space-y-5">
            {/* 10 Threshold Counter Cards */}
            <div className="grid grid-cols-2 gap-3 sm:grid-cols-3 lg:grid-cols-5">
              {counterCards.map((c) => {
                const overdue = c.belowStreak >= Math.max(3, c.threshold * 1.4);
                return (
                  <div
                    key={c.threshold}
                    className={`rounded-lg border p-3.5 transition ${
                      overdue
                        ? 'border-amber-500/40 bg-amber-500/5 dark:bg-amber-500/10'
                        : 'border-slate-200 bg-white dark:border-[#2a2e39] dark:bg-[#131722]'
                    }`}
                  >
                    <div className="flex items-center justify-between">
                      <span className="font-mono-num text-sm font-bold text-slate-900 dark:text-white">
                        ≥ {c.threshold}x
                      </span>
                      <span
                        className={`font-mono-num text-[11px] font-semibold ${
                          c.edgePct >= 0
                            ? 'text-emerald-600 dark:text-emerald-400'
                            : 'text-rose-600 dark:text-rose-400'
                        }`}
                      >
                        {c.edgePct >= 0 ? '+' : ''}
                        {c.edgePct.toFixed(2)}% edge
                      </span>
                    </div>
                    <div className="mt-2.5 flex items-baseline justify-between font-mono-num text-xs">
                      <span>
                        Below:{' '}
                        <strong
                          className={
                            c.belowStreak > 0
                              ? 'text-rose-600 dark:text-rose-400'
                              : 'text-slate-500 dark:text-slate-400'
                          }
                        >
                          {c.belowStreak}
                        </strong>
                      </span>
                      <span>
                        Above:{' '}
                        <strong
                          className={
                            c.aboveStreak > 0
                              ? 'text-emerald-600 dark:text-emerald-400'
                              : 'text-slate-500 dark:text-slate-400'
                          }
                        >
                          {c.aboveStreak}
                        </strong>
                      </span>
                    </div>
                    <div className="mt-1.5 flex items-center justify-between border-t border-slate-100 pt-1.5 font-mono-num text-[11px] text-slate-500 dark:border-[#2a2e39] dark:text-slate-400">
                      <span>Emp {c.hitRatePct.toFixed(2)}%</span>
                      <span>Th {c.theoryHitPct.toFixed(2)}%</span>
                    </div>
                  </div>
                );
              })}
            </div>

            {/* SHTC Residuals Table */}
            <div className="rounded-lg border border-slate-200 bg-white p-4 dark:border-[#2a2e39] dark:bg-[#131722]">
              <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
                <div className="flex items-center gap-2">
                  <Timer className="h-4 w-4 text-blue-600 dark:text-blue-400" />
                  <h3 className="text-sm font-bold text-slate-900 dark:text-white">
                    Signal Timing Residuals (SHTC)
                  </h3>
                </div>
                <span className="text-xs text-slate-500 dark:text-slate-400">
                  Inter-hit gap residuals over rolling tail window (up to 2,500 rounds)
                </span>
              </div>
              <div className="overflow-x-auto">
                <table className="w-full border-collapse text-xs">
                  <thead>
                    <tr className="border-b border-slate-200 bg-slate-50 text-[11px] font-semibold uppercase tracking-wider text-slate-500 dark:border-[#2a2e39] dark:bg-[#181c28] dark:text-slate-400">
                      <th className="px-3 py-2 text-left">T</th>
                      <th className="px-3 py-2 text-right">n</th>
                      <th className="px-3 py-2 text-right">mean</th>
                      <th className="px-3 py-2 text-right">med</th>
                      <th className="px-3 py-2 text-right">mode</th>
                      <th className="px-3 py-2 text-right">SD</th>
                      <th className="px-3 py-2 text-right">SE</th>
                      <th className="px-3 py-2 text-right">p10</th>
                      <th className="px-3 py-2 text-right">p90</th>
                      <th className="px-3 py-2 text-right">miss%</th>
                      <th className="px-3 py-2 text-right">live_dry</th>
                      <th className="px-3 py-2 text-right">Dry / Mean</th>
                      <th className="px-3 py-2 text-center">status</th>
                    </tr>
                  </thead>
                  <tbody className="divide-y divide-slate-200 font-mono-num dark:divide-[#2a2e39]">
                    {shtcRows.map((r) => (
                      <tr
                        key={r.T}
                        className={
                          r.T === 250
                            ? 'bg-purple-500/5 dark:bg-purple-500/10'
                            : 'hover:bg-slate-50/70 dark:hover:bg-[#181c28]/60'
                        }
                      >
                        <td className="px-3 py-2 font-bold text-slate-900 dark:text-white">{r.T}x</td>
                        <td className="px-3 py-2 text-right">{r.n}</td>
                        <td className="px-3 py-2 text-right">{r.mean.toFixed(1)}</td>
                        <td className="px-3 py-2 text-right">{r.median.toFixed(1)}</td>
                        <td className="px-3 py-2 text-right">{r.mode}</td>
                        <td className="px-3 py-2 text-right">{r.sd.toFixed(2)}</td>
                        <td className="px-3 py-2 text-right">{r.se.toFixed(2)}</td>
                        <td className="px-3 py-2 text-right">{Math.round(r.p10)}</td>
                        <td className="px-3 py-2 text-right">{Math.round(r.p90)}</td>
                        <td className="px-3 py-2 text-right">{r.missPct.toFixed(0)}%</td>
                        <td className="px-3 py-2 text-right font-bold text-blue-600 dark:text-blue-400">
                          {r.liveDry}
                        </td>
                        <td className="px-3 py-2 text-right">
                          {r.ratioToMean !== null ? formatRatioBadge(r.ratioToMean, false) : '—'}
                        </td>
                        <td className="px-3 py-2 text-center">
                          <span
                            className={`font-sans text-[11px] font-bold ${
                              r.status === 'RELIABLE'
                                ? 'text-emerald-600 dark:text-emerald-400'
                                : r.status === 'WARMUP'
                                ? 'text-amber-600 dark:text-amber-400'
                                : 'text-rose-600 dark:text-rose-400'
                            }`}
                          >
                            {r.status}
                          </span>
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
              <p className="mt-2.5 text-center text-[11px] text-slate-500 dark:text-slate-400">
                SHTC: n/mean/SD computed from inter-hit gaps in live crash feed. HOLD if live_dry ≪ mean−k·SD (reliable); ADVANCE if overdue + geometric tail pressure.
              </p>
            </div>
          </section>
        )}

        {/* SECTION 2: Streak Stats, Binary Sequence & Pre/Post Hit Frequency Tables */}
        {showSection('stats') && streakStats && binaryFreq && (
          <section className="grid grid-cols-1 gap-6 xl:grid-cols-12">
            {/* Left: Streak Stats */}
            <div className="rounded-lg border border-slate-200 bg-white p-4 xl:col-span-4 dark:border-[#2a2e39] dark:bg-[#131722]">
              <div className="mb-4 flex items-center justify-between">
                <div className="flex items-center gap-2">
                  <BarChart3 className="h-4 w-4 text-blue-600 dark:text-blue-400" />
                  <h3 className="text-sm font-bold text-slate-900 dark:text-white">Streak Stats</h3>
                </div>
                <label className="flex items-center gap-1.5 text-xs text-slate-500 dark:text-slate-400">
                  <span>Threshold</span>
                  <select
                    value={statsThreshold}
                    onChange={(e) => setStatsThreshold(Number(e.target.value))}
                    className="font-mono-num rounded border border-slate-200 bg-white px-2 py-1 text-xs font-semibold text-slate-900 dark:border-[#2a2e39] dark:bg-[#181c28] dark:text-slate-100"
                  >
                    {COUNTER_THRESHOLDS.map((t) => (
                      <option key={t} value={t}>
                        ≥ {t}x
                      </option>
                    ))}
                  </select>
                </label>
              </div>

              <div className="overflow-hidden rounded-md border border-slate-200 dark:border-[#2a2e39]">
                <table className="w-full border-collapse text-xs">
                  <thead>
                    <tr className="border-b border-slate-200 bg-slate-50 dark:border-[#2a2e39] dark:bg-[#181c28]">
                      <th className="px-3 py-2 text-left font-semibold text-slate-700 dark:text-slate-200">
                        Metric
                      </th>
                      <th className="px-3 py-2 text-right font-semibold text-slate-700 dark:text-slate-200">
                        Below {statsThreshold}x
                      </th>
                      <th className="px-3 py-2 text-right font-semibold text-slate-700 dark:text-slate-200">
                        At/Above {statsThreshold}x
                      </th>
                      <th className="px-3 py-2 text-right font-semibold text-slate-500 dark:text-slate-400">
                        Spread Δ
                      </th>
                    </tr>
                  </thead>
                  <tbody className="divide-y divide-slate-200 font-mono-num dark:divide-[#2a2e39]">
                    {(
                      [
                        ['Count', streakStats.below.count, streakStats.above.count, 0],
                        ['Mean', streakStats.below.mean, streakStats.above.mean, 2],
                        ['Median', streakStats.below.median, streakStats.above.median, 1],
                        ['Max', streakStats.below.max, streakStats.above.max, 0],
                        ['Min', streakStats.below.min, streakStats.above.min, 0],
                        ['Mode', streakStats.below.mode, streakStats.above.mode, 0],
                      ] as [string, number, number, number][]
                    ).map(([label, b, a, dec]) => {
                      const diff = b - a;
                      return (
                        <tr key={label}>
                          <td className="px-3 py-2 font-sans font-medium text-slate-700 dark:text-slate-300">
                            {label}
                          </td>
                          <td className="px-3 py-2 text-right">{b.toFixed(dec)}</td>
                          <td className="px-3 py-2 text-right">{a.toFixed(dec)}</td>
                          <td className="px-3 py-2 text-right text-slate-500 dark:text-slate-400">
                            {diff >= 0 ? '+' : ''}
                            {diff.toFixed(dec)}
                          </td>
                        </tr>
                      );
                    })}
                    <tr className="bg-blue-500/5 dark:bg-blue-500/10">
                      <td className="px-3 py-2 font-sans font-bold text-blue-600 dark:text-blue-400">
                        Avg Pre-Hit Streak
                      </td>
                      <td className="px-3 py-2 text-right font-bold text-blue-600 dark:text-blue-400">
                        {streakStats.avgPreHitStreak !== null
                          ? streakStats.avgPreHitStreak.toFixed(2)
                          : '—'}
                      </td>
                      <td className="px-3 py-2 text-right text-slate-600 dark:text-slate-300">
                        n={streakStats.preHitCount}
                      </td>
                      <td className="px-3 py-2 text-right text-[11px] text-slate-500 dark:text-slate-400">
                        Skew {streakStats.belowSkew >= 0 ? '+' : ''}
                        {streakStats.belowSkew.toFixed(1)}
                      </td>
                    </tr>
                  </tbody>
                </table>
              </div>
            </div>

            {/* Right: Binary Sequence & Pre/Post Hit Frequency Tables */}
            <div className="space-y-5 rounded-lg border border-slate-200 bg-white p-4 xl:col-span-8 dark:border-[#2a2e39] dark:bg-[#131722]">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <div className="flex items-center gap-2">
                  <Activity className="h-4 w-4 text-blue-600 dark:text-blue-400" />
                  <h3 className="text-sm font-bold text-slate-900 dark:text-white">
                    Binary Sequence & Pre/Post Hit Distributions
                  </h3>
                </div>
                <label className="flex items-center gap-1.5 text-xs text-slate-500 dark:text-slate-400">
                  <span>Binary threshold</span>
                  <select
                    value={binaryThreshold}
                    onChange={(e) => setBinaryThreshold(Number(e.target.value))}
                    className="font-mono-num rounded border border-slate-200 bg-white px-2 py-1 text-xs font-semibold text-slate-900 dark:border-[#2a2e39] dark:bg-[#181c28] dark:text-slate-100"
                  >
                    {COUNTER_THRESHOLDS.map((t) => (
                      <option key={t} value={t}>
                        ≥ {t}x
                      </option>
                    ))}
                  </select>
                </label>
              </div>

              {/* Last 50 binary ribbon */}
              <div>
                <div className="mb-1.5 text-center text-xs font-semibold text-slate-600 dark:text-slate-400">
                  Last {binaryFreq.last50.length} rounds (≥ {binaryThreshold}x)
                </div>
                <div className="flex flex-wrap justify-center gap-1 rounded-md border border-slate-200 bg-slate-50/70 px-3 py-2 font-mono-num text-sm font-extrabold dark:border-[#2a2e39] dark:bg-[#0f131d]">
                  {binaryFreq.last50.map((b, i) => (
                    <span
                      key={i}
                      className={
                        b === 1
                          ? 'text-emerald-600 dark:text-emerald-400'
                          : 'text-rose-600 dark:text-rose-400'
                      }
                    >
                      {b}
                    </span>
                  ))}
                </div>
              </div>

              <FrequencyGapTable
                title={`Pre-Hit (Miss) Streak Distribution (Below ${binaryThreshold}x)`}
                liveLabel="Live zero streak"
                columns={binaryFreq.preHitColumns}
              />

              <FrequencyGapTable
                title={`Post-Hit (Hit) Streak Distribution (At/Above ${binaryThreshold}x)`}
                liveLabel="Live hit streak"
                columns={binaryFreq.postHitColumns}
              />
            </div>
          </section>
        )}

        {/* SECTION 3: Streak Transition & Entry Advisor */}
        {showSection('advisor') && advisorData && (
          <section className="space-y-4 rounded-lg border border-slate-200 bg-white p-5 dark:border-[#2a2e39] dark:bg-[#131722]">
            <div className="flex flex-wrap items-center justify-between gap-3 border-b border-slate-200 pb-3 dark:border-[#2a2e39]">
              <div className="flex items-center gap-2">
                <Scale className="h-4 w-4 text-blue-600 dark:text-blue-400" />
                <h3 className="text-sm font-bold text-slate-900 dark:text-white">
                  Streak Transition & Entry Advisor
                </h3>
              </div>
              <div className="flex flex-wrap items-center gap-3 text-xs">
                <label className="flex items-center gap-1.5">
                  <span className="text-slate-500 dark:text-slate-400">Threshold</span>
                  <select
                    value={advisorThreshold}
                    onChange={(e) => setAdvisorThreshold(Number(e.target.value))}
                    className="font-mono-num rounded border border-slate-200 bg-white px-2 py-1 font-semibold dark:border-[#2a2e39] dark:bg-[#181c28]"
                  >
                    {COUNTER_THRESHOLDS.map((t) => (
                      <option key={t} value={t}>
                        ≥ {t}x
                      </option>
                    ))}
                  </select>
                </label>
                <label className="flex items-center gap-1.5">
                  <span className="text-slate-500 dark:text-slate-400">Strategy</span>
                  <select
                    value={advisorStrategy}
                    onChange={(e) =>
                      setAdvisorStrategy(e.target.value as 'conservative' | 'aggressive')
                    }
                    className="rounded border border-slate-200 bg-white px-2 py-1 font-semibold dark:border-[#2a2e39] dark:bg-[#181c28]"
                  >
                    <option value="conservative">Conservative (shorter next)</option>
                    <option value="aggressive">Aggressive (immediate hit)</option>
                  </select>
                </label>
              </div>
            </div>

            {/* Advisor Headline & Physics Cards */}
            <div className="flex flex-wrap items-center justify-between gap-3 rounded-md border border-slate-200 bg-slate-50/70 px-4 py-2.5 text-sm dark:border-[#2a2e39] dark:bg-[#181c28]">
              <div>
                Current streak size:{' '}
                <strong className="font-mono-num text-blue-600 dark:text-blue-400">
                  {advisorData.currentStreak}{' '}
                  {advisorData.currentType === 'hit' ? 'Hits' : 'Misses'}
                </strong>
              </div>
              <div>
                Markov Advisor:{' '}
                <strong
                  className={
                    advisorData.adviceAction === 'BET'
                      ? 'text-emerald-600 dark:text-emerald-400'
                      : 'text-amber-600 dark:text-amber-400'
                  }
                >
                  {advisorData.adviceText}
                </strong>
              </div>
            </div>

            <div className="grid grid-cols-1 gap-4 md:grid-cols-2">
              <div className="rounded-md border border-slate-200 p-4 text-center dark:border-[#2a2e39]">
                <div className="text-xs font-bold uppercase tracking-wider text-slate-500 dark:text-slate-400">
                  Gravitational Flow Analyzer
                </div>
                <div className="mt-1.5 text-sm font-bold text-slate-900 dark:text-white">
                  System Phase: <span className="text-amber-600 dark:text-amber-400">{advisorData.gravityPhase}</span>
                </div>
                <div className="mt-1 font-mono-num text-sm">
                  Elastic Tension (U):{' '}
                  <strong className="text-blue-600 dark:text-blue-400">
                    {advisorData.elasticTensionPct.toFixed(1)}%
                  </strong>
                </div>
                <div className="mt-1 text-xs italic text-slate-500 dark:text-slate-400">
                  {advisorData.gravitySubtext}
                </div>
              </div>

              <div className="rounded-md border border-slate-200 p-4 text-center dark:border-[#2a2e39]">
                <div className="text-xs font-bold uppercase tracking-wider text-slate-500 dark:text-slate-400">
                  Plunge-to-Spike Correlation
                </div>
                <div className="mt-1.5 font-mono-num text-sm font-bold text-slate-900 dark:text-white">
                  Empirical Correlation (r):{' '}
                  <span
                    className={
                      Math.abs(advisorData.plungeSpikeCorr) < 0.15
                        ? 'text-emerald-600 dark:text-emerald-400'
                        : 'text-amber-600 dark:text-amber-400'
                    }
                  >
                    {advisorData.plungeSpikeCorr.toFixed(3)}{' '}
                    {Math.abs(advisorData.plungeSpikeCorr) < 0.15
                      ? '(Independent / Memoryless)'
                      : '(Coupled Regime)'}
                  </span>
                </div>
                <div className="mt-1 text-xs text-slate-500 dark:text-slate-400">
                  Measures whether deeper cold cycles alter subsequent hit streak lengths.
                </div>
              </div>
            </div>

            {/* Dual Markov Transition Matrices */}
            <div className="grid grid-cols-1 gap-4 xl:grid-cols-2">
              {[
                {
                  title: 'Cold-to-Hot (Zero → One) Streak Transition Matrix',
                  rowHeader: 'Cold Length',
                  data: advisorData.coldToHot,
                },
                {
                  title: 'Hot-to-Cold (One → Zero) Streak Transition Matrix',
                  rowHeader: 'Hot Length',
                  data: advisorData.hotToCold,
                },
              ].map((m) => (
                <div key={m.title} className="space-y-2">
                  <h4 className="text-center text-xs font-bold text-slate-700 dark:text-slate-200">
                    {m.title}
                  </h4>
                  <div className="overflow-x-auto rounded-md border border-slate-200 dark:border-[#2a2e39]">
                    <table className="w-full border-collapse text-xs">
                      <thead>
                        <tr className="border-b border-slate-200 bg-slate-50 dark:border-[#2a2e39] dark:bg-[#181c28]">
                          <th className="px-2.5 py-2 text-left font-semibold">{m.rowHeader}</th>
                          {[1, 2, 3, 4, 5, 6, 7, 8, 9].map((k) => (
                            <th key={k} className="font-mono-num px-2 py-2 text-center font-semibold">
                              → {k}
                            </th>
                          ))}
                        </tr>
                      </thead>
                      <tbody className="divide-y divide-slate-200 font-mono-num dark:divide-[#2a2e39]">
                        {m.data.map((row) => (
                          <tr key={row.length}>
                            <td className="px-2.5 py-1.5 font-bold text-slate-800 dark:text-slate-200">
                              {row.length}
                            </td>
                            {[1, 2, 3, 4, 5, 6, 7, 8, 9].map((k) => {
                              const p = row.probs[k] ?? 0;
                              const maxP = Math.max(...Object.values(row.probs));
                              const isDom = p > 0 && Math.abs(p - maxP) < 0.05;
                              return (
                                <td
                                  key={k}
                                  className={`px-2 py-1.5 text-center ${
                                    isDom
                                      ? 'font-bold text-blue-600 dark:text-blue-400'
                                      : p > 0
                                      ? 'text-slate-700 dark:text-slate-300'
                                      : 'text-slate-400 dark:text-slate-600'
                                  }`}
                                >
                                  {p.toFixed(1)}%
                                </td>
                              );
                            })}
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                </div>
              ))}
            </div>
          </section>
        )}

        {/* SECTION 4: AGM Prediction Engine, NRO Dashboard & Parameter Sweep Backtest */}
        {showSection('agm') && agmNro && (
          <section className="space-y-5">
            {/* AGM Prediction Engine */}
            <div className="rounded-lg border border-slate-200 bg-white p-5 dark:border-[#2a2e39] dark:bg-[#131722]">
              <div className="mb-4 flex flex-wrap items-center justify-between gap-3">
                <div className="flex items-center gap-2">
                  <Gauge className="h-4 w-4 text-blue-600 dark:text-blue-400" />
                  <h3 className="text-sm font-bold text-slate-900 dark:text-white">
                    AGM Prediction Engine
                  </h3>
                </div>
                <label className="flex items-center gap-2 text-xs">
                  <span className="text-slate-500 dark:text-slate-400">Engine mode</span>
                  <select
                    value={agmMode}
                    onChange={(e) => setAgmMode(e.target.value as 'auto' | 'observe')}
                    className="rounded border border-slate-200 bg-white px-2.5 py-1 font-semibold dark:border-[#2a2e39] dark:bg-[#181c28]"
                  >
                    <option value="auto">Auto (engine monitors + logs)</option>
                    <option value="observe">Observe only (no CSV write)</option>
                  </select>
                </label>
              </div>

              {/* Status Banner */}
              <div className="flex flex-wrap items-center justify-between gap-3 rounded-md border border-slate-200 bg-slate-50 px-4 py-2.5 text-xs dark:border-[#2a2e39] dark:bg-[#181c28]">
                <div>
                  Active Signal:{' '}
                  <strong
                    className={
                      agmNro.activeSignal === 'BET'
                        ? 'text-emerald-600 dark:text-emerald-400'
                        : 'text-amber-600 dark:text-amber-400'
                    }
                  >
                    {agmNro.activeSignal}
                  </strong>
                </div>
                <div>
                  System Regime:{' '}
                  <strong
                    className={
                      agmNro.chiSquareVerified
                        ? 'text-rose-600 dark:text-rose-400'
                        : 'text-emerald-600 dark:text-emerald-400'
                    }
                  >
                    {agmNro.systemRegime}
                  </strong>
                </div>
                <div className="font-mono-num">
                  Net Profit/Loss:{' '}
                  <strong
                    className={
                      agmNro.netProfitLoss >= 0
                        ? 'text-emerald-600 dark:text-emerald-400'
                        : 'text-rose-600 dark:text-rose-400'
                    }
                  >
                    {agmNro.netProfitLoss >= 0 ? '+' : ''}
                    {agmNro.netProfitLoss.toFixed(2)} units
                  </strong>{' '}
                  <span className="text-slate-500 dark:text-slate-400">
                    | Rounds: {agmNro.roundsProcessed.toLocaleString()}
                  </span>
                </div>
              </div>

              {/* 3-Column Bento */}
              <div className="mt-4 grid grid-cols-1 gap-4 md:grid-cols-3">
                {/* Col 1: Composite Quadrant */}
                <div className="rounded-md border border-slate-200 p-4 text-center dark:border-[#2a2e39]">
                  <div className="text-xs font-bold text-slate-800 dark:text-slate-200">
                    Regime × ETI Composite Quadrant
                  </div>
                  <div className="mt-2 space-y-1 text-xs">
                    <div>
                      Quadrant:{' '}
                      <strong className="text-blue-600 dark:text-blue-400">
                        {agmNro.quadrant}
                      </strong>
                    </div>
                    <div>
                      Target Action:{' '}
                      <strong className="text-blue-600 dark:text-blue-400">
                        {agmNro.targetAction}
                      </strong>
                    </div>
                    <div className="font-mono-num">
                      Stake Modifier:{' '}
                      <strong className="text-blue-600 dark:text-blue-400">
                        ×{agmNro.stakeModifier.toFixed(2)}
                      </strong>
                    </div>
                    <div className="font-mono-num">Signal Strength: {agmNro.signalStrengthPct}%</div>
                  </div>
                  <div className="mt-2 h-1.5 w-full overflow-hidden rounded bg-slate-200 dark:bg-[#2a2e39]">
                    <div
                      className="h-full bg-blue-600"
                      style={{ width: `${agmNro.signalStrengthPct}%` }}
                    />
                  </div>
                  <p className="mt-2 text-[11px] italic text-slate-500 dark:text-slate-400">
                    {agmNro.quadrantNote}
                  </p>
                </div>

                {/* Col 2: ETI */}
                <div className="rounded-md border border-slate-200 p-4 text-center dark:border-[#2a2e39]">
                  <div className="text-xs font-bold text-slate-800 dark:text-slate-200">
                    Elastic Tension Index (ETI)
                  </div>
                  <div className="mt-2 font-mono-num text-2xl font-extrabold text-emerald-600 dark:text-emerald-400">
                    {agmNro.etiPct >= 0 ? '+' : ''}
                    {agmNro.etiPct.toFixed(1)}%{' '}
                    <span className="text-xs font-semibold text-slate-500">({agmNro.etiLabel})</span>
                  </div>
                  <div className="mt-1 font-mono-num text-xs text-slate-600 dark:text-slate-300">
                    Actual vs Exp Hits: <strong>{agmNro.actualHits}</strong> /{' '}
                    {agmNro.expectedHits.toFixed(2)}
                  </div>
                  <div className="mt-2 text-[11px] font-semibold text-slate-500 dark:text-slate-400">
                    Multi-Timescale ETI
                  </div>
                  <div className="mt-1.5 flex flex-wrap justify-center gap-1.5 font-mono-num text-[11px]">
                    {agmNro.multiScaleEti.map((b) => (
                      <span
                        key={b.windowLabel}
                        className="rounded border border-slate-200 bg-slate-50 px-2 py-0.5 font-semibold dark:border-[#2a2e39] dark:bg-[#181c28]"
                      >
                        {b.windowLabel}: {b.etiPct >= 0 ? '+' : ''}
                        {b.etiPct.toFixed(1)}% ({b.regimeLabel})
                      </span>
                    ))}
                  </div>
                  <div className="mt-2 text-xs">
                    Tension Trend:{' '}
                    <strong className="text-blue-600 dark:text-blue-400">
                      {agmNro.tensionTrend}
                    </strong>
                  </div>
                </div>

                {/* Col 3: Dual-Curve Renewal & Goodness-of-Fit */}
                <div className="rounded-md border border-slate-200 p-4 text-center dark:border-[#2a2e39]">
                  <div className="text-xs font-bold text-slate-800 dark:text-slate-200">
                    Dual-Curve Renewal & Goodness-of-Fit
                  </div>
                  <div className="mt-2 space-y-1.5 font-mono-num text-xs">
                    <div>
                      MLE p_hat (95% CI):{' '}
                      <strong className="text-rose-600 dark:text-rose-400">
                        {agmNro.mlePHat.toFixed(3)} [{agmNro.ciLow.toFixed(3)}, {agmNro.ciHigh.toFixed(3)}]
                      </strong>
                    </div>
                    <div>
                      Post-Hit Renewal Check:{' '}
                      <strong className="text-rose-600 dark:text-rose-400">
                        H3: {agmNro.renewalActual.toFixed(1)}r / {agmNro.renewalExpected.toFixed(1)}r ({agmNro.renewalHorizonRatio.toFixed(2)}x)
                      </strong>
                    </div>
                    <div>
                      Chi-Square Test:{' '}
                      <strong>
                        {agmNro.chiSquareStat !== null
                          ? `χ² = ${agmNro.chiSquareStat.toFixed(2)} (n=${agmNro.historicalStreaksCount} streaks)`
                          : `Waiting for ≥ 50 streaks (${agmNro.historicalStreaksCount})`}
                      </strong>
                    </div>
                    <div className="font-semibold text-slate-800 dark:text-slate-100">
                      Current Streak: {agmNro.currentZeroStreak} | T: {agmNro.T} | M: {agmNro.M}
                    </div>
                    <div className="text-[11px] text-slate-500 dark:text-slate-400">
                      Overload: +{agmNro.overload.toFixed(2)} | Cluster Lock:{' '}
                      {agmNro.clusterLock ? 'True' : 'False'} | Cooldown: {agmNro.cooldown}r
                    </div>
                  </div>
                </div>
              </div>

              <div className="mt-3 text-center text-xs">
                System Advisor Directive:{' '}
                <strong className="italic text-blue-600 dark:text-blue-400">
                  {agmNro.advisorDirective}
                </strong>
              </div>
            </div>

            {/* NRO Dashboard */}
            <div className="space-y-4 rounded-lg border border-slate-200 bg-white p-5 dark:border-[#2a2e39] dark:bg-[#131722]">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <div className="flex items-center gap-2">
                  <Brain className="h-4 w-4 text-purple-600 dark:text-purple-400" />
                  <h3 className="text-sm font-bold text-slate-900 dark:text-white">
                    Neural Regime Optimizer (NRO) Dashboard
                  </h3>
                </div>
                <span className="text-xs text-slate-500 dark:text-slate-400">
                  Online disparity learning & bounded adaptive regime bounds
                </span>
              </div>

              {/* 4 KPI cards */}
              <div className="grid grid-cols-1 gap-3 sm:grid-cols-2 lg:grid-cols-4">
                <div className="rounded-md border border-slate-200 p-3.5 text-center dark:border-[#2a2e39]">
                  <div className="text-[11px] font-semibold uppercase tracking-wider text-slate-500 dark:text-slate-400">
                    Regime Disparity Prediction
                  </div>
                  <div className="mt-1 font-mono-num text-xl font-extrabold text-emerald-600 dark:text-emerald-400">
                    {agmNro.nroPredictedDisparity.toFixed(3)}
                  </div>
                  <div className="text-[11px] text-slate-500">Predicted gap discrepancy</div>
                </div>
                <div className="rounded-md border border-slate-200 p-3.5 text-center dark:border-[#2a2e39]">
                  <div className="text-[11px] font-semibold uppercase tracking-wider text-slate-500 dark:text-slate-400">
                    Dynamic Adjustments (Active)
                  </div>
                  <div className="mt-1 font-mono-num text-xl font-extrabold text-blue-600 dark:text-blue-400">
                    T: {agmNro.nroAdjustT >= 0 ? `+${agmNro.nroAdjustT}` : agmNro.nroAdjustT} | M:{' '}
                    {agmNro.nroAdjustM === 0 ? 'Flat' : `+${agmNro.nroAdjustM}`}
                  </div>
                  <div className="text-[11px] text-slate-500">Real-time strategy shifts</div>
                </div>
                <div className="rounded-md border border-slate-200 p-3.5 text-center dark:border-[#2a2e39]">
                  <div className="text-[11px] font-semibold uppercase tracking-wider text-slate-500 dark:text-slate-400">
                    Network MAE Loss
                  </div>
                  <div className="mt-1 font-mono-num text-xl font-extrabold text-emerald-600 dark:text-emerald-400">
                    {agmNro.nroMae.toFixed(4)}
                  </div>
                  <div className="text-[11px] text-slate-500">
                    Over {agmNro.nroWindowRounds} historical rounds
                  </div>
                </div>
                <div className="rounded-md border border-slate-200 p-3.5 text-center dark:border-[#2a2e39]">
                  <div className="text-[11px] font-semibold uppercase tracking-wider text-slate-500 dark:text-slate-400">
                    NRO Movement Bounds
                  </div>
                  <div className="mt-1 font-mono-num text-sm font-bold text-slate-900 dark:text-white">
                    T: [-2, 2]
                    <br />
                    M: [-1, 1]
                  </div>
                </div>
              </div>

              <NroDualSvgCharts series={agmNro.nroSeries} dark={dark} />

              {/* Parameter Sweep Backtest */}
              <div className="border-t border-slate-200 pt-4 dark:border-[#2a2e39]">
                <div className="flex flex-wrap items-center justify-center gap-3">
                  <button
                    type="button"
                    onClick={() => setSweepRows(runParameterSweepBacktest(rows))}
                    className="inline-flex items-center gap-2 rounded-md bg-violet-600 px-5 py-2.5 text-xs font-bold text-white shadow-sm transition hover:bg-violet-700"
                  >
                    <FlaskConical className="h-4 w-4" />
                    Run Parameter Sweep Backtest
                  </button>
                  <span className="text-xs text-slate-500 dark:text-slate-400">
                    Sweeps T × M × cooldown against {rows.length.toLocaleString()} loaded rounds
                  </span>
                </div>

                {sweepRows && (
                  <div className="mt-4 overflow-x-auto rounded-md border border-slate-200 dark:border-[#2a2e39]">
                    <table className="w-full border-collapse text-xs">
                      <thead>
                        <tr className="border-b border-slate-200 bg-slate-50 text-[11px] font-semibold uppercase tracking-wider text-slate-500 dark:border-[#2a2e39] dark:bg-[#181c28] dark:text-slate-400">
                          <th className="px-3 py-2 text-left">Rank</th>
                          <th className="px-3 py-2 text-right">T</th>
                          <th className="px-3 py-2 text-right">M</th>
                          <th className="px-3 py-2 text-right">Cooldown</th>
                          <th className="px-3 py-2 text-right">Signals</th>
                          <th className="px-3 py-2 text-right">Wins</th>
                          <th className="px-3 py-2 text-right">Win Rate</th>
                          <th className="px-3 py-2 text-right">Net Units</th>
                          <th className="px-3 py-2 text-right">Profit Factor</th>
                          <th className="px-3 py-2 text-right">Max Drawdown</th>
                        </tr>
                      </thead>
                      <tbody className="divide-y divide-slate-200 font-mono-num dark:divide-[#2a2e39]">
                        {sweepRows.map((r, idx) => (
                          <tr key={`${r.T}_${r.M}_${r.cooldown}`}>
                            <td className="px-3 py-2 font-bold text-slate-700 dark:text-slate-300">
                              #{idx + 1}
                            </td>
                            <td className="px-3 py-2 text-right">{r.T}</td>
                            <td className="px-3 py-2 text-right">{r.M}</td>
                            <td className="px-3 py-2 text-right">{r.cooldown}r</td>
                            <td className="px-3 py-2 text-right">{r.signals}</td>
                            <td className="px-3 py-2 text-right">{r.wins}</td>
                            <td className="px-3 py-2 text-right">{r.winRatePct.toFixed(1)}%</td>
                            <td
                              className={`px-3 py-2 text-right font-bold ${
                                r.netUnits >= 0
                                  ? 'text-emerald-600 dark:text-emerald-400'
                                  : 'text-rose-600 dark:text-rose-400'
                              }`}
                            >
                              {r.netUnits >= 0 ? '+' : ''}
                              {r.netUnits.toFixed(1)}
                            </td>
                            <td className="px-3 py-2 text-right">{r.profitFactor.toFixed(2)}</td>
                            <td className="px-3 py-2 text-right text-rose-600 dark:text-rose-400">
                              -{r.maxDrawdown.toFixed(1)}
                            </td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                )}
              </div>
            </div>
          </section>
        )}

        {/* SECTION 5: Crash Multiplier Distribution & Statistical Gap Analysis */}
        {showSection('dist') && distData && (
          <section className="space-y-4 rounded-lg border border-slate-200 bg-white p-5 dark:border-[#2a2e39] dark:bg-[#131722]">
            <div className="text-center">
              <h3 className="text-base font-bold text-slate-900 dark:text-white">
                Crash Multiplier Distribution & Statistical Gap Analysis
              </h3>
              <p className="mt-0.5 text-xs text-slate-500 dark:text-slate-400">
                Real-time multiplier occurrences, probability density function (PDF), and live gap/renewal analysis
              </p>
            </div>

            {/* Filter Toolbar */}
            <div className="flex flex-wrap items-end justify-center gap-4 rounded-md border border-slate-200 bg-slate-50/70 p-3.5 text-xs dark:border-[#2a2e39] dark:bg-[#181c28]">
              <label className="space-y-1">
                <span className="block text-[10px] font-bold uppercase tracking-wider text-slate-500 dark:text-slate-400">
                  Bin Stratification
                </span>
                <select
                  value={distPreset}
                  onChange={(e) => setDistPreset(e.target.value as DistPreset)}
                  className="rounded border border-slate-200 bg-white px-2.5 py-1.5 font-semibold dark:border-[#2a2e39] dark:bg-[#131722]"
                >
                  <option value="standard">Standard Aviator Classes</option>
                  <option value="decile">Decile Split (1x - 10x)</option>
                  <option value="fibonacci">Fibonacci Thresholds</option>
                  <option value="custom">Custom Classes...</option>
                </select>
              </label>

              {distPreset === 'custom' && (
                <label className="space-y-1">
                  <span className="block text-[10px] font-bold uppercase tracking-wider text-slate-500 dark:text-slate-400">
                    Custom Boundaries
                  </span>
                  <input
                    type="text"
                    value={customBinsStr}
                    onChange={(e) => setCustomBinsStr(e.target.value)}
                    className="font-mono-num w-56 rounded border border-slate-200 bg-white px-2.5 py-1.5 text-xs dark:border-[#2a2e39] dark:bg-[#131722]"
                  />
                </label>
              )}

              <label className="space-y-1">
                <span className="block text-[10px] font-bold uppercase tracking-wider text-slate-500 dark:text-slate-400">
                  Data Filter Scope
                </span>
                <select
                  value={distScope}
                  onChange={(e) => setDistScope(e.target.value as DistScope)}
                  className="rounded border border-slate-200 bg-white px-2.5 py-1.5 font-semibold dark:border-[#2a2e39] dark:bg-[#131722]"
                >
                  <option value="all">All Session History</option>
                  <option value="2000">Last 2000 Rounds</option>
                  <option value="1000">Last 1000 Rounds</option>
                  <option value="500">Last 500 Rounds</option>
                  <option value="200">Last 200 Rounds</option>
                </select>
              </label>

              <div className="space-y-1">
                <span className="block text-[10px] font-bold uppercase tracking-wider text-slate-500 dark:text-slate-400">
                  Y-Axis Scale
                </span>
                <div className="flex items-center gap-3 py-1">
                  <label className="inline-flex cursor-pointer items-center gap-1.5 font-medium">
                    <input
                      type="radio"
                      name="distScale"
                      checked={distScale === 'linear'}
                      onChange={() => setDistScale('linear')}
                    />
                    Linear Density
                  </label>
                  <label className="inline-flex cursor-pointer items-center gap-1.5 font-medium">
                    <input
                      type="radio"
                      name="distScale"
                      checked={distScale === 'log'}
                      onChange={() => setDistScale('log')}
                    />
                    Logarithmic
                  </label>
                </div>
              </div>
            </div>

            {/* 6 Summary Cards */}
            <div className="grid grid-cols-2 gap-3 sm:grid-cols-3 lg:grid-cols-6">
              {[
                { label: 'Total Analyzed', val: distData.totalAnalyzed.toLocaleString(), sub: 'Rounds in scope', accent: '' },
                { label: 'Median Crash', val: `${distData.medianCrash.toFixed(2)}x`, sub: '50% percentile point', accent: '' },
                { label: 'Peak Payout', val: `${distData.peakPayout.toFixed(2)}x`, sub: 'Max crash value', accent: '' },
                { label: 'Instant Loss (<1.2x)', val: `${distData.instantLossPct.toFixed(1)}%`, sub: 'Lobby drain rate', accent: 'border-rose-500/30' },
                { label: 'Double+ (≥2.0x)', val: `${distData.doublePlusPct.toFixed(1)}%`, sub: 'Win-rate potential', accent: 'border-emerald-500/40' },
                { label: 'Big Wins (≥10.0x)', val: `${distData.bigWinsPct.toFixed(1)}%`, sub: 'Streak target rate', accent: 'border-amber-500/40' },
              ].map((card) => (
                <div
                  key={card.label}
                  className={`rounded-md border p-3 text-center ${
                    card.accent || 'border-slate-200 dark:border-[#2a2e39]'
                  }`}
                >
                  <div className="text-[10px] font-bold uppercase tracking-wider text-slate-500 dark:text-slate-400">
                    {card.label}
                  </div>
                  <div className="mt-1 font-mono-num text-lg font-extrabold text-slate-900 dark:text-white">
                    {card.val}
                  </div>
                  <div className="text-[11px] text-slate-500 dark:text-slate-400">{card.sub}</div>
                </div>
              ))}
            </div>

            {/* Side by side: Bar Chart + Gap Table */}
            <div className="grid grid-cols-1 gap-4 xl:grid-cols-12">
              {/* PDF Histogram */}
              <div className="rounded-md border border-slate-200 p-4 xl:col-span-5 dark:border-[#2a2e39]">
                <h4 className="mb-3 text-xs font-bold text-slate-800 dark:text-slate-100">
                  Multiplier Probability Distribution Density
                </h4>
                <div className="flex h-64 items-end gap-1.5 border-b border-slate-200 pb-1 pt-6 dark:border-[#2a2e39]">
                  {(() => {
                    const maxFreq = Math.max(1, ...distData.bins.map((b) => b.freq));
                    return distData.bins.map((b) => {
                      const heightPct =
                        distScale === 'log'
                          ? b.freq > 0
                            ? (Math.log10(b.freq + 1) / Math.log10(maxFreq + 1)) * 100
                            : 2
                          : (b.freq / maxFreq) * 100;
                      const barColor =
                        b.min < 1.5
                          ? 'bg-rose-500'
                          : b.min < 10.0
                          ? 'bg-blue-600'
                          : 'bg-emerald-600';
                      return (
                        <div key={b.label} className="flex h-full flex-1 flex-col items-center justify-end">
                          <div className="font-mono-num mb-1 text-[10px] font-semibold text-slate-600 dark:text-slate-300">
                            {b.pct.toFixed(1)}%
                          </div>
                          <div
                            title={`${b.label}: ${b.freq} rounds (${b.pct.toFixed(1)}%)`}
                            className={`w-full rounded-t transition-all ${barColor}`}
                            style={{ height: `${Math.max(4, heightPct)}%` }}
                          />
                        </div>
                      );
                    });
                  })()}
                </div>
                <div className="mt-1.5 flex gap-1.5">
                  {distData.bins.map((b) => (
                    <div
                      key={b.label}
                      className="flex-1 truncate text-center font-mono-num text-[9px] text-slate-500 dark:text-slate-400"
                      title={b.label}
                    >
                      {b.label.replace(' - ', '–')}
                    </div>
                  ))}
                </div>
              </div>

              {/* Renewal Gap Table */}
              <div className="rounded-md border border-slate-200 p-4 xl:col-span-7 dark:border-[#2a2e39]">
                <h4 className="mb-3 text-xs font-bold text-slate-800 dark:text-slate-100">
                  Multiplier Class Statistical & Renewal Gap Table
                </h4>
                <div className="overflow-x-auto rounded border border-slate-200 dark:border-[#2a2e39]">
                  <table className="w-full border-collapse text-xs">
                    <thead>
                      <tr className="border-b border-slate-200 bg-slate-50 dark:border-[#2a2e39] dark:bg-[#181c28]">
                        <th className="sticky left-0 z-10 min-w-[165px] border-r border-slate-200 bg-slate-50 px-3 py-2 text-left font-semibold dark:border-[#2a2e39] dark:bg-[#181c28]">
                          Class (multiplier bin)
                        </th>
                        {distData.bins.map((b) => (
                          <th
                            key={b.label}
                            className="font-mono-num whitespace-nowrap px-2.5 py-2 text-center font-semibold"
                          >
                            {b.label}
                          </th>
                        ))}
                      </tr>
                    </thead>
                    <tbody className="divide-y divide-slate-200 font-mono-num dark:divide-[#2a2e39]">
                      <tr>
                        <td className="sticky left-0 z-10 border-r border-slate-200 bg-white px-3 py-1.5 font-sans font-semibold dark:border-[#2a2e39] dark:bg-[#131722]">
                          Frequency (Count)
                        </td>
                        {distData.bins.map((b) => (
                          <td
                            key={b.label}
                            className="whitespace-nowrap px-2.5 py-1.5 text-center font-bold text-blue-600 dark:text-blue-400"
                          >
                            {b.freq} ({b.pct.toFixed(1)}%)
                          </td>
                        ))}
                      </tr>
                      <tr>
                        <td className="sticky left-0 z-10 border-r border-slate-200 bg-white px-3 py-1.5 font-sans dark:border-[#2a2e39] dark:bg-[#131722]">
                          Avg rounds between
                        </td>
                        {distData.bins.map((b) => (
                          <td key={b.label} className="px-2.5 py-1.5 text-center">
                            {b.avg !== null ? b.avg.toFixed(1) : '—'}
                          </td>
                        ))}
                      </tr>
                      <tr>
                        <td className="sticky left-0 z-10 border-r border-slate-200 bg-white px-3 py-1.5 font-sans dark:border-[#2a2e39] dark:bg-[#131722]">
                          Max rounds between
                        </td>
                        {distData.bins.map((b) => (
                          <td key={b.label} className="px-2.5 py-1.5 text-center">
                            {b.maxGap !== null ? b.maxGap : '—'}
                          </td>
                        ))}
                      </tr>
                      <tr>
                        <td className="sticky left-0 z-10 border-r border-slate-200 bg-white px-3 py-1.5 font-sans dark:border-[#2a2e39] dark:bg-[#131722]">
                          Min rounds between
                        </td>
                        {distData.bins.map((b) => (
                          <td key={b.label} className="px-2.5 py-1.5 text-center">
                            {b.minGap !== null ? b.minGap : '—'}
                          </td>
                        ))}
                      </tr>
                      <tr>
                        <td className="sticky left-0 z-10 border-r border-slate-200 bg-white px-3 py-1.5 font-sans dark:border-[#2a2e39] dark:bg-[#131722]">
                          Mode rounds between
                        </td>
                        {distData.bins.map((b) => (
                          <td key={b.label} className="px-2.5 py-1.5 text-center">
                            {b.mode !== null ? b.mode : '—'}
                          </td>
                        ))}
                      </tr>
                      <tr>
                        <td className="sticky left-0 z-10 border-r border-slate-200 bg-white px-3 py-1.5 font-sans dark:border-[#2a2e39] dark:bg-[#131722]">
                          Median rounds between
                        </td>
                        {distData.bins.map((b) => (
                          <td key={b.label} className="px-2.5 py-1.5 text-center">
                            {b.median !== null ? b.median.toFixed(1) : '—'}
                          </td>
                        ))}
                      </tr>
                      <tr>
                        <td className="sticky left-0 z-10 border-r border-slate-200 bg-white px-3 py-1.5 font-sans italic text-slate-500 dark:border-[#2a2e39] dark:bg-[#131722]">
                          Theoretical E[gap]
                        </td>
                        {distData.bins.map((b) => (
                          <td key={b.label} className="px-2.5 py-1.5 text-center italic text-slate-500">
                            {formatTheoryGap(b.theoryEgap)}
                          </td>
                        ))}
                      </tr>
                      <tr>
                        <td className="sticky left-0 z-10 border-r border-slate-200 bg-white px-3 py-1.5 font-sans font-semibold dark:border-[#2a2e39] dark:bg-[#131722]">
                          Live gap (current streak)
                        </td>
                        {distData.bins.map((b) => (
                          <td
                            key={b.label}
                            className="px-2.5 py-1.5 text-center font-bold text-blue-600 dark:text-blue-400"
                          >
                            {b.liveGap}
                          </td>
                        ))}
                      </tr>
                      <tr>
                        <td className="sticky left-0 z-10 border-r border-slate-200 bg-slate-50/70 px-3 py-1.5 font-sans font-semibold dark:border-[#2a2e39] dark:bg-[#181c28]">
                          Live / Expected Ratio
                        </td>
                        {distData.bins.map((b) => (
                          <td key={b.label} className="px-2.5 py-1.5 text-center">
                            {formatRatioBadge(b.ratio, !Number.isFinite(b.theoryEgap))}
                          </td>
                        ))}
                      </tr>
                    </tbody>
                  </table>
                </div>
              </div>
            </div>
          </section>
        )}
      </div>
    </div>
  );
};
