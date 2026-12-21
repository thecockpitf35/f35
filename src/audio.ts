// Web Audio API Tactical Sound Engine for F-35 Cockpit Signals
// Uses Web Audio API synthesizers so no external audio files are required

let audioCtx: AudioContext | null = null;
let isAudioArmed = false;

export function getAudioContext(): AudioContext | null {
  if (typeof window === 'undefined') return null;
  if (!audioCtx) {
    const AudioContextClass = window.AudioContext || (window as unknown as { webkitAudioContext: typeof AudioContext }).webkitAudioContext;
    if (AudioContextClass) {
      audioCtx = new AudioContextClass();
    }
  }
  if (audioCtx && audioCtx.state === 'suspended' && isAudioArmed) {
    audioCtx.resume();
  }
  return audioCtx;
}

export function armAudio(): boolean {
  isAudioArmed = true;
  const ctx = getAudioContext();
  if (ctx && ctx.state === 'suspended') {
    ctx.resume();
  }
  // Play subtle confirmation beep
  playLockTone(1);
  return isAudioArmed;
}

export function isAudioEnabled(): boolean {
  return isAudioArmed;
}

/**
 * Tone 1: Target Locked / First Bet Signal
 * Tactical rising frequency sweep + pulsed lock chirp (800Hz -> 1450Hz)
 */
export function playLockTone(step: number = 1): void {
  if (!isAudioArmed) return;
  const ctx = getAudioContext();
  if (!ctx) return;

  try {
    const now = ctx.currentTime;
    const osc = ctx.createOscillator();
    const gain = ctx.createGain();

    osc.type = 'sawtooth';
    // Frequency shifts slightly higher with martingale step for situational urgency
    const baseFreq = 750 + Math.min(step * 120, 800);
    osc.frequency.setValueAtTime(baseFreq, now);
    osc.frequency.exponentialRampToValueAtTime(baseFreq * 1.6, now + 0.28);

    // Filter to give military radio chirp texture
    const filter = ctx.createBiquadFilter();
    filter.type = 'bandpass';
    filter.frequency.setValueAtTime(baseFreq * 1.2, now);
    filter.Q.setValueAtTime(4.0, now);

    gain.gain.setValueAtTime(0.001, now);
    gain.gain.linearRampToValueAtTime(0.25, now + 0.04);
    gain.gain.exponentialRampToValueAtTime(0.0001, now + 0.32);

    osc.connect(filter);
    filter.connect(gain);
    gain.connect(ctx.destination);

    osc.start(now);
    osc.stop(now + 0.35);

    // Second chirp in quick succession (F-35 double missile lock tone)
    const osc2 = ctx.createOscillator();
    const gain2 = ctx.createGain();
    osc2.type = 'triangle';
    osc2.frequency.setValueAtTime(baseFreq * 1.8, now + 0.15);
    osc2.frequency.exponentialRampToValueAtTime(baseFreq * 2.1, now + 0.32);

    gain2.gain.setValueAtTime(0.001, now + 0.15);
    gain2.gain.linearRampToValueAtTime(0.2, now + 0.18);
    gain2.gain.exponentialRampToValueAtTime(0.0001, now + 0.34);

    osc2.connect(gain2);
    gain2.connect(ctx.destination);

    osc2.start(now + 0.15);
    osc2.stop(now + 0.36);
  } catch (err) {
    console.debug('Audio playback error', err);
  }
}

/**
 * Tone 2: Target Destroyed / WIN Cashout Tone
 * Triumphant major chord strike with harmonic shimmer
 */
