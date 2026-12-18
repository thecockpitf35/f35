import { FeedHealth } from '../types/chart';

export type NetworkPosture = 'NET_GREEN' | 'NET_CAUTIOUS' | 'NET_LOCKOUT';

export interface NetworkSensorSnapshot {
  posture: NetworkPosture;
  score: number;
  liveBetsAllowed: boolean;
  shadowOnly: boolean;
  reason: string;
  culprit: string;
  rttMs: number;
  rttEwmaMs: number;
  jitterP95Ms: number;
  packetLossPct: number;
  downlinkMbps: number | null;
  effectiveType: string;
  navigatorOnline: boolean;
  feedState: FeedHealth['state'];
  feedAgeMs: number;
  domFrameMs: number;
  degradedStreak: number;
  cleanSec: number;
  cleanSecRequired: number;
  cleanRounds: number;
  cleanRoundsRequired: number;
  simulatedLag: boolean;
  updatedAt: number;
}

export interface NetworkThresholds {
  cautiousRttMs: number;
  lockoutRttMs: number;
  cautiousJitterMs: number;
  lockoutJitterMs: number;
  cautiousDownlinkMbps: number;
  tripTicks: number;
  recoveryCleanSec: number;
  recoveryCleanRounds: number;
}

export const DEFAULT_NETWORK_THRESHOLDS: NetworkThresholds = {
  cautiousRttMs: 220,
  lockoutRttMs: 520,
  cautiousJitterMs: 80,
  lockoutJitterMs: 200,
  cautiousDownlinkMbps: 1.5,
  tripTicks: 2,
  recoveryCleanSec: 20,
  recoveryCleanRounds: 2,
};

function percentile(values: number[], pct: number): number {
  if (values.length === 0) return 0;
  const s = [...values].sort((a, b) => a - b);
  if (s.length === 1) return s[0];
  const k = Math.max(0, Math.min(1, pct / 100)) * (s.length - 1);
  const lo = Math.floor(k);
  const hi = Math.min(s.length - 1, lo + 1);
  const frac = k - lo;
  return s[lo] * (1 - frac) + s[hi] * frac;
}

interface NavigatorConnectionLike {
  downlink?: number;
  effectiveType?: string;
  rtt?: number;
}

export class ClientNetworkGuardian {
  private thresholds: NetworkThresholds;
  private rttWindow: number[] = [];
  private okWindow: boolean[] = [];
  private rttEwma = 36;
  private posture: NetworkPosture = 'NET_GREEN';
  private degradedStreak = 0;
  private cleanSinceMs: number | null = Date.now();
  private cleanRounds = 0;
  private simulatedLag = false;
  private lastProbeMs = 36;
  private lastDomFrameMs = 16;

  constructor(thresholds: Partial<NetworkThresholds> = {}) {
    this.thresholds = { ...DEFAULT_NETWORK_THRESHOLDS, ...thresholds };
  }

  public setThresholds(next: Partial<NetworkThresholds>): void {
    this.thresholds = { ...this.thresholds, ...next };
  }

  public getThresholds(): NetworkThresholds {
    return { ...this.thresholds };
  }

  public setSimulatedLag(enabled: boolean): void {
    this.simulatedLag = enabled;
    if (!enabled) {
      // Allow hysteresis cooldown to demonstrate authentic recovery window
      this.cleanSinceMs = Date.now();
      this.cleanRounds = 0;
    }
  }

  public isSimulatedLag(): boolean {
    return this.simulatedLag;
  }

  public notifyCleanRound(): void {
    if (this.posture !== 'NET_GREEN') {
      this.cleanRounds += 1;
    }
  }

