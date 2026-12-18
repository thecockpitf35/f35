import React, { useState } from 'react';
import {
  Activity,
  CheckCircle2,
  Cpu,
  Globe,
  HardDrive,
  KeyRound,
  Lock,
  ShieldAlert,
  ShieldCheck,
  Terminal,
  Unlock,
  UserCheck,
  Wifi,
} from 'lucide-react';
import { NetworkSensorSnapshot, NetworkThresholds } from '../engine/networkGuardian';
import { COCKPIT_BADGE_SRC, COCKPIT_POSTER_SRC } from './SplashScreen';

export interface DesktopResourceConfig {
  dataDir: string;
  diskQuotaMb: number;
  scraperRamCapMb: number;
  uiRamCapMb: number;
  preserveBrowserProfile: boolean;
  autoLoginEnabled: boolean;
}

export interface AuditEntry {
  ts: string;
  actor: string;
  action: string;
}

interface DesktopOpsPanelProps {
  operatorCallsign: string;
  operatorSignedIn: boolean;
  onSignInOperator: (callsign: string, pin: string) => void;
  adminUnlocked: boolean;
  onVerifyMasterKey: (key: string) => boolean;
  onLockAdmin: () => void;
  networkSnap: NetworkSensorSnapshot;
  networkThresholds: NetworkThresholds;
  onUpdateNetworkThresholds: (next: Partial<NetworkThresholds>) => void;
  onToggleSimLag: () => void;
  resourceConfig: DesktopResourceConfig;
  onUpdateResourceConfig: (next: Partial<DesktopResourceConfig>) => void;
  auditLog: AuditEntry[];
}

