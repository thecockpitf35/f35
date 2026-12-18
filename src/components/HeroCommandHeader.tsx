import React from 'react';
import {
  Crosshair,
  ShieldAlert,
  ShieldCheck,
  Wifi,
  WifiOff,
  Lock,
  Unlock,
} from 'lucide-react';
import { RoundTick } from '../types/chart';
import { NetworkSensorSnapshot } from '../engine/networkGuardian';
import { COCKPIT_POSTER_SRC } from './SplashScreen';

interface HeroCommandHeaderProps {
  latestTick: RoundTick | null;
  networkSnap: NetworkSensorSnapshot;
  operatorCallsign: string;
  adminUnlocked: boolean;
  onInspectNetwork: () => void;
  onOpenAdminModal: () => void;
  onToggleSimLag: () => void;
}

export const HeroCommandHeader: React.FC<HeroCommandHeaderProps> = ({
  latestTick,
  networkSnap,
  operatorCallsign,
  adminUnlocked,
  onInspectNetwork,
  onOpenAdminModal,
  onToggleSimLag,
}) => {
  const latestCrash = latestTick?.crash ?? 1.0;
  const intercepted = latestCrash >= 1.95;

  const isNetGreen = networkSnap.posture === 'NET_GREEN';
  const isNetCautious = networkSnap.posture === 'NET_CAUTIOUS';

  const interceptHeadline = !isNetGreen
    ? 'Live Execution Held — Shadow Mode Active'
    : intercepted
    ? `Target Intercepted at ${latestCrash.toFixed(2)}x`
    : `Tracking Aviator (${latestCrash.toFixed(2)}x) · Armed 1.95x`;

  return (
    <section
      aria-label="Clever Monkey Tactical Intercept Header"
      className="relative shrink-0 overflow-hidden border-b border-[#cbd5e1] bg-[#0a1326] text-[#f1f5f9] dark:border-[#1e2d4a] dark:bg-[#070d1a]"
    >
      {/* Subtle atmospheric poster wash behind right edge — calibrated dark scrim for 4.5:1+ text clarity */}
      <div
        className="pointer-events-none absolute inset-y-0 right-0 w-2/3 opacity-20"
        style={{
          backgroundImage: `url('${COCKPIT_POSTER_SRC}')`,
          backgroundSize: 'cover',
          backgroundPosition: 'right 18%',
        }}
      />
      <div className="pointer-events-none absolute inset-0 bg-gradient-to-r from-[#070d1a] via-[#091224]/95 to-[#091224]/82" />

      <div className="relative z-10 flex flex-wrap items-center justify-between gap-3 px-4 py-2">
        {/* Left: Hero Pilot Portrait + Poster Brand Callout */}
        <div className="flex min-w-0 items-center gap-3">
          <div className="relative h-12 w-20 shrink-0 overflow-hidden rounded-lg border border-amber-400/50 bg-[#050914] shadow-sm">
            <img
              src={COCKPIT_POSTER_SRC}
              alt="Clever Monkey F-35 Pilot"
              className="h-full w-full object-cover object-[76%_18%] scale-125"
            />
          </div>

          <div className="min-w-0">
            <div className="flex items-center gap-2">
              <span className="font-display-cockpit text-lg font-extrabold tracking-wider text-white">
                CLEVER MONKEY INTERCEPT WING
              </span>
              <span className="font-mono-num text-xs font-semibold text-amber-400">
                P1 1.95x · T6/M9/C5
              </span>
            </div>
            <div className="font-mono-num truncate text-[11px] text-slate-300">
              WE LOCK. WE STRIKE. IT NEVER ESCAPES · Vault Shield 50% · Pilot: {operatorCallsign}
            </div>
          </div>
        </div>

        {/* Center: Live Target Lock vs Escaping Aviator State */}
        <div className="flex items-center gap-3 rounded-lg border border-sky-400/25 bg-[#0b152a]/90 px-3 py-1.5">
          {!isNetGreen ? (
            <ShieldAlert className="h-4 w-4 shrink-0 text-amber-400" />
          ) : (
            <Crosshair
              className={`h-4 w-4 shrink-0 ${
                intercepted ? 'text-emerald-400' : 'text-[#00d2ff]'
              }`}
            />
          )}
          <div className="leading-tight">
            <div
              className={`font-mono-num text-xs font-bold ${
                !isNetGreen
                  ? 'text-amber-300'
                  : intercepted
                  ? 'text-emerald-400'
                  : 'text-[#00d2ff]'
              }`}
            >
              {interceptHeadline}
            </div>
            <div className="font-mono-num text-[10px] text-slate-400">
              {!isNetGreen
                ? networkSnap.reason
                : `Round #${latestTick ? latestTick.roundIdx.toLocaleString() : '—'} · Bets Authorized`}
            </div>
          </div>
        </div>

        {/* Right: 4-Sensor Network Health Gate & Admin Override Trigger */}
        <div className="flex flex-wrap items-center gap-2">
          <button
            type="button"
            onClick={onInspectNetwork}
            title="Inspect 4-Sensor Network & Datalink Health"
            className={`flex items-center gap-2 rounded-lg border px-2.5 py-1.5 text-left text-xs transition ${
              isNetGreen
                ? 'border-emerald-500/40 bg-emerald-500/10 text-emerald-300 hover:bg-emerald-500/20'
                : isNetCautious
                ? 'border-amber-400/50 bg-amber-500/15 text-amber-300 hover:bg-amber-500/25'
                : 'border-red-500/50 bg-red-500/15 text-red-300 hover:bg-red-500/25'
            }`}
          >
            {networkSnap.posture === 'NET_LOCKOUT' ? (
              <WifiOff className="h-3.5 w-3.5 shrink-0" />
            ) : (
              <Wifi className="h-3.5 w-3.5 shrink-0" />
            )}
            <div className="font-mono-num leading-tight">
              <div className="font-bold">
                {networkSnap.posture} · {networkSnap.score}%
              </div>
              <div className="text-[10px] opacity-85">
                RTT {networkSnap.rttEwmaMs}ms · Jitter {networkSnap.jitterP95Ms}ms
              </div>
            </div>
          </button>

          <button
            type="button"
            onClick={onToggleSimLag}
            className={`rounded-lg border px-2.5 py-1.5 text-xs font-semibold transition ${
              networkSnap.simulatedLag
                ? 'border-amber-400 bg-amber-500/20 text-amber-200'
                : 'border-slate-600/80 bg-slate-800/70 text-slate-200 hover:bg-slate-700/80'
            }`}
          >
            {networkSnap.simulatedLag ? 'Clear Lag Test' : 'Test Weak Net'}
          </button>

          <button
            type="button"
            onClick={onOpenAdminModal}
            className={`inline-flex items-center gap-1.5 rounded-lg border px-2.5 py-1.5 text-xs font-semibold transition ${
              adminUnlocked
                ? 'border-amber-400/60 bg-amber-500/15 text-amber-300'
                : 'border-slate-600/80 bg-slate-800/70 text-slate-200 hover:bg-slate-700/80'
            }`}
          >
            {adminUnlocked ? (
              <>
                <Unlock className="h-3.5 w-3.5 text-amber-400" />
                <span>Admin Active</span>
              </>
            ) : (
              <>
                <Lock className="h-3.5 w-3.5 text-slate-300" />
                <span>Admin Key</span>
              </>
            )}
          </button>

          <div className="hidden items-center gap-1.5 pl-1 text-[11px] font-semibold xl:flex">
            <ShieldCheck
              className={`h-4 w-4 ${isNetGreen ? 'text-emerald-400' : 'text-amber-400'}`}
            />
            <span className={isNetGreen ? 'text-emerald-300' : 'text-amber-300'}>
              {isNetGreen ? 'Live Armed' : 'Shadow Held'}
            </span>
          </div>
        </div>
      </div>
    </section>
  );
};
