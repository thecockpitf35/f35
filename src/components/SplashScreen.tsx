import React, { useEffect, useRef, useState } from 'react';
import {
  ArrowRight,
  CheckCircle2,
  Loader2,
  Radio,
  Volume2,
  VolumeX,
} from 'lucide-react';
import {
  CockpitSplashAudioEngine,
  LS_SPLASH_MUTED,
  PILOT_STAGE_SPECS,
  PilotCueStage,
} from '../engine/cockpitAudio';

export const COCKPIT_BADGE_SRC =
  '/assets/aistudio/The_Cockpit_Armageddon_Trading_Badge_Updated_d97c5d81.png';

export const COCKPIT_BACKDROP_SRC = '/assets/aistudio/image_4ce459cf.png';

export const COCKPIT_BADGE_FALLBACK_URI =
  'data:image/svg+xml;utf8,' +
  encodeURIComponent(
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 240 240">' +
      '<defs><radialGradient id="g" cx="50%" cy="42%" r="58%">' +
      '<stop offset="0%" stop-color="#1d4ed8"/><stop offset="65%" stop-color="#0b152b"/>' +
      '<stop offset="100%" stop-color="#050914"/></radialGradient>' +
      '<linearGradient id="rim" x1="0%" y1="0%" x2="100%" y2="100%">' +
      '<stop offset="0%" stop-color="#fbbf24"/><stop offset="50%" stop-color="#f59e0b"/>' +
      '<stop offset="100%" stop-color="#38bdf8"/></linearGradient></defs>' +
      '<circle cx="120" cy="120" r="114" fill="url(#g)" stroke="url(#rim)" stroke-width="5"/>' +
      '<circle cx="120" cy="120" r="96" fill="none" stroke="rgba(56,189,248,0.28)" stroke-width="1.5"/>' +
      '<path d="M120 34 L136 92 L192 122 L136 130 L124 166 L146 184 L120 176 L94 184 L116 166 L104 130 L48 122 L104 92 Z" ' +
      'fill="#e2e8f0" stroke="#38bdf8" stroke-width="2"/>' +
      '<circle cx="120" cy="120" r="16" fill="none" stroke="#fbbf24" stroke-width="2.5"/>' +
      '<line x1="120" y1="98" x2="120" y2="142" stroke="#fbbf24" stroke-width="2"/>' +
      '<line x1="98" y1="120" x2="142" y2="120" stroke="#fbbf24" stroke-width="2"/>' +
      '</svg>'
  );

interface SplashScreenProps {
  loadedRows: number;
  totalRows: number;
  dark: boolean;
  onComplete: () => void;
}

interface BootStage {
  label: string;
  detail: string;
  thresholdPct: number;
  audioStage: PilotCueStage;
}

const BOOT_STAGES: BootStage[] = [
  {
    label: 'Ring-Buffer & Archive Indexer',
    detail: 'Tail-first 50,000-round archive index & deduplication ledger',
    thresholdPct: 35,
    audioStage: 1,
  },
  {
    label: 'Indicator Warm-Up & Target Lock',
    detail: 'Calibrating Wilder RSI, MACD (12/26/9), and SHTC gap residuals',
    thresholdPct: 68,
    audioStage: 1,
  },
  {
    label: 'Weapons Clearance & Canvas Sync',
    detail: 'Synchronizing cursor-anchored zoom & non-glare contrast tokens',
    thresholdPct: 94,
    audioStage: 2,
  },
  {
    label: 'Live Telemetry Strike Ready',
    detail: 'Launching incremental dirty-gated cockpit loop',
    thresholdPct: 100,
    audioStage: 3,
  },
];

