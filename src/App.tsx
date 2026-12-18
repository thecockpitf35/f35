import React, { useCallback, useEffect, useRef, useState } from 'react';
import {
  Activity,
  AlertTriangle,
  CopyPlus,
  Crosshair,
  Eye,
  EyeOff,
  History,
  Lock,
  Magnet,
  Minus,
  Moon,
  Pause,
  Play,
  Ruler,
  SlidersHorizontal,
  Square,
  Sun,
  Trash2,
  TrendingUp,
  Unlock,
  Upload,
} from 'lucide-react';
import {
  AxisMode,
  DrawingObject,
  DrawingToolMode,
  FeedHealth,
  IndicatorConfig,
  RoundTick,
  YScaleMode,
} from './types/chart';
import {
  ClientFeedBuffer,
  generateHistoricalArchive,
  parseJsonlFileContent,
} from './engine/feedEngine';
import { ChartCanvas } from './components/ChartCanvas';
import { AnalyticsDeck } from './components/AnalyticsDeck';
import { AuditAndCodeView } from './components/AuditAndCodeView';
import {
  AuditEntry,
  DesktopOpsPanel,
  DesktopResourceConfig,
} from './components/DesktopOpsPanel';
import { HeroCommandHeader } from './components/HeroCommandHeader';
import {
  COCKPIT_BADGE_FALLBACK_URI,
  COCKPIT_BADGE_SRC,
  SplashScreen,
} from './components/SplashScreen';
import {
  ClientNetworkGuardian,
  DEFAULT_NETWORK_THRESHOLDS,
  NetworkSensorSnapshot,
  NetworkThresholds,
} from './engine/networkGuardian';

const LS_DRAWINGS = 'aviator_chartpro_drawings_v1';
const LS_INDICATORS = 'aviator_chartpro_indicators_v1';
const LS_THEME = 'aviator_chartpro_theme_v1';
const LS_OPERATOR = 'aviator_cockpit_operator_v1';
const LS_RESOURCE_CFG = 'aviator_cockpit_resource_cfg_v1';
const DEFAULT_ADMIN_MASTER_KEY = 'COCKPIT-MASTER-153';

const DEFAULT_INDICATORS: IndicatorConfig = {
  showMA: true,
  maPeriod: 20,
  showBB: false,
  bbPeriod: 20,
  bbStd: 2,
  showRSI: true,
  rsiPeriod: 14,
  rsiMaPeriod: 14,
  showMACD: true,
  macdFast: 12,
  macdSlow: 26,
  macdSignal: 9,
  showVolume: true,
  volumeMetric: 'totalBets',
  volumeCompare: 'prev',
  showVolumeMA: true,
  volumeMaPeriod: 10,
  threshold: 2.0,
};

const DEFAULT_DRAWINGS: DrawingObject[] = [
  {
    id: 'seed_sr_1',
    type: 'sr_level',
    y: 10.0,
    kind: 'resistance',
    color: '#f23645',
    label: 'R (10.00x)',
  },
  {
    id: 'seed_sr_2',
    type: 'sr_level',
    y: 1.5,
    kind: 'support',
    color: '#089981',
    label: 'S (1.50x)',
  },
];

type AppTab = 'terminal' | 'analytics' | 'desktop' | 'audit' | 'python';

