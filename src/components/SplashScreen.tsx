import React, { useEffect, useRef, useState } from 'react';
import {
  ArrowRight,
  CheckCircle2,
  Cpu,
  HardDrive,
  Loader2,
  Radio,
  ShieldCheck,
  Volume2,
  VolumeX,
  Wifi,
} from 'lucide-react';
import {
  CockpitSplashAudioEngine,
  LS_SPLASH_MUTED,
  PILOT_STAGE_SPECS,
  PilotCueStage,
} from '../engine/cockpitAudio';
import { NetworkSensorSnapshot } from '../engine/networkGuardian';

export const COCKPIT_BADGE_SRC =
  '/assets/aistudio/The_Cockpit_Armageddon_Trading_Badge_Updated_d97c5d81.png';

export const COCKPIT_POSTER_SRC =
  '/assets/aistudio/The_Clever_Monkey_Cockpit_Poster-3_65074e95.png';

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
  networkSnap: NetworkSensorSnapshot;
  dark: boolean;
  onComplete: () => void;
}

interface MissionScene {
  id: number;
  title: string;
  headline: string;
  detail: string;
  backdropSrc: string;
  backdropPosition: string;
  thresholdPct: number;
  audioStage: PilotCueStage;
}

const MISSION_SCENES: MissionScene[] = [
  {
    id: 1,
    title: 'Scene 1 · Carrier Deck Preflight',
    headline: 'Mounting %LOCALAPPDATA% Storage & RAM Guardrails',
    detail: 'Verifying 4.0 GB rolling archive quota, Chromium cache prune, and operator vault',
    backdropSrc: COCKPIT_BACKDROP_SRC,
    backdropPosition: 'center center',
    thresholdPct: 38,
    audioStage: 1,
  },
  {
    id: 2,
    title: 'Scene 2 · Pilot Briefing & Session Mount',
    headline: 'Clever Monkey Intercept Wing Standing By',
    detail: 'Attaching persistent browser profile cookies & DPAPI site session auth',
    backdropSrc: COCKPIT_POSTER_SRC,
    backdropPosition: 'right 20%',
    thresholdPct: 68,
    audioStage: 1,
  },
  {
    id: 3,
    title: 'Scene 3 · 4-Sensor Datalink & Radar Lock',
    headline: 'Probing Host Latency, P95 Jitter & Feed Integrity',
    detail: 'Calibrating P1 1.95x (T6/M9/C5) Vault Shield & Network Cautious interlocks',
    backdropSrc: COCKPIT_BACKDROP_SRC,
    backdropPosition: '25% center',
    thresholdPct: 93,
    audioStage: 2,
  },
  {
    id: 4,
    title: 'Scene 4 · Fox Two — Live Metrics Armed',
    headline: 'Locking Target Before Cashout Escape',
    detail: 'Cross-fading into Chart Terminal & Analytics HUD',
    backdropSrc: COCKPIT_POSTER_SRC,
    backdropPosition: 'center top',
    thresholdPct: 100,
    audioStage: 3,
  },
];