export function playWinTone(): void {
  if (!isAudioArmed) return;
  const ctx = getAudioContext();
  if (!ctx) return;

  try {
    const now = ctx.currentTime;
    // C6, E6, G6, C7 arpeggio-cluster
    const freqs = [1046.5, 1318.5, 1567.98, 2093.0];
    freqs.forEach((freq, idx) => {
      const osc = ctx.createOscillator();
      const gain = ctx.createGain();
      osc.type = 'sine';
      osc.frequency.setValueAtTime(freq, now + idx * 0.04);

      gain.gain.setValueAtTime(0.001, now + idx * 0.04);
      gain.gain.linearRampToValueAtTime(0.18, now + idx * 0.04 + 0.03);
      gain.gain.exponentialRampToValueAtTime(0.0001, now + 0.7);

      osc.connect(gain);
      gain.connect(ctx.destination);

      osc.start(now + idx * 0.04);
      osc.stop(now + 0.75);
    });
  } catch (err) {
    console.debug('Win audio error', err);
  }
}

/**
 * Tone 3: Target Escaped / Miss Loss Tone
 * Low tactical thud + descending warning klaxon
 */
export function playLossTone(step: number = 2): void {
  if (!isAudioArmed) return;
  const ctx = getAudioContext();
  if (!ctx) return;

  try {
    const now = ctx.currentTime;
    // Deep thud
    const osc = ctx.createOscillator();
    const gain = ctx.createGain();
    osc.type = 'sawtooth';
    osc.frequency.setValueAtTime(180, now);
    osc.frequency.exponentialRampToValueAtTime(55, now + 0.35);

    gain.gain.setValueAtTime(0.3, now);
    gain.gain.exponentialRampToValueAtTime(0.001, now + 0.38);

    osc.connect(gain);
    gain.connect(ctx.destination);
    osc.start(now);
    osc.stop(now + 0.4);

    // Urgent klaxon pulse for higher martingale steps
    if (step >= 2) {
      const warn = ctx.createOscillator();
      const warnGain = ctx.createGain();
      warn.type = 'square';
      warn.frequency.setValueAtTime(440, now + 0.12);
      warn.frequency.setValueAtTime(370, now + 0.28);

      warnGain.gain.setValueAtTime(0.15, now + 0.12);
      warnGain.gain.exponentialRampToValueAtTime(0.001, now + 0.45);

      warn.connect(warnGain);
      warnGain.connect(ctx.destination);
      warn.start(now + 0.12);
      warn.stop(now + 0.48);
    }
  } catch (err) {
    console.debug('Loss audio error', err);
  }
}

/**
 * Speech synthesis announcement: Speaks bet amount and cashout point clearly for observers
 * Includes dynamic pitch & rate scaling based on Martingale urgency (P2 Upgrade).
 */
export function speakTacticalCommand(text: string, step: number = 1): void {
  if (!isAudioArmed || typeof window === 'undefined' || !('speechSynthesis' in window)) return;
  try {
    window.speechSynthesis.cancel(); // Stop current speech
    const utterance = new SpeechSynthesisUtterance(text);
    
    // Urgency modulation by step
    const rate = step >= 4 ? 1.35 : step >= 2 ? 1.2 : 1.05;
    const pitch = step >= 4 ? 0.85 : 0.95;
    utterance.rate = rate;
    utterance.pitch = pitch;
    utterance.volume = 0.9;

    // Tactical British or Kenyan English voice preference if available
    const voices = window.speechSynthesis.getVoices();
    const tacticalVoice = voices.find(v => v.lang.startsWith('en-GB') || v.lang.startsWith('en-KE')) || voices.find(v => v.lang.startsWith('en'));
    if (tacticalVoice) utterance.voice = tacticalVoice;

    window.speechSynthesis.speak(utterance);
  } catch (err) {
    console.debug('Speech error', err);
  }
}

/**
 * Pre-warms the browser speech synthesis engine on initial user interaction to avoid first-utterance lag.
 */
export function prewarmSpeechEngine(): void {
  if (typeof window === 'undefined' || !('speechSynthesis' in window)) return;
  try {
    const silent = new SpeechSynthesisUtterance(' ');
    silent.volume = 0.01;
    window.speechSynthesis.speak(silent);
  } catch (err) {
    // Ignore pre-warm failure
  }
}