export default function App() {
  const [dark, setDark] = useState<boolean>(() => {
    try {
      const saved = localStorage.getItem(LS_THEME);
      return saved ? saved === 'dark' : true;
    } catch {
      return true;
    }
  });

  const [showSplash, setShowSplash] = useState(true);
  const [tab, setTab] = useState<AppTab>('terminal');
  const [indicators, setIndicators] = useState<IndicatorConfig>(() => {
    try {
      const raw = localStorage.getItem(LS_INDICATORS);
      return raw ? { ...DEFAULT_INDICATORS, ...JSON.parse(raw) } : DEFAULT_INDICATORS;
    } catch {
      return DEFAULT_INDICATORS;
    }
  });

  const [drawings, setDrawings] = useState<DrawingObject[]>(() => {
    try {
      const raw = localStorage.getItem(LS_DRAWINGS);
      if (raw !== null) return JSON.parse(raw);
    } catch {
      // ignore
    }
    return DEFAULT_DRAWINGS;
  });

  const [selectedDrawingId, setSelectedDrawingId] = useState<string | null>(null);
  const [toolMode, setToolMode] = useState<DrawingToolMode>('crosshair');
  const [magnetSnap, setMagnetSnap] = useState(true);
  const [hideDrawings, setHideDrawings] = useState(false);
  const [lockDrawings, setLockDrawings] = useState(false);
  const [axisMode, setAxisMode] = useState<AxisMode>('index');
  const [yScaleMode, setYScaleMode] = useState<YScaleMode>('log');
  const [autoScale, setAutoScale] = useState(true);
  const [viewCount, setViewCount] = useState<number>(300);
  const [viewVersion, setViewVersion] = useState<number>(1);
  const [showIndMenu, setShowIndMenu] = useState(false);

  // Feed engine & live loop state
  const feedRef = useRef<ClientFeedBuffer | null>(null);
  if (!feedRef.current) {
    feedRef.current = new ClientFeedBuffer(generateHistoricalArchive(12000), 1500, 50000);
  }
  const netRef = useRef<ClientNetworkGuardian | null>(null);
  if (!netRef.current) {
    netRef.current = new ClientNetworkGuardian();
  }
  const [rows, setRows] = useState<RoundTick[]>(() => [...feedRef.current!.getRows()]);
  const [health, setHealth] = useState<FeedHealth>(() => ({ ...feedRef.current!.health }));
  const [networkSnap, setNetworkSnap] = useState<NetworkSensorSnapshot>(() =>
    netRef.current!.evaluate(feedRef.current!.health)
  );
  const [networkThresholds, setNetworkThresholds] = useState<NetworkThresholds>(() =>
    netRef.current!.getThresholds()
  );
  const [liveRunning, setLiveRunning] = useState(true);
  const [tickIntervalMs, setTickIntervalMs] = useState<number>(600);
  const [outageRemaining, setOutageRemaining] = useState<number>(0);
  const [tickSeq, setTickSeq] = useState<number>(0);
  const [sourceLabel, setSourceLabel] = useState<string>('12,000-round archive');
  const [uploadNotice, setUploadNotice] = useState<string>('');

  // Operator Auth, Admin Master-Key Override & Resource Config
  const [operatorCallsign, setOperatorCallsign] = useState<string>(() => {
    try {
      const saved = localStorage.getItem(LS_OPERATOR);
      return saved ? JSON.parse(saved).callsign || 'Clever-Monkey-01' : 'Clever-Monkey-01';
    } catch {
      return 'Clever-Monkey-01';
    }
  });
  const [operatorSignedIn, setOperatorSignedIn] = useState<boolean>(() => {
    try {
      return Boolean(localStorage.getItem(LS_OPERATOR));
    } catch {
      return true;
    }
  });
  const [adminUnlocked, setAdminUnlocked] = useState(false);
  const [showAdminModal, setShowAdminModal] = useState(false);
  const [adminModalKey, setAdminModalKey] = useState('');
  const [adminModalErr, setAdminModalErr] = useState('');
  const [resourceConfig, setResourceConfig] = useState<DesktopResourceConfig>(() => {
    const fallback: DesktopResourceConfig = {
      dataDir: '%LOCALAPPDATA%\\TheCockpit',
      diskQuotaMb: 4096,
      scraperRamCapMb: 1400,
      uiRamCapMb: 950,
      preserveBrowserProfile: true,
      autoLoginEnabled: true,
    };
    try {
      const raw = localStorage.getItem(LS_RESOURCE_CFG);
      return raw ? { ...fallback, ...JSON.parse(raw) } : fallback;
    } catch {
      return fallback;
    }
  });
  const [auditLog, setAuditLog] = useState<AuditEntry[]>([
    {
      ts: new Date().toLocaleTimeString(),
      actor: 'System',
      action: 'Initialized 4-sensor NetworkGuardian & %LOCALAPPDATA% sandbox policy',
    },
  ]);

  const fileInputRef = useRef<HTMLInputElement | null>(null);
  const indMenuRef = useRef<HTMLDivElement | null>(null);

  // Sync dark class & persistence
  useEffect(() => {
    document.documentElement.classList.toggle('dark', dark);
    try {
      localStorage.setItem(LS_THEME, dark ? 'dark' : 'light');
    } catch {
      // ignore
    }
  }, [dark]);

  useEffect(() => {
    try {
      localStorage.setItem(LS_DRAWINGS, JSON.stringify(drawings));
    } catch {
      // ignore
    }
  }, [drawings]);

  useEffect(() => {
    try {
      localStorage.setItem(LS_INDICATORS, JSON.stringify(indicators));
    } catch {
      // ignore
    }
  }, [indicators]);

  // Close indicator popover on outside click
  useEffect(() => {
    if (!showIndMenu) return;
    const onDown = (e: MouseEvent) => {
      if (indMenuRef.current && !indMenuRef.current.contains(e.target as Node)) {
        setShowIndMenu(false);
      }
    };
    window.addEventListener('mousedown', onDown);
    return () => window.removeEventListener('mousedown', onDown);
  }, [showIndMenu]);

  // Delete selected drawing on Delete/Backspace key
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (
        (e.key === 'Delete' || e.key === 'Backspace') &&
        selectedDrawingId &&
        document.activeElement?.tagName !== 'INPUT'
      ) {
        setDrawings((prev) => prev.filter((d) => d.id !== selectedDrawingId));
        setSelectedDrawingId(null);
      } else if (e.key === 'Escape') {
        setToolMode('crosshair');
        setSelectedDrawingId(null);
      }
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [selectedDrawingId]);

  const appendAudit = useCallback((actor: string, action: string) => {
    setAuditLog((prev) => [{ ts: new Date().toLocaleTimeString(), actor, action }, ...prev].slice(0, 40));
  }, []);

  const syncFromFeed = useCallback(() => {
    if (!feedRef.current) return;
    setRows([...feedRef.current.getRows()]);
    setHealth({ ...feedRef.current.health });
    if (netRef.current) {
      setNetworkSnap(netRef.current.evaluate(feedRef.current.health));
    }
  }, []);

  // Periodic multi-sensor HTTP + DOM frame probe (every 1.4s)
  useEffect(() => {
    let active = true;
    const runProbe = async () => {
      if (!active || !netRef.current || !feedRef.current) return;
      await netRef.current.measureHttpAndFrameProbe(COCKPIT_BADGE_SRC);
      if (active && netRef.current && feedRef.current) {
        setNetworkSnap(netRef.current.evaluate(feedRef.current.health));
      }
    };
    void runProbe();
    const pid = window.setInterval(() => {
      void runProbe();
    }, 1400);
    return () => {
      active = false;
      window.clearInterval(pid);
    };
  }, []);

  // Fault-isolated live ingestion loop with exponential backoff + jitter & stale detection
  useEffect(() => {
    if (!liveRunning) {
      setHealth((h) => ({ ...h, state: 'PAUSED' }));
      return;
    }

    const delay = outageRemaining > 0 ? Math.max(400, health.backoffMs) : tickIntervalMs;
    const timer = window.setTimeout(() => {
      const feed = feedRef.current;
      if (!feed) return;

      if (outageRemaining > 0) {
        const nextErrs = feed.health.consecutiveErrors + 1;
        // Truncated exponential backoff with full jitter: [500ms .. 8000ms]
        const cap = Math.min(8000, 600 * Math.pow(2, nextErrs - 1));
        const jittered = Math.round(cap * (0.55 + Math.random() * 0.45));
        const isStale = Date.now() - feed.health.lastIngestMs > 3000;
        feed.health = {
          ...feed.health,
          state: isStale ? 'STALE' : 'BACKOFF',
          consecutiveErrors: nextErrs,
          backoffMs: jittered,
          lastError: `Feed timeout (#${nextErrs}) — retrying in ${(jittered / 1000).toFixed(2)}s`,
        };
        setOutageRemaining((n) => n - 1);
        setHealth({ ...feed.health });
        if (netRef.current) {
          setNetworkSnap(netRef.current.evaluate(feed.health));
        }
        setTickSeq((s) => s + 1);
        return;
      }

      const batch = feed.generateLiveTick(false);
      feed.ingestBatch(batch);
      if (netRef.current && batch.length > 0) {
        netRef.current.notifyCleanRound();
      }
      syncFromFeed();
      setTickSeq((s) => s + 1);
    }, delay);

    return () => window.clearTimeout(timer);
  }, [liveRunning, tickIntervalMs, outageRemaining, health.backoffMs, tickSeq, syncFromFeed]);

  // Lazy backward history chunk loader
  const handleNeedEarlierHistory = useCallback(() => {
    const feed = feedRef.current;
    if (!feed) return;
    const loaded = feed.ensureEarlierHistory(2500);
    if (loaded) {
      syncFromFeed();
    }
  }, [syncFromFeed]);

  // Quick range selection (supports 100R .. 15KR .. All without capping at 1000)
  const handleSelectRange = (count: number) => {
    const feed = feedRef.current;
    if (!feed) return;
    if (count < 0) {
      feed.loadAllHistory();
      syncFromFeed();
    } else {
      while (
        feed.getRows().length < count &&
        feed.getRows().length < feed.health.totalAvailableRows
      ) {
        if (!feed.ensureEarlierHistory(2500)) break;
      }
      syncFromFeed();
    }
    setViewCount(count);
    setViewVersion((v) => v + 1);
  };

  const handleFileUpload = async (e: React.ChangeEvent<HTMLInputElement>) => {
    const file = e.target.files?.[0];
    e.target.value = '';
    if (!file) return;
    const text = await file.text();
    const parsed = parseJsonlFileContent(text);
    if (parsed.length === 0) {
      setUploadNotice('No valid crash rounds found in JSONL file.');
      return;
    }
    feedRef.current = new ClientFeedBuffer(parsed, Math.min(2000, parsed.length), 50000);
    setSourceLabel(file.name);
    setUploadNotice(`Loaded ${parsed.length.toLocaleString()} rounds from ${file.name}`);
    setTimeout(() => setUploadNotice(''), 4000);
    syncFromFeed();
    setViewCount(Math.min(1000, parsed.length));
    setViewVersion((v) => v + 1);
  };

  const handleSimulateOutage = () => {
    setLiveRunning(true);
    setOutageRemaining(3);
  };

  const handleInjectDuplicate = () => {
    const feed = feedRef.current;
    if (!feed) return;
    const batch = feed.generateLiveTick(true);
    feed.ingestBatch(batch);
    syncFromFeed();
  };

  const toggleIndicator = (key: keyof IndicatorConfig) => {
    setIndicators((prev) => ({ ...prev, [key]: !prev[key] }));
  };

  const updateNumParam = (key: keyof IndicatorConfig, val: number, min: number, max: number) => {
    if (!Number.isFinite(val)) return;
    const clamped = Math.max(min, Math.min(max, val));
    setIndicators((prev) => ({ ...prev, [key]: clamped }));
  };

  const activeIndicatorCount = [
    indicators.showMA,
    indicators.showBB,
    indicators.showVolume,
    indicators.showRSI,
    indicators.showMACD,
  ].filter(Boolean).length;

  const handleToggleSimLag = () => {
    if (!netRef.current || !feedRef.current) return;
    const next = !netRef.current.isSimulatedLag();
    netRef.current.setSimulatedLag(next);
    setNetworkSnap(netRef.current.evaluate(feedRef.current.health));
    appendAudit(operatorCallsign, next ? 'Triggered Simulated Weak Net (NET_CAUTIOUS test)' : 'Cleared Simulated Weak Net');
  };

  const handleSignInOperator = (callsign: string, _pin: string) => {
    setOperatorCallsign(callsign);
    setOperatorSignedIn(true);
    try {
      localStorage.setItem(LS_OPERATOR, JSON.stringify({ callsign, updatedAt: Date.now() }));
    } catch {
      // ignore
    }
    appendAudit(callsign, 'Operator authenticated & bound to persistent profile');
  };

  const handleVerifyMasterKey = (key: string): boolean => {
    const ok = key === DEFAULT_ADMIN_MASTER_KEY;
    if (ok) {
      setAdminUnlocked(true);
      appendAudit('ADMIN', 'Admin Master Key verified — tactical override unlocked');
    } else {
      appendAudit(operatorCallsign, 'Failed Admin Master Key attempt');
    }
    return ok;
  };

  const handleLockAdmin = () => {
    setAdminUnlocked(false);
    appendAudit('ADMIN', 'Admin override session locked');
  };

  const handleUpdateNetworkThresholds = (next: Partial<NetworkThresholds>) => {
    if (!netRef.current || !feedRef.current) return;
    netRef.current.setThresholds(next);
    setNetworkThresholds(netRef.current.getThresholds());
    setNetworkSnap(netRef.current.evaluate(feedRef.current.health));
    appendAudit('ADMIN', `Updated NetworkGuardian thresholds (${Object.keys(next).join(', ')})`);
  };

  const handleUpdateResourceConfig = (next: Partial<DesktopResourceConfig>) => {
    setResourceConfig((prev) => {
      const merged = { ...prev, ...next };
      try {
        localStorage.setItem(LS_RESOURCE_CFG, JSON.stringify(merged));
      } catch {
        // ignore
      }
      return merged;
    });
    appendAudit('ADMIN', `Updated Desktop Resource Guard (${Object.keys(next).join(', ')})`);
  };

  const latestTick = rows.length > 0 ? rows[rows.length - 1] : null;

  return (
    <div className="flex h-screen flex-col overflow-hidden bg-[#f1f5f9] text-[#0f172a] dark:bg-[#070d1a] dark:text-[#f1f5f9]">
      {showSplash && (
        <SplashScreen
          loadedRows={health.loadedRows}
          totalRows={health.totalAvailableRows}
          networkSnap={networkSnap}
          dark={dark}
          onComplete={() => setShowSplash(false)}
        />
      )}

      {/* Admin Master Key Quick Modal */}
      {showAdminModal && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/65 px-4 backdrop-blur-sm">
          <form
            onSubmit={(e) => {
              e.preventDefault();
              if (handleVerifyMasterKey(adminModalKey.trim())) {
                setShowAdminModal(false);
                setAdminModalKey('');
                setAdminModalErr('');
              } else {
                setAdminModalErr('Invalid Master Key. Default transfer-disk key: COCKPIT-MASTER-153');
              }
            }}
            className="w-full max-w-md rounded-xl border border-amber-400/45 bg-[#0f172a] p-5 text-[#f1f5f9] shadow-2xl"
          >
            <div className="flex items-center justify-between">
              <h2 className="font-display-cockpit text-xl font-bold tracking-wide text-amber-400">
                Admin Override · Master Key
              </h2>
              {adminUnlocked && (
                <button
                  type="button"
                  onClick={() => {
                    handleLockAdmin();
                    setShowAdminModal(false);
                  }}
                  className="rounded border border-amber-400/40 bg-amber-500/15 px-2.5 py-1 text-xs font-semibold text-amber-300"
                >
                  Lock Session
                </button>
              )}
            </div>
            <p className="mt-1.5 text-xs text-slate-300">
              Unlocks disk quota caps, RAM ceilings, Network Cautious thresholds, and P1/P2 overrides.
            </p>
            <input
              type="password"
              autoFocus
              placeholder="Enter Master Key (COCKPIT-MASTER-153)"
              value={adminModalKey}
              onChange={(e) => setAdminModalKey(e.target.value)}
              className="font-mono-num mt-3 w-full rounded-md border border-slate-600 bg-[#070d1a] px-3 py-2 text-sm text-white"
            />
            {adminModalErr && (
              <div className="font-mono-num mt-2 text-xs text-rose-400">{adminModalErr}</div>
            )}
            <div className="mt-4 flex justify-end gap-2">
              <button
                type="button"
                onClick={() => {
                  setShowAdminModal(false);
                  setAdminModalErr('');
                }}
                className="rounded-md border border-slate-600 px-3 py-1.5 text-xs font-semibold text-slate-300 hover:bg-slate-800"
              >
                Cancel
              </button>
              <button
                type="submit"
                className="rounded-md bg-amber-500 px-4 py-1.5 text-xs font-bold text-slate-950 hover:bg-amber-400"
              >
                Unlock Override
              </button>
            </div>
          </form>
        </div>
      )}

      {/* ======================== TOP 3-ZONE BAR ======================== */}
      <header className="flex h-13 shrink-0 items-center justify-between gap-4 border-b border-[#cbd5e1] bg-white px-4 dark:border-[#1e2d4a] dark:bg-[#0f172a]">
        {/* Zone 1: Primary Badge + Brand Wordmark */}
        <div className="flex items-center gap-2.5">
          <img
            src={COCKPIT_BADGE_SRC}
            alt="The Cockpit Armageddon Badge"
            onError={(e) => {
              if (e.currentTarget.src !== COCKPIT_BADGE_FALLBACK_URI) {
                e.currentTarget.src = COCKPIT_BADGE_FALLBACK_URI;
              }
            }}
            className="h-8 w-8 shrink-0 rounded-full border border-amber-500/50 bg-[#070d1a] object-contain shadow-sm"
          />
          <span className="font-display-cockpit whitespace-nowrap text-xl font-extrabold tracking-wide text-[#0f172a] dark:text-[#f1f5f9]">
            THE COCKPIT
          </span>
        </div>

        {/* Zone 2: Clean Single-Line Navigation Tabs */}
        <nav className="flex items-center gap-4 overflow-x-auto sm:gap-6">
          {(
            [
              { id: 'terminal', label: 'Chart Terminal' },
              { id: 'analytics', label: 'Analytics' },
              { id: 'desktop', label: 'Desktop & Security' },
              { id: 'audit', label: 'Architecture' },
              { id: 'python', label: 'Python Drop-in' },
            ] as { id: AppTab; label: string }[]
          ).map((item) => {
            const active = tab === item.id;
            return (
              <button
                key={item.id}
                type="button"
                onClick={() => setTab(item.id)}
                className={`relative shrink-0 whitespace-nowrap py-3.5 text-xs font-semibold transition ${
                  active
                    ? 'text-[#0284c7] dark:text-[#00d2ff]'
                    : 'text-[#475569] hover:text-[#0f172a] dark:text-[#94a3b8] dark:hover:text-[#f1f5f9]'
                }`}
              >
                {item.label}
                {active && (
                  <span className="absolute inset-x-0 bottom-0 h-0.5 bg-[#0284c7] dark:bg-[#00d2ff]" />
                )}
              </button>
            );
          })}
        </nav>

        {/* Zone 3: Primary Action + Calibrated Light/Dark Selector */}
        <div className="flex shrink-0 items-center gap-2">
          <input
            ref={fileInputRef}
            type="file"
            accept=".jsonl,.json,.txt"
            onChange={handleFileUpload}
            className="hidden"
          />
          <button
            type="button"
            onClick={() => fileInputRef.current?.click()}
            className="inline-flex items-center gap-1.5 whitespace-nowrap rounded-md bg-blue-600 px-3 py-1.5 text-xs font-semibold text-white transition hover:bg-blue-700"
          >
            <Upload className="h-3.5 w-3.5" />
            <span className="hidden sm:inline">Load JSONL</span>
          </button>
          <div
            role="group"
            aria-label="Color theme selector"
            className="flex items-center rounded-md border border-[#cbd5e1] bg-[#e2e8f0] p-0.5 dark:border-[#1e2d4a] dark:bg-[#070d1a]"
          >
            <button
              type="button"
              onClick={() => setDark(false)}
              title="Carrier Daylight (Light Theme)"
              className={`inline-flex items-center gap-1 rounded px-2 py-1 text-[11px] font-semibold transition ${
                !dark
                  ? 'bg-white text-[#0f172a] shadow-sm'
                  : 'text-[#94a3b8] hover:text-[#f1f5f9]'
              }`}
            >
              <Sun className="h-3.5 w-3.5 text-amber-500" />
              <span className="hidden md:inline">Light</span>
            </button>
            <button
              type="button"
              onClick={() => setDark(true)}
              title="Tactical Night (Dark Theme)"
              className={`inline-flex items-center gap-1 rounded px-2 py-1 text-[11px] font-semibold transition ${
                dark
                  ? 'bg-[#17233a] text-[#f1f5f9] shadow-sm'
                  : 'text-[#475569] hover:text-[#0f172a]'
              }`}
            >
              <Moon className="h-3.5 w-3.5 text-[#00d2ff]" />
              <span className="hidden md:inline">Dark</span>
            </button>
          </div>
        </div>
      </header>

      {tab === 'analytics' ? (
        <main className="min-h-0 flex-1">
          <AnalyticsDeck rows={rows} dark={dark} />
        </main>
      ) : tab === 'desktop' ? (
        <main className="min-h-0 flex-1">
          <DesktopOpsPanel
            operatorCallsign={operatorCallsign}
            operatorSignedIn={operatorSignedIn}
            onSignInOperator={handleSignInOperator}
            adminUnlocked={adminUnlocked}
            onVerifyMasterKey={handleVerifyMasterKey}
            onLockAdmin={handleLockAdmin}
            networkSnap={networkSnap}
            networkThresholds={networkThresholds}
            onUpdateNetworkThresholds={handleUpdateNetworkThresholds}
            onToggleSimLag={handleToggleSimLag}
            resourceConfig={resourceConfig}
            onUpdateResourceConfig={handleUpdateResourceConfig}
            auditLog={auditLog}
          />
        </main>
      ) : tab !== 'terminal' ? (
        <main className="min-h-0 flex-1">
          <AuditAndCodeView mode={tab} />
        </main>
      ) : (
        <>
          {/* ======================== CLEVER MONKEY HERO COMMAND HEADER ======================== */}
          <HeroCommandHeader
            latestTick={latestTick}
            networkSnap={networkSnap}
            operatorCallsign={operatorCallsign}
            adminUnlocked={adminUnlocked}
            onInspectNetwork={() => setTab('desktop')}
            onOpenAdminModal={() => setShowAdminModal(true)}
            onToggleSimLag={handleToggleSimLag}
          />

          {/* ======================== CHART CONTROLS STRIP ======================== */}
          <div className="flex shrink-0 flex-wrap items-center justify-between gap-2 border-b border-slate-200 bg-slate-50/70 px-3 py-1.5 dark:border-[#2a2e39] dark:bg-[#181c28]">
            <div className="flex flex-wrap items-center gap-2">
              {/* Target Threshold */}
              <label className="flex items-center gap-1.5 text-xs text-slate-600 dark:text-slate-400">
                <span>Target</span>
                <select
                  value={indicators.threshold}
                  onChange={(e) =>
                    setIndicators((p) => ({ ...p, threshold: Number(e.target.value) }))
                  }
                  className="font-mono-num rounded border border-slate-200 bg-white px-2 py-1 text-xs font-semibold text-slate-900 dark:border-[#2a2e39] dark:bg-[#131722] dark:text-slate-100"
                >
                  {[1.5, 2.0, 3.0, 5.0, 10.0].map((t) => (
                    <option key={t} value={t}>
                      ≥ {t.toFixed(1)}x
                    </option>
                  ))}
                </select>
              </label>

              {/* Indicators & Parameters Dropdown */}
              <div className="relative" ref={indMenuRef}>
                <button
                  type="button"
                  onClick={() => setShowIndMenu((s) => !s)}
                  className="inline-flex items-center gap-1.5 rounded border border-slate-200 bg-white px-2.5 py-1 text-xs font-semibold text-slate-800 hover:bg-slate-100 dark:border-[#2a2e39] dark:bg-[#131722] dark:text-slate-200 dark:hover:bg-[#1e222d]"
                >
                  <SlidersHorizontal className="h-3.5 w-3.5 text-blue-600 dark:text-blue-400" />
                  Indicators ({activeIndicatorCount})
                </button>

                {showIndMenu && (
                  <div className="absolute left-0 top-9 z-40 w-80 rounded-lg border border-slate-200 bg-white p-4 shadow-xl dark:border-[#2a2e39] dark:bg-[#181c28]">
                    <div className="text-xs font-bold uppercase tracking-wider text-slate-500 dark:text-slate-400">
                      Overlays & Oscillator Panes
                    </div>
                    <div className="mt-3 space-y-3 text-xs">
                      {/* MA */}
                      <div className="flex items-center justify-between gap-2">
                        <label className="flex items-center gap-2 font-medium text-slate-800 dark:text-slate-200">
                          <input
                            type="checkbox"
                            checked={indicators.showMA}
                            onChange={() => toggleIndicator('showMA')}
                          />
                          Moving Average
                        </label>
                        <input
                          type="number"
                          min={2}
                          max={200}
                          value={indicators.maPeriod}
                          onChange={(e) => updateNumParam('maPeriod', Number(e.target.value), 2, 200)}
                          className="font-mono-num w-16 rounded border border-slate-200 bg-slate-50 px-2 py-0.5 text-right dark:border-[#2a2e39] dark:bg-[#131722]"
                        />
                      </div>

                      {/* Bollinger Bands */}
                      <div className="flex items-center justify-between gap-2">
                        <label className="flex items-center gap-2 font-medium text-slate-800 dark:text-slate-200">
                          <input
                            type="checkbox"
                            checked={indicators.showBB}
                            onChange={() => toggleIndicator('showBB')}
                          />
                          Bollinger (P / σ)
                        </label>
                        <div className="flex items-center gap-1">
                          <input
                            type="number"
                            min={5}
                            max={200}
                            value={indicators.bbPeriod}
                            onChange={(e) =>
                              updateNumParam('bbPeriod', Number(e.target.value), 5, 200)
                            }
                            className="font-mono-num w-12 rounded border border-slate-200 bg-slate-50 px-1.5 py-0.5 text-right dark:border-[#2a2e39] dark:bg-[#131722]"
                          />
                          <input
                            type="number"
                            min={0.5}
                            max={4}
                            step={0.5}
                            value={indicators.bbStd}
                            onChange={(e) =>
                              updateNumParam('bbStd', Number(e.target.value), 0.5, 4)
                            }
                            className="font-mono-num w-12 rounded border border-slate-200 bg-slate-50 px-1.5 py-0.5 text-right dark:border-[#2a2e39] dark:bg-[#131722]"
                          />
                        </div>
                      </div>

                      {/* Wilder RSI */}
                      <div className="flex items-center justify-between gap-2">
                        <label className="flex items-center gap-2 font-medium text-slate-800 dark:text-slate-200">
                          <input
                            type="checkbox"
                            checked={indicators.showRSI}
                            onChange={() => toggleIndicator('showRSI')}
                          />
                          Wilder RSI / MA
                        </label>
                        <div className="flex items-center gap-1">
                          <input
                            type="number"
                            min={2}
                            max={100}
                            value={indicators.rsiPeriod}
                            onChange={(e) =>
                              updateNumParam('rsiPeriod', Number(e.target.value), 2, 100)
                            }
                            className="font-mono-num w-12 rounded border border-slate-200 bg-slate-50 px-1.5 py-0.5 text-right dark:border-[#2a2e39] dark:bg-[#131722]"
                          />
                          <input
                            type="number"
                            min={2}
                            max={100}
                            value={indicators.rsiMaPeriod}
                            onChange={(e) =>
                              updateNumParam('rsiMaPeriod', Number(e.target.value), 2, 100)
                            }
                            className="font-mono-num w-12 rounded border border-slate-200 bg-slate-50 px-1.5 py-0.5 text-right dark:border-[#2a2e39] dark:bg-[#131722]"
                          />
                        </div>
                      </div>

                      {/* MACD */}
                      <div className="flex items-center justify-between gap-2">
                        <label className="flex items-center gap-2 font-medium text-slate-800 dark:text-slate-200">
                          <input
                            type="checkbox"
                            checked={indicators.showMACD}
                            onChange={() => toggleIndicator('showMACD')}
                          />
                          MACD (F/S/Sig)
                        </label>
                        <div className="flex items-center gap-1">
                          <input
                            type="number"
                            min={2}
                            max={50}
                            value={indicators.macdFast}
                            onChange={(e) =>
                              updateNumParam('macdFast', Number(e.target.value), 2, 50)
                            }
                            className="font-mono-num w-10 rounded border border-slate-200 bg-slate-50 px-1 py-0.5 text-right dark:border-[#2a2e39] dark:bg-[#131722]"
                          />
                          <input
                            type="number"
                            min={5}
                            max={100}
                            value={indicators.macdSlow}
                            onChange={(e) =>
                              updateNumParam('macdSlow', Number(e.target.value), 5, 100)
                            }
                            className="font-mono-num w-10 rounded border border-slate-200 bg-slate-50 px-1 py-0.5 text-right dark:border-[#2a2e39] dark:bg-[#131722]"
                          />
                          <input
                            type="number"
                            min={2}
                            max={50}
                            value={indicators.macdSignal}
                            onChange={(e) =>
                              updateNumParam('macdSignal', Number(e.target.value), 2, 50)
                            }
                            className="font-mono-num w-10 rounded border border-slate-200 bg-slate-50 px-1 py-0.5 text-right dark:border-[#2a2e39] dark:bg-[#131722]"
                          />
                        </div>
                      </div>

                      {/* Directional Volume */}
                      <div className="flex items-center justify-between gap-2">
                        <label className="flex items-center gap-2 font-medium text-slate-800 dark:text-slate-200">
                          <input
                            type="checkbox"
                            checked={indicators.showVolume}
                            onChange={() => toggleIndicator('showVolume')}
                          />
                          Volume + MA
                        </label>
                        <div className="flex items-center gap-2">
                          <input
                            type="checkbox"
                            checked={indicators.showVolumeMA}
                            onChange={() => toggleIndicator('showVolumeMA')}
                            title="Show Volume MA"
                          />
                          <input
                            type="number"
                            min={2}
                            max={100}
                            value={indicators.volumeMaPeriod}
                            onChange={(e) =>
                              updateNumParam('volumeMaPeriod', Number(e.target.value), 2, 100)
                            }
                            className="font-mono-num w-12 rounded border border-slate-200 bg-slate-50 px-1.5 py-0.5 text-right dark:border-[#2a2e39] dark:bg-[#131722]"
                          />
                        </div>
                      </div>
                    </div>
                  </div>
                )}
              </div>

              {/* Volume Series & Directional Comparison Selector */}
              <div className="flex items-center rounded border border-slate-200 bg-white dark:border-[#2a2e39] dark:bg-[#131722]">
                <select
                  value={indicators.volumeMetric}
                  onChange={(e) =>
                    setIndicators((p) => ({
                      ...p,
                      volumeMetric: e.target.value as 'totalBets' | 'players',
                    }))
                  }
                  aria-label="Volume series"
                  className="bg-transparent px-2 py-1 text-xs font-medium text-slate-800 dark:text-slate-200"
                >
                  <option value="totalBets">Vol: Bet Amount</option>
                  <option value="players">Vol: Player Count</option>
                </select>
                <span className="h-4 w-px bg-slate-200 dark:bg-[#2a2e39]" />
                <select
                  value={indicators.volumeCompare}
                  onChange={(e) =>
                    setIndicators((p) => ({
                      ...p,
                      volumeCompare: e.target.value as 'prev' | 'next',
                    }))
                  }
                  aria-label="Directional volume comparison"
                  className="bg-transparent px-2 py-1 text-xs font-medium text-slate-600 dark:text-slate-400"
                >
                  <option value="prev">Color: vs Prev (i-1)</option>
                  <option value="next">Color: vs Next (i+1)</option>
                </select>
              </div>

              {/* Compressed vs Wall-Clock Timeline */}
              <div className="flex items-center rounded border border-slate-200 bg-white p-0.5 text-xs dark:border-[#2a2e39] dark:bg-[#131722]">
                <button
                  type="button"
                  onClick={() => setAxisMode('index')}
                  className={`rounded px-2 py-0.5 font-medium transition ${
                    axisMode === 'index'
                      ? 'bg-blue-600 text-white'
                      : 'text-slate-600 dark:text-slate-400'
                  }`}
                >
                  Compressed Rounds
                </button>
                <button
                  type="button"
                  onClick={() => setAxisMode('time')}
                  className={`rounded px-2 py-0.5 font-medium transition ${
                    axisMode === 'time'
                      ? 'bg-blue-600 text-white'
                      : 'text-slate-600 dark:text-slate-400'
                  }`}
                >
                  Wall-Clock Time
                </button>
              </div>
            </div>

            {/* Right: Live Feed Reliability Controls */}
            <div className="flex flex-wrap items-center gap-1.5">
              <button
                type="button"
                onClick={() => setLiveRunning((r) => !r)}
                className={`inline-flex items-center gap-1 rounded border px-2 py-1 text-xs font-semibold transition ${
                  liveRunning
                    ? 'border-emerald-500/40 bg-emerald-500/10 text-emerald-700 dark:text-emerald-400'
                    : 'border-slate-200 bg-white text-slate-700 dark:border-[#2a2e39] dark:bg-[#131722] dark:text-slate-300'
                }`}
              >
                {liveRunning ? <Pause className="h-3 w-3" /> : <Play className="h-3 w-3" />}
                {liveRunning ? 'Live' : 'Paused'}
              </button>

              <select
                value={tickIntervalMs}
                onChange={(e) => setTickIntervalMs(Number(e.target.value))}
                aria-label="Live refresh cadence"
                className="font-mono-num rounded border border-slate-200 bg-white px-1.5 py-1 text-xs text-slate-700 dark:border-[#2a2e39] dark:bg-[#131722] dark:text-slate-300"
              >
                <option value={1000}>1.0s</option>
                <option value={600}>600ms</option>
                <option value={200}>200ms</option>
              </select>

              <button
                type="button"
                onClick={handleSimulateOutage}
                className="inline-flex items-center gap-1 rounded border border-amber-500/40 bg-amber-500/10 px-2 py-1 text-xs font-medium text-amber-700 hover:bg-amber-500/20 dark:text-amber-400"
              >
                <AlertTriangle className="h-3 w-3" />
                Simulate Outage
              </button>

              <button
                type="button"
                onClick={handleInjectDuplicate}
                className="inline-flex items-center gap-1 rounded border border-slate-200 bg-white px-2 py-1 text-xs font-medium text-slate-700 hover:bg-slate-100 dark:border-[#2a2e39] dark:bg-[#131722] dark:text-slate-300 dark:hover:bg-[#1e222d]"
              >
                <CopyPlus className="h-3 w-3" />
                Test Dedup
              </button>
            </div>
          </div>

          {/* Fault / Network Cautious / Upload Notice Strip */}
          {(health.state === 'BACKOFF' ||
            health.state === 'STALE' ||
            networkSnap.posture !== 'NET_GREEN' ||
            uploadNotice) && (
            <div
              className={`flex shrink-0 items-center justify-between border-b px-4 py-1.5 text-xs font-medium ${
                health.state === 'STALE' || networkSnap.posture === 'NET_LOCKOUT'
                  ? 'border-red-500/30 bg-red-500/10 text-red-700 dark:text-red-300'
                  : health.state === 'BACKOFF' || networkSnap.posture === 'NET_CAUTIOUS'
                  ? 'border-amber-500/30 bg-amber-500/10 text-amber-800 dark:text-amber-300'
                  : 'border-emerald-500/30 bg-emerald-500/10 text-emerald-700 dark:text-emerald-300'
              }`}
            >
              <span className="font-mono-num">
                {uploadNotice ||
                  (networkSnap.posture !== 'NET_GREEN'
                    ? `${networkSnap.posture} (LIVE BETS HELD · SHADOW ONLY): ${networkSnap.reason} — Source: ${sourceLabel}`
                    : `${health.state}: ${health.lastError} (Jittered backoff active — UI & chart pan/zoom unaffected)`)}
              </span>
            </div>
          )}

          {/* ======================== MAIN WORKSPACE: TOOL RAIL + CANVAS ======================== */}
          <div className="flex min-h-0 flex-1">
            {/* Left Vertical Drawing Toolbar */}
            <aside className="flex w-11 shrink-0 flex-col items-center justify-between border-r border-slate-200 bg-white py-2 dark:border-[#2a2e39] dark:bg-[#131722]">
              <div className="flex flex-col items-center gap-1">
                {(
                  [
                    { id: 'crosshair', icon: Crosshair, title: 'Crosshair & Select (Esc)' },
                    { id: 'trendline', icon: TrendingUp, title: 'Trend Line (2 clicks)' },
                    { id: 'sr_level', icon: Minus, title: 'Horizontal S/R Level (1 click)' },
                    { id: 'sr_zone', icon: Square, title: 'Support/Resistance Zone (2 clicks)' },
                    { id: 'measure', icon: Ruler, title: 'Measure Delta & Rounds' },
                  ] as { id: DrawingToolMode; icon: React.ComponentType<{ className?: string }>; title: string }[]
                ).map((t) => {
                  const Icon = t.icon;
                  const active = toolMode === t.id;
                  return (
                    <button
                      key={t.id}
                      type="button"
                      title={t.title}
                      onClick={() => setToolMode(t.id)}
                      className={`flex h-8 w-8 items-center justify-center rounded transition ${
                        active
                          ? 'bg-blue-600 text-white'
                          : 'text-slate-600 hover:bg-slate-100 dark:text-slate-400 dark:hover:bg-[#1e222d]'
                      }`}
                    >
                      <Icon className="h-4 w-4" />
                    </button>
                  );
                })}

                <div className="my-1.5 h-px w-6 bg-slate-200 dark:bg-[#2a2e39]" />

                <button
                  type="button"
                  title="Magnet Snap to Crash Value"
                  onClick={() => setMagnetSnap((v) => !v)}
                  className={`flex h-8 w-8 items-center justify-center rounded transition ${
                    magnetSnap
                      ? 'bg-blue-500/15 text-blue-600 dark:text-blue-400'
                      : 'text-slate-600 hover:bg-slate-100 dark:text-slate-400 dark:hover:bg-[#1e222d]'
                  }`}
                >
                  <Magnet className="h-4 w-4" />
                </button>

                <button
                  type="button"
                  title={lockDrawings ? 'Unlock Drawings' : 'Lock Drawings'}
                  onClick={() => setLockDrawings((v) => !v)}
                  className={`flex h-8 w-8 items-center justify-center rounded transition ${
                    lockDrawings
                      ? 'bg-amber-500/15 text-amber-600 dark:text-amber-400'
                      : 'text-slate-600 hover:bg-slate-100 dark:text-slate-400 dark:hover:bg-[#1e222d]'
                  }`}
                >
                  {lockDrawings ? <Lock className="h-4 w-4" /> : <Unlock className="h-4 w-4" />}
                </button>

                <button
                  type="button"
                  title={hideDrawings ? 'Show Drawings' : 'Hide Drawings'}
                  onClick={() => setHideDrawings((v) => !v)}
                  className={`flex h-8 w-8 items-center justify-center rounded transition ${
                    hideDrawings
                      ? 'bg-slate-200 text-slate-900 dark:bg-[#2a2e39] dark:text-white'
                      : 'text-slate-600 hover:bg-slate-100 dark:text-slate-400 dark:hover:bg-[#1e222d]'
                  }`}
                >
                  {hideDrawings ? <EyeOff className="h-4 w-4" /> : <Eye className="h-4 w-4" />}
                </button>
              </div>

              <div className="flex flex-col items-center gap-1">
                {selectedDrawingId && (
                  <button
                    type="button"
                    title="Delete Selected Drawing"
                    onClick={() => {
                      setDrawings((prev) => prev.filter((d) => d.id !== selectedDrawingId));
                      setSelectedDrawingId(null);
                    }}
                    className="flex h-8 w-8 items-center justify-center rounded text-red-600 hover:bg-red-500/10 dark:text-red-400"
                  >
                    <Trash2 className="h-4 w-4" />
                  </button>
                )}
                <button
                  type="button"
                  title="Clear All Drawings"
                  onClick={() => {
                    setDrawings([]);
                    setSelectedDrawingId(null);
                  }}
                  className="flex h-8 w-8 items-center justify-center rounded text-slate-500 hover:bg-slate-100 hover:text-red-600 dark:text-slate-400 dark:hover:bg-[#1e222d]"
                >
                  <Trash2 className="h-3.5 w-3.5" />
                </button>
              </div>
            </aside>

            {/* Interactive Canvas Area */}
            <div className="relative min-w-0 flex-1">
              <ChartCanvas
                rows={rows}
                indicators={indicators}
                axisMode={axisMode}
                yScaleMode={yScaleMode}
                autoScale={autoScale}
                onToggleAutoScale={setAutoScale}
                toolMode={toolMode}
                magnetSnap={magnetSnap}
                hideDrawings={hideDrawings}
                lockDrawings={lockDrawings}
                drawings={drawings}
                selectedDrawingId={selectedDrawingId}
                onSelectDrawing={setSelectedDrawingId}
                onAddDrawing={(d) => {
                  setDrawings((prev) => [...prev, d]);
                  setSelectedDrawingId(d.id);
                  setToolMode('crosshair');
                }}
                onUpdateDrawing={(updated) =>
                  setDrawings((prev) => prev.map((d) => (d.id === updated.id ? updated : d)))
                }
                viewCount={viewCount}
                viewVersion={viewVersion}
                onNeedEarlierHistory={handleNeedEarlierHistory}
                dark={dark}
              />
            </div>
          </div>

          {/* ======================== BOTTOM RANGE, SCALE & TELEMETRY BAR ======================== */}
          <footer className="flex h-9 shrink-0 items-center justify-between border-t border-slate-200 bg-white px-3 text-xs dark:border-[#2a2e39] dark:bg-[#131722]">
            {/* Left: Range Presets + Lazy Chunk Button + Scale Toggles */}
            <div className="flex items-center gap-1 overflow-x-auto">
              {[
                { label: '100R', count: 100 },
                { label: '300R', count: 300 },
                { label: '1KR', count: 1000 },
                { label: '5KR', count: 5000 },
                { label: '15KR', count: 15000 },
                { label: 'All', count: -1 },
              ].map((preset) => {
                const active = viewCount === preset.count;
                return (
                  <button
                    key={preset.label}
                    type="button"
                    onClick={() => handleSelectRange(preset.count)}
                    className={`font-mono-num rounded px-2 py-0.5 font-semibold transition ${
                      active
                        ? 'bg-blue-600 text-white'
                        : 'text-slate-600 hover:bg-slate-100 dark:text-slate-400 dark:hover:bg-[#1e222d]'
                    }`}
                  >
                    {preset.label}
                  </button>
                );
              })}

              {health.loadedRows < health.totalAvailableRows && (
                <button
                  type="button"
                  onClick={handleNeedEarlierHistory}
                  className="ml-1 inline-flex items-center gap-1 rounded border border-slate-200 px-2 py-0.5 text-slate-600 hover:bg-slate-100 dark:border-[#2a2e39] dark:text-slate-300 dark:hover:bg-[#1e222d]"
                >
                  <History className="h-3 w-3" />
                  Load Earlier
                </button>
              )}

              <span className="mx-1.5 h-4 w-px bg-slate-200 dark:bg-[#2a2e39]" />

              <button
                type="button"
                title="Toggle Auto Y-Scale (or double-click right axis)"
                onClick={() => setAutoScale((a) => !a)}
                className={`font-mono-num rounded px-2 py-0.5 font-bold ${
                  autoScale
                    ? 'text-blue-600 dark:text-blue-400'
                    : 'text-slate-500 hover:text-slate-800 dark:text-slate-400'
                }`}
              >
                A
              </button>
              <button
                type="button"
                title="Toggle Log / Linear Y-Axis"
                onClick={() => setYScaleMode((m) => (m === 'log' ? 'linear' : 'log'))}
                className={`font-mono-num rounded px-2 py-0.5 font-bold ${
                  yScaleMode === 'log'
                    ? 'text-blue-600 dark:text-blue-400'
                    : 'text-slate-500 hover:text-slate-800 dark:text-slate-400'
                }`}
              >
                L
              </button>
            </div>

            {/* Right: Feed Health, Ring Buffer & Badge Anchor */}
            <div className="font-mono-num hidden items-center gap-2 text-[11px] text-[#526075] dark:text-[#9aa7bd] md:flex">
              <img
                src={COCKPIT_BADGE_SRC}
                alt="Cockpit Anchor"
                onError={(e) => {
                  if (e.currentTarget.src !== COCKPIT_BADGE_FALLBACK_URI) {
                    e.currentTarget.src = COCKPIT_BADGE_FALLBACK_URI;
                  }
                }}
                className="h-4 w-4 rounded-full object-contain"
              />
              <span>
                Buffer {health.loadedRows.toLocaleString()} /{' '}
                {health.totalAvailableRows.toLocaleString()}
              </span>
              <span>·</span>
              <span>Chunks {health.chunkLoads}</span>
              <span>·</span>
              <span>Dedup {health.dedupDropped}</span>
              <span>·</span>
              <span>Reordered {health.reorderedCount}</span>
              <span>·</span>
              <span
                className={`font-semibold ${
                  health.state === 'ONLINE'
                    ? 'text-emerald-600 dark:text-emerald-400'
                    : health.state === 'BACKOFF'
                    ? 'text-amber-600 dark:text-amber-400'
                    : health.state === 'STALE'
                    ? 'text-red-600 dark:text-red-400'
                    : 'text-slate-500'
                }`}
              >
                {health.state}
              </span>
            </div>
          </footer>
        </>
      )}
    </div>
  );
}
