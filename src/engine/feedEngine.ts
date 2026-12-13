import { FeedHealth, RoundTick } from '../types/chart';

/**
 * Deterministic PRNG for generating realistic multi-session Aviator crash history
 * (including a realistic 5-hour offline gap, 500x spikes, cold streaks, and
 * correlated bet-amount / player-count dynamics).
 */
function mulberry32(seed: number) {
  return function () {
    let t = (seed += 0x6d2b79f5);
    t = Math.imul(t ^ (t >>> 15), t | 1);
    t ^= t + Math.imul(t ^ (t >>> 7), t | 61);
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
}

export function generateHistoricalArchive(totalRounds = 12000): RoundTick[] {
  const rng = mulberry32(20261212);
  const rows: RoundTick[] = [];
  // Start ~14 hours ago, with a 5-hour session gap in the middle to match screenshot #1
  const now = Date.now();
  let cursorMs = now - 14 * 3600 * 1000;
  let betsBase = 3400;
  let playersBase = 480;

  for (let i = 1; i <= totalRounds; i++) {
    // Inject a 5-hour offline gap around round 9000 (just like the user's screenshot!)
    if (i === 9000) {
      cursorMs += 5 * 3600 * 1000;
    } else {
      cursorMs += Math.floor(8000 + rng() * 14000);
    }

    // Aviator-like heavy-tailed crash distribution P(X >= x) ~= 0.97 / x
    const u = Math.max(0.0018, rng());
    let crash = 0.97 / u;
    if (crash < 1.0) crash = 1.0;
    if (i === 11720 || i === 11785) crash = 496.5; // High spikes like screenshot #1
    crash = Math.round(Math.min(600, crash) * 100) / 100;

    // Mean-reverting volume & player count with organic waves
    const wave = Math.sin(i / 110) * 1400 + Math.cos(i / 43) * 650;
    betsBase = Math.max(350, Math.min(7800, 3200 + wave + (rng() - 0.5) * 1800));
    playersBase = Math.max(90, Math.min(1450, 420 + wave * 0.16 + (rng() - 0.5) * 160));

    const sessionId = i < 9000 ? 'sess_alpha' : 'sess_beta';
    rows.push({
      roundIdx: i,
      timestampMs: cursorMs,
      timestampIso: new Date(cursorMs).toISOString(),
      crash,
      totalBets: Math.round(betsBase),
      players: Math.round(playersBase),
      sessionId,
    });
  }
  return rows;
}

export function parseJsonlFileContent(text: string): RoundTick[] {
  const lines = text.split(/\r?\n/);
  const parsed: RoundTick[] = [];
  const seen = new Set<string>();

  for (let i = 0; i < lines.length; i++) {
    const raw = lines[i].trim();
    if (!raw) continue;
    try {
      const rec = JSON.parse(raw);
      const tsStr = rec.round_end_time || rec.timestamp;
      if (!tsStr) continue;
      const tsMs = Date.parse(tsStr);
      if (!Number.isFinite(tsMs)) continue;
      const crash = Number(rec.crash_multiplier ?? rec.crash ?? 0);
      if (!Number.isFinite(crash) || crash < 1.0) continue;
      const totalBets = Number(
        rec.total_bets_placed ?? rec.total_bets ?? rec.live_bets_peak ?? 0
      );
      const players = Number(rec.player_count_final ?? rec.player_count_peak ?? 0);
      const roundId = String(rec.round_id ?? rec.id ?? '');
      const key = `${tsMs}|${roundId}|${crash.toFixed(4)}`;
      if (seen.has(key)) continue;
      seen.add(key);

      parsed.push({
        roundIdx: 0,
        timestampMs: tsMs,
        timestampIso: new Date(tsMs).toISOString(),
        crash: Math.round(crash * 100) / 100,
        totalBets: Number.isFinite(totalBets) ? totalBets : 0,
        players: Number.isFinite(players) ? players : 0,
        sessionId: String(rec.session_id ?? 'imported'),
      });
    } catch {
      // Skip malformed line without failing ingestion
    }
  }

  parsed.sort((a, b) => a.timestampMs - b.timestampMs);
  for (let i = 0; i < parsed.length; i++) {
    parsed[i].roundIdx = i + 1;
  }
  return parsed;
}

/**
 * Client-side Ring Buffer + Lazy Chunk Loader + Fault-Isolated Live Feed Engine.
 * Mirrors feed_reliability.py semantics in the browser terminal.
 */
export class ClientFeedBuffer {
  private archive: RoundTick[];
  private loadedStartIdx: number;
  private activeWindow: RoundTick[];
  private ringCapacity: number;
  private maxArchiveCapacity = 200000;
  private seenKeys = new Set<string>();
  private seenRing: string[] = new Array(25000);
  private seenHead = 0;
  private seenCount = 0;
  private liveRng = mulberry32(99501);

  public health: FeedHealth;

  constructor(initialArchive: RoundTick[], initialTail = 1500, ringCapacity = 50000) {
    this.archive =
      initialArchive.length > this.maxArchiveCapacity
        ? initialArchive.slice(-this.maxArchiveCapacity)
        : initialArchive;
    this.ringCapacity = ringCapacity;
    const start = Math.max(0, this.archive.length - initialTail);
    this.loadedStartIdx = start;
    this.activeWindow = this.archive.slice(start);
    for (const r of this.activeWindow) {
      const k = `${r.timestampMs}|${r.crash.toFixed(4)}`;
      this.recordSeenKey(k);
    }
    this.health = {
      state: 'ONLINE',
      totalAvailableRows: this.archive.length,
      loadedRows: this.activeWindow.length,
      chunkLoads: 1,
      dedupDropped: 0,
      reorderedCount: 0,
      consecutiveErrors: 0,
      backoffMs: 0,
      lastIngestMs: Date.now(),
      lastError: '',
    };
  }

  private recordSeenKey(k: string): void {
    if (this.seenKeys.has(k)) return;
    const cap = this.seenRing.length;
    if (this.seenCount >= cap) {
      const evicted = this.seenRing[this.seenHead];
      if (evicted) this.seenKeys.delete(evicted);
    } else {
      this.seenCount++;
    }
    this.seenRing[this.seenHead] = k;
    this.seenHead = (this.seenHead + 1) % cap;
    this.seenKeys.add(k);
  }

  public getRows(): RoundTick[] {
    return this.activeWindow;
  }

  public ensureEarlierHistory(chunkSize = 2500): boolean {
    if (this.loadedStartIdx <= 0) return false;
    const nextStart = Math.max(0, this.loadedStartIdx - chunkSize);
    const earlier = this.archive.slice(nextStart, this.loadedStartIdx);
    if (earlier.length === 0) return false;

    this.loadedStartIdx = nextStart;
    this.activeWindow = earlier.concat(this.activeWindow);
    if (this.activeWindow.length > this.ringCapacity) {
      const overflow = this.activeWindow.length - this.ringCapacity;
      this.activeWindow = this.activeWindow.slice(overflow);
      this.loadedStartIdx += overflow;
    }
    this.health = {
      ...this.health,
      loadedRows: this.activeWindow.length,
      chunkLoads: this.health.chunkLoads + 1,
    };
    return true;
  }

  public loadAllHistory(): void {
    if (this.loadedStartIdx === 0) return;
    const earlier = this.archive.slice(0, this.loadedStartIdx);
    this.loadedStartIdx = 0;
    this.activeWindow = earlier.concat(this.activeWindow);
    if (this.activeWindow.length > this.ringCapacity) {
      const overflow = this.activeWindow.length - this.ringCapacity;
      this.activeWindow = this.activeWindow.slice(overflow);
      this.loadedStartIdx = overflow;
    }
    this.health = {
      ...this.health,
      loadedRows: this.activeWindow.length,
      chunkLoads: this.health.chunkLoads + 1,
    };
  }

  public ingestBatch(incoming: RoundTick[]): number {
    let acceptedCount = 0;
    let needsSort = false;
    let lastTs = this.activeWindow.length
      ? this.activeWindow[this.activeWindow.length - 1].timestampMs
      : 0;

    for (const r of incoming) {
      const k = `${r.timestampMs}|${r.crash.toFixed(4)}`;
      if (this.seenKeys.has(k)) {
        this.health.dedupDropped += 1;
        continue;
      }
      this.recordSeenKey(k);
      if (r.timestampMs < lastTs) {
        needsSort = true;
        this.health.reorderedCount += 1;
      } else {
        lastTs = r.timestampMs;
      }
      this.activeWindow.push(r);
      this.archive.push(r);
      acceptedCount++;
    }

    if (needsSort) {
      this.activeWindow.sort((a, b) => a.timestampMs - b.timestampMs);
      this.archive.sort((a, b) => a.timestampMs - b.timestampMs);
    }
    if (this.activeWindow.length > this.ringCapacity) {
      const overflow = this.activeWindow.length - this.ringCapacity;
      this.activeWindow = this.activeWindow.slice(overflow);
      this.loadedStartIdx = Math.max(0, this.loadedStartIdx + overflow);
    }
    if (this.archive.length > this.maxArchiveCapacity) {
      const archOverflow = this.archive.length - this.maxArchiveCapacity;
      this.archive = this.archive.slice(archOverflow);
      this.loadedStartIdx = Math.max(0, this.loadedStartIdx - archOverflow);
    }
    if (acceptedCount > 0) {
      this.health = {
        ...this.health,
        state: 'ONLINE',
        totalAvailableRows: this.archive.length,
        loadedRows: this.activeWindow.length,
        consecutiveErrors: 0,
        backoffMs: 0,
        lastIngestMs: Date.now(),
        lastError: '',
      };
    }
    return acceptedCount;
  }

  public generateLiveTick(injectDuplicate = false): RoundTick[] {
    const prev = this.activeWindow[this.activeWindow.length - 1];
    const nextIdx = (prev?.roundIdx ?? 0) + 1;
    const nextTs = Math.max(Date.now(), (prev?.timestampMs ?? Date.now()) + 1500);
    const u = Math.max(0.0025, this.liveRng());
    const crash = Math.round(Math.min(450, Math.max(1.0, 0.97 / u)) * 100) / 100;
    const prevBets = prev?.totalBets ?? 3200;
    const prevPlayers = prev?.players ?? 480;
    const totalBets = Math.max(
      250,
      Math.round(prevBets + (this.liveRng() - 0.49) * 950)
    );
    const players = Math.max(
      80,
      Math.round(prevPlayers + (this.liveRng() - 0.49) * 85)
    );

    const tick: RoundTick = {
      roundIdx: nextIdx,
      timestampMs: nextTs,
      timestampIso: new Date(nextTs).toISOString(),
      crash,
      totalBets,
      players,
      sessionId: 'sess_live',
    };

    if (injectDuplicate && prev) {
      return [prev, tick];
    }
    return [tick];
  }
}