  public async measureHttpAndFrameProbe(probeUrl: string): Promise<void> {
    if (this.simulatedLag) {
      this.lastProbeMs = 290 + Math.round(Math.random() * 140);
      this.okWindow.push(Math.random() > 0.12);
      if (this.okWindow.length > 20) this.okWindow.shift();
      this.rttWindow.push(this.lastProbeMs);
      if (this.rttWindow.length > 20) this.rttWindow.shift();
      this.lastDomFrameMs = 340 + Math.round(Math.random() * 190);
      return;
    }

    const tFrame = performance.now();
    await new Promise<void>((resolve) => requestAnimationFrame(() => resolve()));
    this.lastDomFrameMs = Math.max(8, Math.round(performance.now() - tFrame));

    const t0 = performance.now();
    try {
      const controller = new AbortController();
      const tid = window.setTimeout(() => controller.abort(), 1400);
      const sep = probeUrl.includes('?') ? '&' : '?';
      const resp = await fetch(`${probeUrl}${sep}_ng=${Date.now()}`, {
        method: 'HEAD',
        cache: 'no-store',
        signal: controller.signal,
      });
      window.clearTimeout(tid);
      const elapsed = Math.max(4, Math.round(performance.now() - t0));
      this.lastProbeMs = elapsed;
      this.okWindow.push(resp.ok);
      this.rttWindow.push(elapsed);
    } catch {
      const elapsed = Math.round(performance.now() - t0);
      this.lastProbeMs = Math.max(600, elapsed);
      this.okWindow.push(false);
    }
    if (this.okWindow.length > 20) this.okWindow.shift();
    if (this.rttWindow.length > 20) this.rttWindow.shift();
  }