export const SplashScreen: React.FC<SplashScreenProps> = ({
  loadedRows,
  totalRows,
  dark,
  onComplete,
}) => {
  const [progress, setProgress] = useState(20);
  const [fadingOut, setFadingOut] = useState(false);
  const [badgeSrc, setBadgeSrc] = useState(COCKPIT_BADGE_SRC);
  const [backdropReady, setBackdropReady] = useState(true);
  const [muted, setMuted] = useState<boolean>(() => {
    try {
      return localStorage.getItem(LS_SPLASH_MUTED) === '1';
    } catch {
      return false;
    }
  });
  const [audioUnlocked, setAudioUnlocked] = useState(true);
  const audioRef = useRef<CockpitSplashAudioEngine | null>(null);

  if (!audioRef.current) {
    audioRef.current = new CockpitSplashAudioEngine(muted, (unlocked) => {
      setAudioUnlocked(unlocked);
    });
  }

  useEffect(() => {
    const unbind = audioRef.current?.bindGestureUnlock();
    return () => {
      unbind?.();
    };
  }, []);

  useEffect(() => {
    const start = performance.now();
    const totalDuration = 2100;
    let raf = 0;

    const step = (now: number) => {
      const elapsed = now - start;
      const pct = Math.min(100, Math.round(20 + (elapsed / totalDuration) * 80));
      setProgress(pct);
      if (pct < 100) {
        raf = requestAnimationFrame(step);
      } else {
        setFadingOut(true);
      }
    };

    raf = requestAnimationFrame(step);
    return () => cancelAnimationFrame(raf);
  }, []);

  const activeStage =
    BOOT_STAGES.find((s) => progress <= s.thresholdPct) ?? BOOT_STAGES[BOOT_STAGES.length - 1];

  useEffect(() => {
    const stageNum: PilotCueStage =
      progress >= 100 ? 3 : progress >= 78 ? 2 : 1;
    audioRef.current?.triggerStage(stageNum);
  }, [progress]);

  useEffect(() => {
    if (!fadingOut) return;
    const t = window.setTimeout(onComplete, 260);
    return () => window.clearTimeout(t);
  }, [fadingOut, onComplete]);

  const handleToggleMute = () => {
    const next = !muted;
    setMuted(next);
    audioRef.current?.setMuted(next);
    if (!next) {
      const stageNum: PilotCueStage =
        progress >= 100 ? 3 : progress >= 78 ? 2 : 1;
      audioRef.current?.triggerStage(stageNum);
    }
  };

  const handleEnterCockpit = () => {
    audioRef.current?.triggerStage(3);
    onComplete();
  };

  const currentComms =
    PILOT_STAGE_SPECS[progress >= 100 ? 3 : progress >= 78 ? 2 : 1];

  return (
    <div
      className={`fixed inset-0 z-50 flex flex-col items-center justify-center overflow-hidden px-4 py-6 transition-opacity duration-200 sm:px-6 ${
        fadingOut ? 'pointer-events-none opacity-0' : 'opacity-100'
      } ${dark ? 'bg-[#080d18] text-[#e4e9f2]' : 'bg-[#0e172a] text-[#e4e9f2]'}`}
    >
      {/* Full-Screen Atmospheric F-35 / Carrier / Pilot Backdrop */}
      {backdropReady && (
        <img
          src={COCKPIT_BACKDROP_SRC}
          alt="The Cockpit F-35 Carrier Backdrop"
          onError={() => setBackdropReady(false)}
          className="pointer-events-none absolute inset-0 h-full w-full scale-[1.02] object-cover object-center select-none"
        />
      )}

      {/* Calibrated Contrast Scrims for Dark & Light Theme Harmony */}
      <div
        className={`pointer-events-none absolute inset-0 ${
          dark
            ? 'bg-[radial-gradient(circle_at_50%_35%,rgba(14,23,44,0.42)_0%,rgba(7,12,24,0.82)_66%,rgba(4,7,15,0.94)_100%)]'
            : 'bg-[radial-gradient(circle_at_50%_35%,rgba(226,232,240,0.22)_0%,rgba(15,23,42,0.72)_62%,rgba(9,14,28,0.9)_100%)]'
        }`}
      />

      {/* Frosted Obsidian Cockpit Launch Card */}
      <div
        className={`relative z-10 w-full max-w-lg rounded-2xl border p-6 shadow-[0_24px_64px_rgba(0,0,0,0.68)] backdrop-blur-md sm:p-8 ${
          dark
            ? 'border-amber-400/35 bg-[#0c1322]/84 text-[#e8eef8]'
            : 'border-amber-300/45 bg-[#121c30]/82 text-[#f1f5f9]'
        }`}
      >
        {/* Circular Primary System Badge + Exact Vertical Text Stack */}
        <div className="flex flex-col items-center text-center">
          <div className="relative flex h-40 w-40 items-center justify-center rounded-full border-2 border-amber-400/55 bg-[#080e1c]/95 p-1.5 shadow-[0_0_38px_rgba(37,99,235,0.34),0_0_18px_rgba(245,158,11,0.2)] sm:h-44 sm:w-44">
            <img
              src={badgeSrc}
              alt="The Cockpit Armageddon v15.3 Primary Badge"
              onError={() => {
                if (badgeSrc !== COCKPIT_BADGE_FALLBACK_URI) {
                  setBadgeSrc(COCKPIT_BADGE_FALLBACK_URI);
                }
              }}
              className="h-full w-full rounded-full object-contain"
            />
          </div>

          {/* 1. Primary System Title */}
          <h1 className="mt-4 text-2xl font-black tracking-[0.08em] text-white drop-shadow-[0_2px_10px_rgba(0,0,0,0.7)] sm:text-[28px]">
            THE COCKPIT
          </h1>

          {/* 2. System Motto */}
          <p className="mt-1 text-xs font-extrabold tracking-[0.18em] text-amber-400 drop-shadow-[0_1px_8px_rgba(245,158,11,0.3)] sm:text-[13px]">
            WE LOCK, WE STRIKE, IT NEVER ESCAPES.
          </p>

          {/* 3. Explicit Version Number / Label */}
          <p className="mt-1.5 text-[11px] font-semibold uppercase tracking-[0.14em] text-slate-300">
            Armageddon v15.3 · Version 15.3
          </p>
        </div>

        {/* 4. Initialization Status & Progress */}
        <div className="mt-5 space-y-3">
          <div className="flex items-center justify-between text-xs">
            <span className="font-semibold text-slate-100">{activeStage.label}</span>
            <span className="font-mono-num font-bold text-sky-400">{progress}%</span>
          </div>

          <div className="h-2 w-full overflow-hidden rounded-full bg-slate-800/90">
            <div
              className="h-full rounded-full bg-gradient-to-r from-blue-600 via-sky-400 to-amber-400 transition-[width] duration-75"
              style={{ width: `${progress}%` }}
            />
          </div>

          <div className="text-xs leading-relaxed text-slate-300">
            {activeStage.detail} ·{' '}
            <span className="font-mono-num font-semibold text-sky-300">
              {loadedRows.toLocaleString()} / {totalRows.toLocaleString()} rounds
            </span>
          </div>

          {/* Staged Fighter-Pilot Radio Comms Strip */}
          <div className="rounded-lg border border-sky-400/25 bg-[#070d1b]/80 px-3 py-2.5">
            <div className="flex items-center justify-between gap-2 text-[10px] font-bold uppercase tracking-wider text-sky-400">
              <span className="inline-flex items-center gap-1.5">
                <Radio className="h-3 w-3 animate-pulse" />
                {currentComms.callsign}
              </span>
              <span className="text-slate-400">
                {muted
                  ? 'MUTED'
                  : !audioUnlocked
                  ? 'CLICK TO UNLOCK AUDIO'
                  : 'RADIO ACTIVE'}
              </span>
            </div>
            <div className="mt-1 font-mono-num text-[11px] text-sky-100">
              {currentComms.transcript}
            </div>
          </div>

          {/* Compact Stage Checklist */}
          <div className="grid grid-cols-1 gap-1.5 rounded-lg border border-slate-700/70 bg-[#091020]/75 p-3 text-xs sm:grid-cols-2">
            {BOOT_STAGES.map((stage) => {
              const done = progress >= stage.thresholdPct;
              return (
                <div key={stage.label} className="flex items-center gap-2">
                  {done ? (
                    <CheckCircle2 className="h-3.5 w-3.5 shrink-0 text-emerald-400" />
                  ) : (
                    <Loader2 className="h-3.5 w-3.5 shrink-0 animate-spin text-sky-400" />
                  )}
                  <span
                    className={`truncate ${
                      done ? 'font-semibold text-white' : 'text-slate-300'
                    }`}
                  >
                    {stage.label}
                  </span>
                </div>
              );
            })}
          </div>
        </div>

        {/* Footer Controls: Audio Mute Toggle + 0ms Enter Cockpit */}
        <div className="mt-5 flex items-center justify-between gap-3">
          <button
            type="button"
            onClick={handleToggleMute}
            className="inline-flex items-center gap-1.5 rounded-md border border-slate-600/70 bg-slate-900/80 px-3 py-1.5 text-xs font-semibold text-slate-200 transition hover:border-slate-500 hover:bg-slate-800"
          >
            {muted ? (
              <VolumeX className="h-3.5 w-3.5 text-rose-400" />
            ) : (
              <Volume2 className="h-3.5 w-3.5 text-sky-400" />
            )}
            {muted ? 'Radio Audio: OFF' : 'Radio Audio: ON'}
          </button>

          <button
            type="button"
            onClick={handleEnterCockpit}
            className="inline-flex items-center gap-1.5 rounded-md bg-blue-600 px-4 py-1.5 text-xs font-bold text-white shadow-[0_4px_16px_rgba(37,99,235,0.45)] transition hover:bg-blue-500"
          >
            Enter Cockpit
            <ArrowRight className="h-3.5 w-3.5" />
          </button>
        </div>
      </div>
    </div>
  );
};