export const DesktopOpsPanel: React.FC<DesktopOpsPanelProps> = ({
  operatorCallsign,
  operatorSignedIn,
  onSignInOperator,
  adminUnlocked,
  onVerifyMasterKey,
  onLockAdmin,
  networkSnap,
  networkThresholds,
  onUpdateNetworkThresholds,
  onToggleSimLag,
  resourceConfig,
  onUpdateResourceConfig,
  auditLog,
}) => {
  const [callsignInput, setCallsignInput] = useState(operatorCallsign);
  const [pinInput, setPinInput] = useState('');
  const [masterKeyInput, setMasterKeyInput] = useState('');
  const [authNotice, setAuthNotice] = useState('');
  const [adminNotice, setAdminNotice] = useState('');

  const handleOperatorSubmit = (e: React.FormEvent) => {
    e.preventDefault();
    if (!callsignInput.trim() || pinInput.trim().length < 4) {
      setAuthNotice('Enter callsign and at least a 4-character PIN.');
      return;
    }
    onSignInOperator(callsignInput.trim(), pinInput.trim());
    setPinInput('');
    setAuthNotice('Operator profile verified & bound to session.');
  };

  const handleAdminSubmit = (e: React.FormEvent) => {
    e.preventDefault();
    const ok = onVerifyMasterKey(masterKeyInput.trim());
    if (ok) {
      setAdminNotice('Admin Master Key verified — tactical overrides unlocked.');
      setMasterKeyInput('');
    } else {
      setAdminNotice('Invalid Master Key. Default transfer-disk key: COCKPIT-MASTER-153');
    }
  };

  return (
    <div className="h-full overflow-y-auto bg-[#f1f5f9] p-4 text-[#0f172a] dark:bg-[#070d1a] dark:text-[#f1f5f9] sm:p-6">
      <div className="mx-auto max-w-6xl space-y-6">
        {/* Top Packaging & Architecture Hero Card */}
        <div className="grid grid-cols-1 gap-5 rounded-xl border border-[#cbd5e1] bg-white p-5 dark:border-[#1e2d4a] dark:bg-[#0f172a] lg:grid-cols-[1fr_auto]">
          <div className="flex items-start gap-4">
            <img
              src={COCKPIT_BADGE_SRC}
              alt="Desktop Shortcut Badge"
              className="h-16 w-16 shrink-0 rounded-full border-2 border-amber-400/60 bg-[#070d1a] object-contain p-0.5"
            />
            <div>
              <h2 className="font-display-cockpit text-2xl font-extrabold tracking-wide">
                Desktop Packaging, Resource Sandbox & Network Guardian
              </h2>
              <p className="mt-1 text-sm text-slate-600 dark:text-slate-300">
                Replaces the 3 separate VS Code terminals (scraper + chartpro995 + dashboard_server)
                with a single supervised desktop application (`cockpit_launcher.py` / `TheCockpit.exe`)
                bound by a Windows Job Object and the circular F-35 desktop icon.
              </p>
              <div className="font-mono-num mt-3 flex flex-wrap gap-x-5 gap-y-1 text-xs text-slate-500 dark:text-slate-400">
                <span>Binaries: %LOCALAPPDATA%\Programs\TheCockpit</span>
                <span>·</span>
                <span>Live Data: {resourceConfig.dataDir}</span>
                <span>·</span>
                <span>Browser Profile: Persistent (Cache Pruned)</span>
              </div>
            </div>
          </div>

          <div className="flex items-center gap-3 self-center rounded-lg border border-slate-200 bg-slate-50 p-3 dark:border-[#1e2d4a] dark:bg-[#070d1a]">
            <img
              src={COCKPIT_POSTER_SRC}
              alt="Clever Monkey Poster"
              className="h-14 w-24 rounded object-cover"
            />
            <div className="font-mono-num text-xs">
              <div className="font-bold text-amber-600 dark:text-amber-400">Single-Origin Port 3000</div>
              <div className="text-slate-600 dark:text-slate-300">WebView2 / Edge App Shell</div>
              <div className="text-emerald-600 dark:text-emerald-400">Job-Object Auto-Cleanup</div>
            </div>
          </div>
        </div>

        {/* Section 1: Live 4-Sensor Network & Datalink Analyzer */}
        <div className="rounded-xl border border-[#cbd5e1] bg-white p-5 dark:border-[#1e2d4a] dark:bg-[#0f172a]">
          <div className="flex flex-wrap items-center justify-between gap-3 border-b border-slate-200 pb-4 dark:border-[#1e2d4a]">
            <div className="flex items-center gap-2.5">
              <Wifi
                className={`h-5 w-5 ${
                  networkSnap.posture === 'NET_GREEN'
                    ? 'text-emerald-500'
                    : networkSnap.posture === 'NET_CAUTIOUS'
                    ? 'text-amber-500'
                    : 'text-red-500'
                }`}
              />
              <div>
                <h3 className="text-base font-bold">
                  Intelligent Internet & Datalink Strength Analyzer
                </h3>
                <p className="text-xs text-slate-500 dark:text-slate-400">
                  Asymmetric hysteresis (2-tick fast trip · {networkSnap.cleanSecRequired}s +{' '}
                  {networkSnap.cleanRoundsRequired} clean rounds cooldown) prevents hung live bets.
                </p>
              </div>
            </div>

            <div className="flex items-center gap-2">
              <span
                className={`font-mono-num rounded-md px-3 py-1 text-xs font-bold ${
                  networkSnap.posture === 'NET_GREEN'
                    ? 'bg-emerald-500/15 text-emerald-700 dark:text-emerald-300'
                    : networkSnap.posture === 'NET_CAUTIOUS'
                    ? 'bg-amber-500/15 text-amber-700 dark:text-amber-300'
                    : 'bg-red-500/15 text-red-700 dark:text-red-300'
                }`}
              >
                {networkSnap.posture} · Score {networkSnap.score}% ·{' '}
                {networkSnap.liveBetsAllowed ? 'LIVE BETS ARMED' : 'CAUTIOUS HOLD (SHADOW ONLY)'}
              </span>
              <button
                type="button"
                onClick={onToggleSimLag}
                className="rounded-md border border-amber-500/40 bg-amber-500/10 px-3 py-1.5 text-xs font-semibold text-amber-700 hover:bg-amber-500/20 dark:text-amber-300"
              >
                {networkSnap.simulatedLag ? 'Restore Clean Link' : 'Simulate Unstable Net'}
              </button>
            </div>
          </div>

          {/* 4 Live Sensor Cards */}
          <div className="mt-4 grid grid-cols-1 gap-3 sm:grid-cols-2 lg:grid-cols-4">
            <div className="rounded-lg border border-slate-200 bg-slate-50 p-3.5 dark:border-[#1e2d4a] dark:bg-[#070d1a]">
              <div className="flex items-center justify-between text-xs font-semibold text-slate-500 dark:text-slate-400">
                <span>Sensor 1 · Host Latency</span>
                <Globe className="h-3.5 w-3.5 text-sky-500" />
              </div>
              <div className="font-mono-num mt-1.5 text-xl font-bold">
                {networkSnap.rttEwmaMs} ms
              </div>
              <div className="font-mono-num mt-1 text-[11px] text-slate-500 dark:text-slate-400">
                P95 Jitter {networkSnap.jitterP95Ms}ms · Loss {networkSnap.packetLossPct}%
              </div>
            </div>

            <div className="rounded-lg border border-slate-200 bg-slate-50 p-3.5 dark:border-[#1e2d4a] dark:bg-[#070d1a]">
              <div className="flex items-center justify-between text-xs font-semibold text-slate-500 dark:text-slate-400">
                <span>Sensor 2 · DOM & Frame Lag</span>
                <Activity className="h-3.5 w-3.5 text-emerald-500" />
              </div>
              <div className="font-mono-num mt-1.5 text-xl font-bold">
                {networkSnap.domFrameMs} ms
              </div>
              <div className="font-mono-num mt-1 text-[11px] text-slate-500 dark:text-slate-400">
                rAF paint cadence · Button & WS lock check
              </div>
            </div>

            <div className="rounded-lg border border-slate-200 bg-slate-50 p-3.5 dark:border-[#1e2d4a] dark:bg-[#070d1a]">
              <div className="flex items-center justify-between text-xs font-semibold text-slate-500 dark:text-slate-400">
                <span>Sensor 3 · Feed Heartbeat</span>
                <ShieldCheck className="h-3.5 w-3.5 text-amber-500" />
              </div>
              <div className="font-mono-num mt-1.5 text-xl font-bold">
                {networkSnap.feedState}
              </div>
              <div className="font-mono-num mt-1 text-[11px] text-slate-500 dark:text-slate-400">
                Last tick {(networkSnap.feedAgeMs / 1000).toFixed(1)}s ago
              </div>
            </div>

            <div className="rounded-lg border border-slate-200 bg-slate-50 p-3.5 dark:border-[#1e2d4a] dark:bg-[#070d1a]">
              <div className="flex items-center justify-between text-xs font-semibold text-slate-500 dark:text-slate-400">
                <span>Sensor 4 · Link Strength</span>
                <Wifi className="h-3.5 w-3.5 text-sky-500" />
              </div>
              <div className="font-mono-num mt-1.5 text-xl font-bold">
                {networkSnap.downlinkMbps !== null
                  ? `${networkSnap.downlinkMbps.toFixed(1)} Mbps`
                  : networkSnap.navigatorOnline
                  ? 'Link UP'
                  : 'OFFLINE'}
              </div>
              <div className="font-mono-num mt-1 text-[11px] text-slate-500 dark:text-slate-400">
                Profile: {networkSnap.effectiveType.toUpperCase()} · Clean{' '}
                {networkSnap.cleanSec}s/{networkSnap.cleanSecRequired}s
              </div>
            </div>
          </div>

          <div className="font-mono-num mt-3 rounded-lg border border-slate-200 bg-slate-50 px-3 py-2 text-xs text-slate-700 dark:border-[#1e2d4a] dark:bg-[#070d1a] dark:text-slate-300">
            Execution Verdict: {networkSnap.reason}
          </div>
        </div>

        {/* Section 2: First-Run Operator Setup & Admin Override (Master Key) */}
        <div className="grid grid-cols-1 gap-5 lg:grid-cols-2">
          {/* Operator Login Card */}
          <form
            onSubmit={handleOperatorSubmit}
            className="rounded-xl border border-[#cbd5e1] bg-white p-5 dark:border-[#1e2d4a] dark:bg-[#0f172a]"
          >
            <div className="flex items-center justify-between">
              <div className="flex items-center gap-2">
                <UserCheck className="h-5 w-5 text-sky-500" />
                <h3 className="text-base font-bold">Operator Setup & Persistent Auto-Login</h3>
              </div>
              <span
                className={`font-mono-num text-xs font-bold ${
                  operatorSignedIn ? 'text-emerald-500' : 'text-amber-500'
                }`}
              >
                {operatorSignedIn ? 'VERIFIED' : 'SETUP REQUIRED'}
              </span>
            </div>

            <p className="mt-1 text-xs text-slate-500 dark:text-slate-400">
              Runs once after copying from an authorized transfer disk (`python cockpit_launcher.py --setup`).
              Site credentials are encrypted via Windows DPAPI and browser profile cookies are preserved.
            </p>

            <div className="mt-4 grid grid-cols-1 gap-3 sm:grid-cols-2">
              <label className="text-xs font-semibold">
                Operator Callsign
                <input
                  type="text"
                  value={callsignInput}
                  onChange={(e) => setCallsignInput(e.target.value)}
                  className="mt-1 w-full rounded-md border border-slate-300 bg-slate-50 px-3 py-1.5 text-sm dark:border-[#1e2d4a] dark:bg-[#070d1a]"
                />
              </label>

              <label className="text-xs font-semibold">
                Operator PIN / Password
                <input
                  type="password"
                  placeholder="Min 4 chars"
                  value={pinInput}
                  onChange={(e) => setPinInput(e.target.value)}
                  className="mt-1 w-full rounded-md border border-slate-300 bg-slate-50 px-3 py-1.5 text-sm dark:border-[#1e2d4a] dark:bg-[#070d1a]"
                />
              </label>
            </div>

            <div className="mt-4 flex flex-wrap items-center justify-between gap-3">
              <button
                type="submit"
                className="rounded-md bg-blue-600 px-4 py-1.5 text-xs font-bold text-white hover:bg-blue-700"
              >
                Authenticate / Update Operator
              </button>
              {authNotice && (
                <span className="font-mono-num text-xs text-emerald-600 dark:text-emerald-400">
                  {authNotice}
                </span>
              )}
            </div>
          </form>

          {/* Admin Master Key Override Card */}
          <form
            onSubmit={handleAdminSubmit}
            className="rounded-xl border border-[#cbd5e1] bg-white p-5 dark:border-[#1e2d4a] dark:bg-[#0f172a]"
          >
            <div className="flex items-center justify-between">
              <div className="flex items-center gap-2">
                <KeyRound className="h-5 w-5 text-amber-500" />
                <h3 className="text-base font-bold">Admin Override (Master Key Vault)</h3>
              </div>
              {adminUnlocked ? (
                <button
                  type="button"
                  onClick={onLockAdmin}
                  className="inline-flex items-center gap-1 rounded border border-amber-500/40 bg-amber-500/15 px-2.5 py-1 text-xs font-bold text-amber-600 dark:text-amber-300"
                >
                  <Unlock className="h-3.5 w-3.5" />
                  Lock Admin Session
                </button>
              ) : (
                <span className="inline-flex items-center gap-1 font-mono-num text-xs font-bold text-slate-500">
                  <Lock className="h-3.5 w-3.5" />
                  LOCKED
                </span>
              )}
            </div>

            <p className="mt-1 text-xs text-slate-500 dark:text-slate-400">
              Master Key unlocks RAM allocations, %LOCALAPPDATA% disk quota overrides, and Network
              Cautious latency triggers. In Python desktop mode, keys verify against salted PBKDF2-HMAC-SHA256.
            </p>

            <div className="mt-4 flex flex-wrap gap-2">
              <input
                type="password"
                placeholder="Enter Master Key (e.g. COCKPIT-MASTER-153)"
                value={masterKeyInput}
                onChange={(e) => setMasterKeyInput(e.target.value)}
                disabled={adminUnlocked}
                className="font-mono-num min-w-[240px] flex-1 rounded-md border border-slate-300 bg-slate-50 px-3 py-1.5 text-sm disabled:opacity-60 dark:border-[#1e2d4a] dark:bg-[#070d1a]"
              />
              {!adminUnlocked && (
                <button
                  type="submit"
                  className="rounded-md bg-amber-500 px-4 py-1.5 text-xs font-bold text-slate-950 hover:bg-amber-400"
                >
                  Verify Master Key
                </button>
              )}
            </div>

            {adminNotice && (
              <div className="font-mono-num mt-2 text-xs text-amber-600 dark:text-amber-400">
                {adminNotice}
              </div>
            )}
          </form>
        </div>

        {/* Section 3: Admin-Gated Resource & Network Controls */}
        <div className="rounded-xl border border-[#cbd5e1] bg-white p-5 dark:border-[#1e2d4a] dark:bg-[#0f172a]">
          <div className="flex items-center justify-between border-b border-slate-200 pb-3 dark:border-[#1e2d4a]">
            <div className="flex items-center gap-2">
              <Cpu className="h-5 w-5 text-sky-500" />
              <h3 className="text-base font-bold">
                Disk Quota, RAM Allocation & Cautious Mode Controls
              </h3>
            </div>
            {!adminUnlocked && (
              <span className="inline-flex items-center gap-1 text-xs font-semibold text-amber-600 dark:text-amber-400">
                <ShieldAlert className="h-4 w-4" />
                Verify Master Key above to modify live thresholds
              </span>
            )}
          </div>

          <div className="mt-4 grid grid-cols-1 gap-4 sm:grid-cols-2 lg:grid-cols-4">
            <label className="text-xs font-semibold">
              <span className="flex items-center gap-1.5 text-slate-600 dark:text-slate-300">
                <HardDrive className="h-3.5 w-3.5 text-amber-500" />
                Disk Quota Cap (MB)
              </span>
              <input
                type="number"
                disabled={!adminUnlocked}
                value={resourceConfig.diskQuotaMb}
                onChange={(e) =>
                  onUpdateResourceConfig({ diskQuotaMb: Math.max(1024, Number(e.target.value)) })
                }
                className="font-mono-num mt-1 w-full rounded border border-slate-300 bg-slate-50 px-2.5 py-1.5 text-sm disabled:opacity-60 dark:border-[#1e2d4a] dark:bg-[#070d1a]"
              />
            </label>

            <label className="text-xs font-semibold">
              <span className="flex items-center gap-1.5 text-slate-600 dark:text-slate-300">
                <Cpu className="h-3.5 w-3.5 text-sky-500" />
                Scraper RAM Cap (MB)
              </span>
              <input
                type="number"
                disabled={!adminUnlocked}
                value={resourceConfig.scraperRamCapMb}
                onChange={(e) =>
                  onUpdateResourceConfig({ scraperRamCapMb: Math.max(600, Number(e.target.value)) })
                }
                className="font-mono-num mt-1 w-full rounded border border-slate-300 bg-slate-50 px-2.5 py-1.5 text-sm disabled:opacity-60 dark:border-[#1e2d4a] dark:bg-[#070d1a]"
              />
            </label>

            <label className="text-xs font-semibold">
              <span className="flex items-center gap-1.5 text-slate-600 dark:text-slate-300">
                <Wifi className="h-3.5 w-3.5 text-amber-500" />
                Cautious RTT Limit (ms)
              </span>
              <input
                type="number"
                disabled={!adminUnlocked}
                value={networkThresholds.cautiousRttMs}
                onChange={(e) =>
                  onUpdateNetworkThresholds({ cautiousRttMs: Math.max(80, Number(e.target.value)) })
                }
                className="font-mono-num mt-1 w-full rounded border border-slate-300 bg-slate-50 px-2.5 py-1.5 text-sm disabled:opacity-60 dark:border-[#1e2d4a] dark:bg-[#070d1a]"
              />
            </label>

            <label className="text-xs font-semibold">
              <span className="flex items-center gap-1.5 text-slate-600 dark:text-slate-300">
                <CheckCircle2 className="h-3.5 w-3.5 text-emerald-500" />
                Recovery Cooldown (sec)
              </span>
              <input
                type="number"
                disabled={!adminUnlocked}
                value={networkThresholds.recoveryCleanSec}
                onChange={(e) =>
                  onUpdateNetworkThresholds({ recoveryCleanSec: Math.max(5, Number(e.target.value)) })
                }
                className="font-mono-num mt-1 w-full rounded border border-slate-300 bg-slate-50 px-2.5 py-1.5 text-sm disabled:opacity-60 dark:border-[#1e2d4a] dark:bg-[#070d1a]"
              />
            </label>
          </div>

          <div className="mt-4 flex flex-wrap gap-6 text-xs font-semibold">
            <label className="flex items-center gap-2">
              <input
                type="checkbox"
                disabled={!adminUnlocked}
                checked={resourceConfig.preserveBrowserProfile}
                onChange={(e) =>
                  onUpdateResourceConfig({ preserveBrowserProfile: e.target.checked })
                }
              />
              Preserve Chromium Cookies Across Cache Prunes
            </label>
            <label className="flex items-center gap-2">
              <input
                type="checkbox"
                disabled={!adminUnlocked}
                checked={resourceConfig.autoLoginEnabled}
                onChange={(e) => onUpdateResourceConfig({ autoLoginEnabled: e.target.checked })}
              />
              Enable DPAPI Site Auto-Login (Pause for OTP/Verification)
            </label>
          </div>

          {/* Packaging Command & Audit Log */}
          <div className="mt-5 grid grid-cols-1 gap-4 lg:grid-cols-2">
            <div className="rounded-lg border border-slate-200 bg-slate-50 p-3 dark:border-[#1e2d4a] dark:bg-[#070d1a]">
              <div className="flex items-center gap-1.5 text-xs font-bold text-slate-600 dark:text-slate-300">
                <Terminal className="h-3.5 w-3.5 text-sky-500" />
                Single-App Packaging & Launch Commands
              </div>
              <pre className="font-mono-num mt-2 overflow-x-auto text-[11px] leading-relaxed text-slate-700 dark:text-slate-300">
{`python cockpit_launcher.py --setup
python cockpit_launcher.py --scraper ..\\scraper.py --dashboard-server ..\\dashboard_server.py
python build_desktop_app.py   # Builds TheCockpit.exe + cockpit_badge.ico`}
              </pre>
            </div>

            <div className="rounded-lg border border-slate-200 bg-slate-50 p-3 dark:border-[#1e2d4a] dark:bg-[#070d1a]">
              <div className="text-xs font-bold text-slate-600 dark:text-slate-300">
                Security & Override Audit Log
              </div>
              <div className="font-mono-num mt-2 max-h-24 space-y-1 overflow-y-auto text-[11px] text-slate-600 dark:text-slate-400">
                {auditLog.slice(0, 6).map((entry, idx) => (
                  <div key={idx}>
                    [{entry.ts}] {entry.actor}: {entry.action}
                  </div>
                ))}
              </div>
            </div>
          </div>
        </div>
      </div>
    </div>
  );
};