export const SplashScreen: React.FC<SplashScreenProps> = ({
  loadedRows,
  totalRows,
  networkSnap,
  dark,
  onComplete,
}) => {
  const [progress, setProgress] = useState(18);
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
    const totalDuration = 3000;
    let raf = 0;

    const step = (now: number) => {
      const elapsed = now - start;
      const pct = Math.min(100, Math.round(18 + (elapsed / totalDuration) * 82));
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

  const activeScene =
    MISSION_SCENES.find((s) => progress <= s.thresholdPct) ??
    MISSION_SCENES[MISSION_SCENES.length - 1];

  useEffect(() => {
    audioRef.current?.triggerStage(activeScene.audioStage);
  }, [activeScene.audioStage]);

  useEffect(() => {
    if (!fadingOut) return;
    const t = window.setTimeout(onComplete, 280);
    return () => window.clearTimeout(t);
  }, [fadingOut, onComplete]);

  const handleToggleMute = () => {
    const next = !muted;
    setMuted(next);
    audioRef.current?.setMuted(next);
    if (!next) {
      audioRef.current?.triggerStage(activeScene.audioStage);
    }
  };

  const handleEnterCockpit = () => {
    audioRef.current?.triggerStage(3);
    onComplete();
  };

  const currentComms = PILOT_STAGE_SPECS[activeScene.audioStage];

  return (
    <div
      className={`fixed inset-0 z-50 flex flex-col items-center justify-center overflow-hidden px-4 py-6 transition-opacity duration-300 sm:px-6 ${
        fadingOut ? 'pointer-events-none opacity-0' : 'opacity-100'
      } ${dark ? 'bg-[#070d1a] text-[#f1f5f9]' : 'bg-[#0b1324] text-[#f1f5f9]'}`}
    >
      {/* Multi-Scene Cross-Fading Atmospheric Poster & F-35 Carrier Backdrop */}
      {backdropReady && (
        <img
          key={activeScene.id}
          src={activeScene.backdropSrc}
          alt={activeScene.title}
          onError={() => setBackdropReady(false)}
          style={{ objectPosition: activeScene.backdropPosition }}
          className="pointer-events-none absolute inset-0 h-full w-full scale-[1.03] object-cover transition-all duration-700 select-none"
        />
      )}

      {/* Measured Dark Carrier Contrast Scrim */}
      <div className="pointer-events-none absolute inset-0 bg-[radial-gradient(circle_at_50%_38%,rgba(11,22,44,0.48)_0%,rgba(7,13,26,0.84)_62%,rgba(4,8,16,0.96)_100%)]" />

      {/* Central Frosted Mission Launch Card */}
      <div className="relative z-10 w-full max-w-2xl rounded-2xl border border-amber-400/35 bg-[#091122]/88 p-6 shadow-[0_24px_72px_rgba(0,0,0,0.75)] backdrop-blur-md sm:p-7">
        {/* Scene Indicator Strip */}
        <div className="mb-4 flex items-center justify-between gap-3 border-b border-sky-400/20 pb-3 text-xs">
          <span className="font-mono-num font-bold tracking-wider text-sky-400 uppercase">
            {activeScene.title}
          </span>
          <div className="flex items-center gap-1.5" aria-label="Mission scene progress">
            {MISSION_SCENES.map((s) => (
              <span
                key={s.id}
                className={`h-1.5 rounded-full transition-all duration-300 ${
                  s.id === activeScene.id
                    ? 'w-7 bg-amber-400'
                    : progress > s.thresholdPct
                    ? 'w-3 bg-emerald-400'
                    : 'w-3 bg-slate-700'
                }`}
              />
            ))}
          </div>
        </div>

        {/* Hero Visual Row: F-35 Circular Badge + Clever Monkey Pilot Frame */}
        <div className="grid grid-cols-1 items-center gap-5 sm:grid-cols-[auto_1fr]">
          <div className="flex flex-col items-center">
            <div className="relative flex h-32 w-32 items-center justify-center rounded-full border-2 border-amber-400/60 bg-[#070d1a] p-1.5 shadow-[0_0_32px_rgba(0,210,255,0.28),0_0_16px_rgba(245,158,11,0.22)]">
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
          </div>

          <div className="text-center sm:text-left">
            <div className="text-[11px] font-bold tracking-[0.22em] text-sky-400 uppercase">
              Armageddon v15.3 · Clever Monkey Edition
            </div>
            <h1 className="font-display-cockpit mt-0.5 text-3xl font-extrabold tracking-wide text-white sm:text-4xl">
              THE COCKPIT
            </h1>
            <p className="mt-0.5 text-xs font-extrabold tracking-[0.16em] text-amber-400">
              WE LOCK. WE STRIKE. IT NEVER ESCAPES.
            </p>
            <p className="mt-2 text-sm font-semibold text-slate-100">{activeScene.headline}</p>
            <p className="mt-0.5 text-xs text-slate-300">{activeScene.detail}</p>
          </div>
        </div>

        {/* Progress Telemetry Bar */}
        <div className="mt-5 space-y-2.5">
          <div className="flex items-center justify-between text-xs">
            <span className="font-mono-num text-slate-300">
              Archive Hydrated: {loadedRows.toLocaleString()} / {totalRows.toLocaleString()} rounds
            </span>
            <span className="font-mono-num font-bold text-[#00d2ff]">{progress}%</span>
          </div>

          <div className="h-2 w-full overflow-hidden rounded-full bg-slate-800">
            <div
              className="h-full rounded-full bg-gradient-to-r from-blue-600 via-[#00d2ff] to-amber-400 transition-[width] duration-75"
              style={{ width: `${progress}%` }}
            />
          </div>
        </div>

        {/* Live Preflight Readout Grid: Storage, RAM Guard, Datalink Strength */}
        <div className="mt-4 grid grid-cols-1 gap-2 sm:grid-cols-3">
          <div className="rounded-lg border border-slate-700/70 bg-[#070d1a]/80 px-3 py-2 text-xs">
            <div className="flex items-center gap-1.5 font-semibold text-slate-300">
              <HardDrive className="h-3.5 w-3.5 text-amber-400" />
              Storage Sandbox
            </div>
            <div className="font-mono-num mt-1 text-[11px] text-slate-400">
              %LOCALAPPDATA%\TheCockpit · 4 GB cap
            </div>
          </div>

          <div className="rounded-lg border border-slate-700/70 bg-[#070d1a]/80 px-3 py-2 text-xs">
            <div className="flex items-center gap-1.5 font-semibold text-slate-300">
              <Cpu className="h-3.5 w-3.5 text-sky-400" />
              RAM Allocation Guard
            </div>
            <div className="font-mono-num mt-1 text-[11px] text-slate-400">
              1400 MB Scraper / 950 MB UI cap
            </div>
          </div>

          <div className="rounded-lg border border-slate-700/70 bg-[#070d1a]/80 px-3 py-2 text-xs">
            <div className="flex items-center gap-1.5 font-semibold text-slate-300">
              <Wifi
                className={`h-3.5 w-3.5 ${
                  networkSnap.posture === 'NET_GREEN'
                    ? 'text-emerald-400'
                    : networkSnap.posture === 'NET_CAUTIOUS'
                    ? 'text-amber-400'
                    : 'text-red-400'
                }`}
              />
              Datalink Sensor ({networkSnap.score}%)
            </div>
            <div className="font-mono-num mt-1 text-[11px] text-slate-400">
              {networkSnap.posture} · {networkSnap.rttEwmaMs}ms RTT
            </div>
          </div>
        </div>

        {/* Radio Comms Transcript + Scene Checklist */}
        <div className="mt-3 grid grid-cols-1 gap-2.5 sm:grid-cols-2">
          <div className="rounded-lg border border-sky-400/25 bg-[#070d1a]/85 px-3 py-2.5">
            <div className="flex items-center justify-between text-[10px] font-bold tracking-wider text-[#00d2ff] uppercase">
              <span className="inline-flex items-center gap-1.5">
                <Radio className="h-3 w-3" />
                {currentComms.callsign}
              </span>
              <span className="text-slate-400">
                {muted ? 'MUTED' : !audioUnlocked ? 'CLICK FOR AUDIO' : 'COMMS LIVE'}
              </span>
            </div>
            <div className="font-mono-num mt-1 text-[11px] leading-snug text-sky-100">
              {currentComms.transcript}
            </div>
          </div>

          <div className="grid grid-cols-2 gap-1.5 rounded-lg border border-slate-700/70 bg-[#070d1a]/85 p-2.5 text-[11px]">
            {MISSION_SCENES.map((scene) => {
              const done = progress >= scene.thresholdPct;
              return (
                <div key={scene.id} className="flex items-center gap-1.5">
                  {done ? (
                    <CheckCircle2 className="h-3.5 w-3.5 shrink-0 text-emerald-400" />
                  ) : (
                    <Loader2 className="h-3.5 w-3.5 shrink-0 animate-spin text-sky-400" />
                  )}
                  <span className={`truncate ${done ? 'font-semibold text-white' : 'text-slate-300'}`}>
                    {scene.title.replace(/^Scene \d+ · /, '')}
                  </span>
                </div>
              );
            })}
          </div>
        </div>

        {/* Footer Controls */}
        <div className="mt-5 flex items-center justify-between gap-3">
          <button
            type="button"
            onClick={handleToggleMute}
            className="inline-flex items-center gap-1.5 rounded-md border border-slate-600/80 bg-slate-900/90 px-3 py-1.5 text-xs font-semibold text-slate-200 transition hover:bg-slate-800"
          >
            {muted ? (
              <VolumeX className="h-3.5 w-3.5 text-rose-400" />
            ) : (
              <Volume2 className="h-3.5 w-3.5 text-[#00d2ff]" />
            )}
            {muted ? 'Radio Audio: OFF' : 'Radio Audio: ON'}
          </button>

          <div className="flex items-center gap-2 text-xs text-slate-300">
            <ShieldCheck className="h-4 w-4 text-emerald-400" />
            <span className="hidden sm:inline">Vault Shield 50% Active</span>
            <button
              type="button"
              onClick={handleEnterCockpit}
              className="ml-2 inline-flex items-center gap-1.5 rounded-md bg-blue-600 px-4 py-1.5 text-xs font-bold text-white shadow-[0_4px_16px_rgba(37,99,235,0.45)] transition hover:bg-blue-500"
            >
              Enter Cockpit
              <ArrowRight className="h-3.5 w-3.5" />
            </button>
          </div>
        </div>
      </div>
    </div>
  );
};