  public evaluate(feedHealth: FeedHealth, nowMs = Date.now()): NetworkSensorSnapshot {
    const thr = this.thresholds;
    const nav = typeof navigator !== 'undefined' ? navigator : undefined;
    const navOnline = nav ? nav.onLine : true;
    const conn = nav
      ? (nav as unknown as { connection?: NavigatorConnectionLike }).connection
      : undefined;

    const rawDownlink = typeof conn?.downlink === 'number' ? conn.downlink : null;
    const downlinkMbps = this.simulatedLag ? 0.65 : rawDownlink;
    const effectiveType = this.simulatedLag
      ? '3g-jitter'
      : conn?.effectiveType || '4g';
    const connRtt = typeof conn?.rtt === 'number' ? conn.rtt : 0;

    const sampleRtt = this.simulatedLag
      ? Math.max(this.lastProbeMs, 285)
      : Math.max(this.lastProbeMs, connRtt > 0 ? Math.round((this.lastProbeMs + connRtt) / 2) : this.lastProbeMs);

    this.rttEwma = Math.round(0.3 * sampleRtt + 0.7 * this.rttEwma);

    const diffs: number[] = [];
    for (let i = 1; i < this.rttWindow.length; i++) {
      diffs.push(Math.abs(this.rttWindow[i] - this.rttWindow[i - 1]));
    }
    const jitterP95Ms = this.simulatedLag
      ? Math.max(125, Math.round(percentile(diffs, 95)))
      : Math.round(percentile(diffs, 95));

    const packetLossPct =
      this.okWindow.length > 0
        ? Math.round((this.okWindow.filter((ok) => !ok).length / this.okWindow.length) * 100)
        : 0;

    const feedAgeMs = Math.max(0, nowMs - (feedHealth.lastIngestMs || nowMs));
    const reasonsLockout: string[] = [];
    const reasonsCautious: string[] = [];
    let culprit = 'NONE';

    if (!navOnline) {
      reasonsLockout.push('Browser interface offline');
      culprit = 'OS_LINK';
    }
    if (this.simulatedLag) {
      reasonsCautious.push(`Simulated lag active (RTT ${this.rttEwma}ms · Jitter ${jitterP95Ms}ms)`);
      culprit = 'SIMULATOR';
    }
    if (packetLossPct >= 20) {
      reasonsLockout.push(`Packet loss ${packetLossPct}%`);
      if (culprit === 'NONE') culprit = 'HOST_RTT';
    } else if (packetLossPct >= 5) {
      reasonsCautious.push(`Packet loss ${packetLossPct}%`);
      if (culprit === 'NONE') culprit = 'HOST_RTT';
    }

    if (this.rttEwma >= thr.lockoutRttMs) {
      reasonsLockout.push(`High RTT ${this.rttEwma}ms`);
      if (culprit === 'NONE') culprit = 'HOST_RTT';
    } else if (this.rttEwma >= thr.cautiousRttMs || jitterP95Ms >= thr.cautiousJitterMs) {
      if (jitterP95Ms >= thr.lockoutJitterMs) {
        reasonsLockout.push(`Severe jitter P95 ${jitterP95Ms}ms`);
      } else {
        reasonsCautious.push(`Latency/jitter elevated (${this.rttEwma}ms · P95 ${jitterP95Ms}ms)`);
      }
      if (culprit === 'NONE') culprit = 'HOST_RTT';
    }

    if (downlinkMbps !== null && downlinkMbps < thr.cautiousDownlinkMbps) {
      reasonsCautious.push(`Weak downlink (${downlinkMbps.toFixed(2)} Mbps)`);
      if (culprit === 'NONE') culprit = 'LINK_BW';
    }

    if (this.lastDomFrameMs > 450) {
      reasonsCautious.push(`UI/DOM frame lag (${this.lastDomFrameMs}ms)`);
      if (culprit === 'NONE') culprit = 'DOM_LAG';
    }

    if (feedHealth.state === 'STALE') {
      reasonsLockout.push('Live feed STALE');
      if (culprit === 'NONE') culprit = 'FEED_HEARTBEAT';
    } else if (feedHealth.state === 'BACKOFF' || feedAgeMs > 18000) {
      reasonsCautious.push(`Feed ${feedHealth.state} (${(feedAgeMs / 1000).toFixed(1)}s)`);
      if (culprit === 'NONE') culprit = 'FEED_HEARTBEAT';
    }

    const instantLockout = reasonsLockout.length > 0;
    const instantCautious = reasonsCautious.length > 0;

    if (instantLockout || instantCautious) {
      this.degradedStreak += 1;
      this.cleanSinceMs = null;
      this.cleanRounds = 0;
      if (instantLockout && (!navOnline || this.degradedStreak >= thr.tripTicks)) {
        this.posture = 'NET_LOCKOUT';
      } else if (this.degradedStreak >= thr.tripTicks || this.simulatedLag) {
        if (this.posture !== 'NET_LOCKOUT') {
          this.posture = 'NET_CAUTIOUS';
        }
      }
    } else {
      this.degradedStreak = 0;
      if (this.cleanSinceMs === null) {
        this.cleanSinceMs = nowMs;
      }
      const cleanSec = (nowMs - this.cleanSinceMs) / 1000;
      if (
        this.posture !== 'NET_GREEN' &&
        cleanSec >= thr.recoveryCleanSec &&
        this.cleanRounds >= thr.recoveryCleanRounds
      ) {
        this.posture = 'NET_GREEN';
      }
    }

    const cleanSec = this.cleanSinceMs !== null ? Math.max(0, (nowMs - this.cleanSinceMs) / 1000) : 0;

    let score = 100;
    if (!navOnline) {
      score = 0;
    } else {
      score -= Math.min(40, Math.max(0, Math.round((this.rttEwma - 80) / 8)));
      score -= Math.min(25, Math.max(0, Math.round((jitterP95Ms - 25) / 5)));
      score -= Math.min(35, packetLossPct * 2);
      if (downlinkMbps !== null && downlinkMbps < 2.5) {
        score -= Math.round((2.5 - downlinkMbps) * 10);
      }
      if (this.simulatedLag) score = Math.min(score, 52);
      if (this.posture === 'NET_LOCKOUT') score = Math.min(score, 32);
      if (this.posture === 'NET_CAUTIOUS') score = Math.min(score, 66);
      score = Math.max(0, Math.min(100, score));
    }

    const liveBetsAllowed = this.posture === 'NET_GREEN';
    const reason =
      reasonsLockout[0] ||
      reasonsCautious[0] ||
      (this.posture !== 'NET_GREEN'
        ? `Cooldown recovery ${Math.floor(cleanSec)}/${thr.recoveryCleanSec}s · ${this.cleanRounds}/${thr.recoveryCleanRounds} rounds`
        : 'All 4 datalink sensors green — execution authorized');

    return {
      posture: this.posture,
      score,
      liveBetsAllowed,
      shadowOnly: !liveBetsAllowed,
      reason,
      culprit,
      rttMs: sampleRtt,
      rttEwmaMs: this.rttEwma,
      jitterP95Ms,
      packetLossPct,
      downlinkMbps,
      effectiveType,
      navigatorOnline: navOnline,
      feedState: feedHealth.state,
      feedAgeMs,
      domFrameMs: this.lastDomFrameMs,
      degradedStreak: this.degradedStreak,
      cleanSec: Number(cleanSec.toFixed(1)),
      cleanSecRequired: thr.recoveryCleanSec,
      cleanRounds: this.cleanRounds,
      cleanRoundsRequired: thr.recoveryCleanRounds,
      simulatedLag: this.simulatedLag,
      updatedAt: nowMs,
    };
  }
}
