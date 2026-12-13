/**
 * Non-blocking staged fighter-pilot radio & Web Audio telemetry synthesizer
 * for The Cockpit Armageddon v15.3 startup sequence.
 *
 * Zero external audio assets required; handles browser autoplay policies via
 * automatic pointer/key gesture unlock and supports instant mute/unmute.
 */

export type PilotCueStage = 1 | 2 | 3;

export interface PilotStageSpec {
  stage: PilotCueStage;
  callsign: string;
  transcript: string;
  speech: string;
  tones: Array<[number, number, number, number]>; // [startHz, endHz, offsetSec, durSec]
}

export const PILOT_STAGE_SPECS: Record<PilotCueStage, PilotStageSpec> = {
  1: {
    stage: 1,
    callsign: 'CH-1 · COMMAND / PILOT',
    transcript: 'Command: Weapons free — engage lock. Pilot: Copy command, target locked.',
    speech: 'Command: Weapons free, engage lock. Pilot: Copy command, target locked.',
    tones: [
      [740, 1180, 0, 0.08],
      [1180, 1480, 0.1, 0.09],
    ],
  },
  2: {
    stage: 2,
    callsign: 'CH-1 · STRIKE LEAD',
    transcript: 'Pilot: Solid lock on trajectory. Requesting permission to fire.',
    speech: 'Pilot: Solid lock on target. Requesting permission to fire.',
    tones: [
      [920, 1520, 0, 0.08],
      [1520, 1520, 0.11, 0.07],
      [1680, 1880, 0.21, 0.09],
    ],
  },
  3: {
    stage: 3,
    callsign: 'CH-1 · FOX TWO',
    transcript: 'Pilot: Fox Two — target destroyed. Welcome to The Cockpit.',
    speech: 'Pilot: Fox Two, target destroyed. Welcome to The Cockpit.',
    tones: [
      [1200, 2100, 0, 0.11],
      [1760, 880, 0.13, 0.14],
      [1320, 1980, 0.3, 0.08],
    ],
  },
};

export const LS_SPLASH_MUTED = 'cockpit_splash_audio_muted_v1';

export class CockpitSplashAudioEngine {
  private ctx: AudioContext | null = null;
  private muted: boolean;
  private lastPlayedStage = 0;
  private pendingStage: PilotCueStage | null = null;
  private unlockBound = false;
  private onUnlockChange?: (unlocked: boolean) => void;

  constructor(muted = false, onUnlockChange?: (unlocked: boolean) => void) {
    this.muted = muted;
    this.onUnlockChange = onUnlockChange;
  }

  public isMuted(): boolean {
    return this.muted;
  }

  public setMuted(muted: boolean): void {
    this.muted = muted;
    try {
      localStorage.setItem(LS_SPLASH_MUTED, muted ? '1' : '0');
    } catch {
      // ignore storage quota errors
    }
    if (muted) {
      this.pendingStage = null;
      this.cancelSpeech();
    }
  }

  public isAudioUnlocked(): boolean {
    if (!this.ctx) return true;
    return this.ctx.state === 'running';
  }

  public bindGestureUnlock(): () => void {
    if (this.unlockBound || typeof document === 'undefined') {
      return () => {};
    }
    this.unlockBound = true;

    const unlock = () => {
      try {
        if (this.ctx && this.ctx.state === 'suspended') {
          void this.ctx.resume().then(() => {
            this.onUnlockChange?.(true);
            if (this.pendingStage && !this.muted) {
              const st = this.pendingStage;
              this.pendingStage = null;
              this.playStageNow(st);
            }
          });
        } else if (this.pendingStage && !this.muted) {
          const st = this.pendingStage;
          this.pendingStage = null;
          this.playStageNow(st);
        }
      } catch {
        // ignore audio unlock errors
      }
    };

    document.addEventListener('pointerdown', unlock, { passive: true });
    document.addEventListener('keydown', unlock, { passive: true });

    return () => {
      this.unlockBound = false;
      document.removeEventListener('pointerdown', unlock);
      document.removeEventListener('keydown', unlock);
    };
  }

  public triggerStage(stage: PilotCueStage): void {
    if (stage <= this.lastPlayedStage && stage !== 3) return;
    if (stage === 3 && this.lastPlayedStage === 3) return;
    this.lastPlayedStage = stage;
    if (this.muted) return;
    this.playStageNow(stage);
  }

  public cancelSpeech(): void {
    try {
      if (typeof window !== 'undefined' && 'speechSynthesis' in window) {
        window.speechSynthesis.cancel();
      }
    } catch {
      // ignore
    }
  }

  private playStageNow(stage: PilotCueStage): void {
    const spec = PILOT_STAGE_SPECS[stage];
    if (!spec) return;

    try {
      const AudioCtx =
        window.AudioContext ||
        (window as unknown as { webkitAudioContext?: typeof AudioContext }).webkitAudioContext;
      if (AudioCtx) {
        if (!this.ctx) {
          this.ctx = new AudioCtx();
        }
        if (this.ctx.state === 'suspended') {
          this.pendingStage = stage;
          this.onUnlockChange?.(false);
          void this.ctx.resume().then(() => {
            if (this.ctx?.state === 'running') {
              this.onUnlockChange?.(true);
              this.scheduleTones(this.ctx, spec.tones);
            }
          });
        } else {
          this.onUnlockChange?.(true);
          this.scheduleTones(this.ctx, spec.tones);
        }
      }
    } catch {
      // gracefully ignore Web Audio errors
    }

    try {
      if (
        typeof window !== 'undefined' &&
        'speechSynthesis' in window &&
        typeof SpeechSynthesisUtterance !== 'undefined'
      ) {
        window.speechSynthesis.cancel();
        const utter = new SpeechSynthesisUtterance(spec.speech);
        utter.rate = 1.08;
        utter.pitch = 0.94;
        utter.volume = 0.85;
        window.speechSynthesis.speak(utter);
      }
    } catch {
      // gracefully ignore SpeechSynthesis errors
    }
  }

  private scheduleTones(ctx: AudioContext, tones: PilotStageSpec['tones']): void {
    const now = ctx.currentTime;
    for (const [f0, f1, offset, dur] of tones) {
      const osc = ctx.createOscillator();
      const gain = ctx.createGain();
      osc.type = 'triangle';
      osc.frequency.setValueAtTime(f0, now + offset);
      osc.frequency.exponentialRampToValueAtTime(Math.max(30, f1), now + offset + dur);
      gain.gain.setValueAtTime(0.0001, now + offset);
      gain.gain.exponentialRampToValueAtTime(0.075, now + offset + 0.015);
      gain.gain.exponentialRampToValueAtTime(0.0001, now + offset + dur);
      osc.connect(gain);
      gain.connect(ctx.destination);
      osc.start(now + offset);
      osc.stop(now + offset + dur + 0.02);
    }
  }
}
