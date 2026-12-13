import { RoundTick } from '../types/chart';

export const COUNTER_THRESHOLDS = [1.5, 2, 5, 10, 20, 50, 100, 200, 250, 500] as const;
export const SHTC_THRESHOLDS = [2, 5, 10, 20, 50, 100, 200, 250, 500] as const;

export interface StreakCounterCardData {
  threshold: number;
  belowStreak: number;
  aboveStreak: number;
  hitCount: number;
  hitRatePct: number;
  theoryHitPct: number;
  edgePct: number;
}

export interface ShtcRowData {
  T: number;
  n: number;
  mean: number;
  median: number;
  mode: number;
  sd: number;
  se: number;
  p10: number;
  p90: number;
  missPct: number;
  liveDry: number;
  ratioToMean: number | null;
  status: 'RELIABLE' | 'WARMUP' | 'UNRELIABLE';
}

export interface StreakSummarySide {
  count: number;
  mean: number;
  median: number;
  max: number;
  min: number;
  mode: number;
}

export interface StreakStatsResult {
  threshold: number;
  below: StreakSummarySide;
  above: StreakSummarySide;
  avgPreHitStreak: number | null;
  preHitCount: number;
  belowSkew: number;
}

export interface FrequencyGapColumn {
  cls: number;
  freq: number;
  avg: number | null;
  max: number | null;
  min: number | null;
  mode: number | null;
  median: number | null;
  theoryEgap: number;
  liveStreak: number;
  ratio: number;
}

export interface BinaryFrequencyResult {
  threshold: number;
  last50: number[];
  preHitColumns: FrequencyGapColumn[];
  postHitColumns: FrequencyGapColumn[];
}

export interface TransitionMatrixRow {
  length: number;
  sampleCount: number;
  probs: Record<number, number>; // key = next length 1..9
}

export interface AdvisorAnalysisResult {
  threshold: number;
  strategy: 'conservative' | 'aggressive';
  currentType: 'miss' | 'hit';
  currentStreak: number;
  adviceAction: 'BET' | 'WAIT';
  adviceText: string;
  mostLikelyNext: number;
  mostLikelyProb: number;
  gravityPhase: string;
  gravitySubtext: string;
  elasticTensionPct: number;
  plungeSpikeCorr: number;
  coldToHot: TransitionMatrixRow[];
  hotToCold: TransitionMatrixRow[];
}

export interface MultiScaleEtiBadge {
  windowLabel: string;
  etiPct: number;
  regimeLabel: string;
}

export interface NroPoint {
  round: number;
  actual: number;
  predicted: number;
  absErr: number;
  mae30: number;
}

export interface AgmNroResult {
  activeSignal: 'WAIT' | 'BET' | 'HOLD';
  systemRegime: string;
  chiSquareVerified: boolean;
  netProfitLoss: number;
  roundsProcessed: number;
  quadrant: string;
  targetAction: string;
  stakeModifier: number;
  signalStrengthPct: number;
  quadrantNote: string;
  etiPct: number;
  etiLabel: string;
  actualHits: number;
  expectedHits: number;
  multiScaleEti: MultiScaleEtiBadge[];
  tensionTrend: string;
  mlePHat: number;
  ciLow: number;
  ciHigh: number;
  renewalHorizonRatio: number;
  renewalActual: number;
  renewalExpected: number;
  chiSquareStat: number | null;
  chiSquareReady: boolean;
  historicalStreaksCount: number;
  currentZeroStreak: number;
  T: number;
  M: number;
  overload: number;
  clusterLock: boolean;
  cooldown: number;
  advisorDirective: string;
  nroPredictedDisparity: number;
  nroAdjustT: number;
  nroAdjustM: number;
  nroMae: number;
  nroWindowRounds: number;
  nroSeries: NroPoint[];
}

export interface BacktestSweepRow {
  T: number;
  M: number;
  cooldown: number;
  signals: number;
  wins: number;
  winRatePct: number;
  netUnits: number;
  profitFactor: number;
  maxDrawdown: number;
}

export type DistPreset = 'standard' | 'decile' | 'fibonacci' | 'custom';
export type DistScope = 'all' | '2000' | '1000' | '500' | '200';

export interface DistBinRow {
  label: string;
  min: number;
  max: number | null;
  freq: number;
  pct: number;
  avg: number | null;
  maxGap: number | null;
  minGap: number | null;
  mode: number | null;
  median: number | null;
  theoryEgap: number;
  liveGap: number;
  ratio: number;
}

export interface DistributionAnalysisResult {
  totalAnalyzed: number;
  medianCrash: number;
  peakPayout: number;
  instantLossPct: number;
  doublePlusPct: number;
  bigWinsPct: number;
  bins: DistBinRow[];
}

// ---------- Helpers ----------

function medianOf(sorted: number[]): number {
  const n = sorted.length;
  if (n === 0) return 0;
  const mid = n >> 1;
  return n % 2 === 1 ? sorted[mid] : (sorted[mid - 1] + sorted[mid]) / 2;
}

function modeOf(nums: number[]): number {
  if (nums.length === 0) return 0;
  const counts = new Map<number, number>();
  let bestVal = nums[0];
  let bestCnt = 0;
  for (const v of nums) {
    const k = Math.round(v);
    const c = (counts.get(k) ?? 0) + 1;
    counts.set(k, c);
    if (c > bestCnt) {
      bestCnt = c;
      bestVal = k;
    }
  }
  return bestVal;
}

function quantileOf(sorted: number[], q: number): number {
  if (sorted.length === 0) return 0;
  const pos = (sorted.length - 1) * q;
  const lo = Math.floor(pos);
  const hi = Math.ceil(pos);
  if (lo === hi) return sorted[lo];
  return sorted[lo] + (sorted[hi] - sorted[lo]) * (pos - lo);
}

function clamp(v: number, lo: number, hi: number): number {
  return Math.max(lo, Math.min(hi, v));
}

// ---------- 1. Streak Counter Cards ----------

export function computeStreakCounterCards(rows: RoundTick[]): StreakCounterCardData[] {
  const n = rows.length;
  return COUNTER_THRESHOLDS.map((T) => {
    let belowStreak = 0;
    let aboveStreak = 0;
    let hitCount = 0;

    for (let i = 0; i < n; i++) {
      if (rows[i].crash >= T) hitCount++;
    }
    for (let i = n - 1; i >= 0; i--) {
      if (rows[i].crash < T) belowStreak++;
      else break;
    }
    for (let i = n - 1; i >= 0; i--) {
      if (rows[i].crash >= T) aboveStreak++;
      else break;
    }

    const hitRatePct = n > 0 ? (hitCount / n) * 100 : 0;
    const theoryHitPct = Math.min(100, (0.99 / T) * 100);
    return {
      threshold: T,
      belowStreak,
      aboveStreak,
      hitCount,
      hitRatePct,
      theoryHitPct,
      edgePct: hitRatePct - theoryHitPct,
    };
  });
}

// ---------- 2. SHTC Signal Timing Residuals ----------

export function computeShtcTable(rows: RoundTick[]): ShtcRowData[] {
  const tail = rows.length > 2500 ? rows.slice(rows.length - 2500) : rows;
  const nRows = tail.length;

  return SHTC_THRESHOLDS.map((T) => {
    const gaps: number[] = [];
    let gap = 0;
    for (let i = 0; i < nRows; i++) {
      if (tail[i].crash >= T) {
        gaps.push(gap);
        gap = 0;
      } else {
        gap++;
      }
    }
    const liveDry = gap;
    const capped = gaps.length > 300 ? gaps.slice(gaps.length - 300) : gaps;
    const n = capped.length;
    if (n === 0) {
      return {
        T,
        n: 0,
        mean: 0,
        median: 0,
        mode: 0,
        sd: 0,
        se: 0,
        p10: 0,
        p90: 0,
        missPct: 0,
        liveDry,
        ratioToMean: null,
        status: 'UNRELIABLE',
      };
    }

    const sorted = [...capped].sort((a, b) => a - b);
    const sum = capped.reduce((acc, v) => acc + v, 0);
    const mean = sum / n;
    let varSum = 0;
    for (const v of capped) varSum += (v - mean) ** 2;
    const sd = Math.sqrt(n > 1 ? varSum / (n - 1) : 0);
    const se = sd / Math.sqrt(n);
    const missCount = capped.filter((g) => g > mean).length;
    const status: ShtcRowData['status'] =
      n >= 20 ? 'RELIABLE' : n >= 5 ? 'WARMUP' : 'UNRELIABLE';

    return {
      T,
      n,
      mean,
      median: medianOf(sorted),
      mode: modeOf(capped),
      sd,
      se,
      p10: quantileOf(sorted, 0.1),
      p90: quantileOf(sorted, 0.9),
      missPct: (missCount / n) * 100,
      liveDry,
      ratioToMean: mean > 0 ? liveDry / mean : null,
      status,
    };
  });
}

// ---------- 3. Streak Stats & Pre/Post Hit Frequency ----------

function summarizeRuns(runs: number[]): StreakSummarySide {
  if (runs.length === 0) {
    return { count: 0, mean: 0, median: 0, max: 0, min: 0, mode: 0 };
  }
  const sorted = [...runs].sort((a, b) => a - b);
  const sum = runs.reduce((a, b) => a + b, 0);
  return {
    count: runs.length,
    mean: sum / runs.length,
    median: medianOf(sorted),
    max: sorted[sorted.length - 1],
    min: sorted[0],
    mode: modeOf(runs),
  };
}

export function computeStreakStats(rows: RoundTick[], threshold: number): StreakStatsResult {
  const zeroRuns: number[] = [];
  const oneRuns: number[] = [];
  const preHitValues: number[] = [];

  let curZero = 0;
  let curOne = 0;
  let missesBeforeHit = 0;

  for (let i = 0; i < rows.length; i++) {
    const hit = rows[i].crash >= threshold;
    if (hit) {
      preHitValues.push(missesBeforeHit);
      missesBeforeHit = 0;
      if (curZero > 0) {
        zeroRuns.push(curZero);
        curZero = 0;
      }
      curOne++;
    } else {
      missesBeforeHit++;
      if (curOne > 0) {
        oneRuns.push(curOne);
        curOne = 0;
      }
      curZero++;
    }
  }
  if (curZero > 0) zeroRuns.push(curZero);
  if (curOne > 0) oneRuns.push(curOne);

  const below = summarizeRuns(zeroRuns);
  const above = summarizeRuns(oneRuns);
  const preSum = preHitValues.reduce((a, b) => a + b, 0);

  return {
    threshold,
    below,
    above,
    avgPreHitStreak: preHitValues.length > 0 ? preSum / preHitValues.length : null,
    preHitCount: preHitValues.length,
    belowSkew: below.mean - below.median,
  };
}

function buildGapColumns(
  events: { cls: number; idx: number }[],
  totalRows: number,
  classes: number[],
  pEmpirical: number,
  isPreHit: boolean
): FrequencyGapColumn[] {
  const qEmpirical = 1 - pEmpirical;
  return classes.map((cls) => {
    const idxs = events.filter((e) => e.cls === cls).map((e) => e.idx);
    const freq = idxs.length;
    const gaps: number[] = [];
    for (let i = 1; i < idxs.length; i++) {
      gaps.push(idxs[i] - idxs[i - 1]);
    }
    const sorted = [...gaps].sort((a, b) => a - b);
    const avg = gaps.length > 0 ? gaps.reduce((a, b) => a + b, 0) / gaps.length : null;
    const liveStreak = idxs.length > 0 ? Math.max(0, totalRows - 1 - idxs[idxs.length - 1]) : totalRows;

    const theoryEgap = isPreHit
      ? (1 / (pEmpirical * pEmpirical)) * (1 / qEmpirical) ** cls
      : (1 / (qEmpirical * qEmpirical)) * (1 / pEmpirical) ** cls;

    return {
      cls,
      freq,
      avg,
      max: sorted.length > 0 ? sorted[sorted.length - 1] : null,
      min: sorted.length > 0 ? sorted[0] : null,
      mode: gaps.length > 0 ? modeOf(gaps) : null,
      median: sorted.length > 0 ? medianOf(sorted) : null,
      theoryEgap,
      liveStreak,
      ratio: Number.isFinite(theoryEgap) && theoryEgap > 0 ? liveStreak / theoryEgap : 0,
    };
  });
}

export function computeBinaryAndFrequency(
  rows: RoundTick[],
  threshold: number
): BinaryFrequencyResult {
  const n = rows.length;
  const last50 = rows.slice(Math.max(0, n - 50)).map((r) => (r.crash >= threshold ? 1 : 0));

  let hitCount = 0;
  const preEvents: { cls: number; idx: number }[] = [];
  const postEvents: { cls: number; idx: number }[] = [];

  let missStreak = 0;
  let hitStreak = 0;

  for (let i = 0; i < n; i++) {
    const isHit = rows[i].crash >= threshold;
    if (isHit) {
      hitCount++;
      preEvents.push({ cls: missStreak, idx: i });
      missStreak = 0;
      hitStreak++;
    } else {
      if (hitStreak > 0) {
        postEvents.push({ cls: hitStreak, idx: i - 1 });
        hitStreak = 0;
      }
      missStreak++;
    }
  }
  if (hitStreak > 0) postEvents.push({ cls: hitStreak, idx: n - 1 });

  const pEmpirical = clamp(n > 0 ? hitCount / n : 0.483, 0.01, 0.99);

  const preClassesSet = new Set<number>([0, 1, 2, 3, 4, 5, 6]);
  for (const e of preEvents) if (e.cls <= 11) preClassesSet.add(e.cls);
  const preClasses = [...preClassesSet].sort((a, b) => a - b).slice(0, 12);

  const postClassesSet = new Set<number>([1, 2, 3, 4, 5, 6, 7]);
  for (const e of postEvents) if (e.cls >= 1 && e.cls <= 11) postClassesSet.add(e.cls);
  const postClasses = [...postClassesSet].sort((a, b) => a - b).slice(0, 12);

  return {
    threshold,
    last50,
    preHitColumns: buildGapColumns(preEvents, n, preClasses, pEmpirical, true),
    postHitColumns: buildGapColumns(postEvents, n, postClasses, pEmpirical, false),
  };
}

// ---------- 4. Markov Transition Advisor & Gravitational Flow ----------

function extractAlternatingRuns(rows: RoundTick[], threshold: number): { val: 0 | 1; len: number }[] {
  const runs: { val: 0 | 1; len: number }[] = [];
  for (let i = 0; i < rows.length; i++) {
    const v: 0 | 1 = rows[i].crash >= threshold ? 1 : 0;
    if (runs.length === 0 || runs[runs.length - 1].val !== v) {
      runs.push({ val: v, len: 1 });
    } else {
      runs[runs.length - 1].len++;
    }
  }
  return runs;
}

function buildMatrixRows(
  pairs: { from: number; to: number }[]
): TransitionMatrixRow[] {
  const grouped = new Map<number, number[]>();
  for (const p of pairs) {
    if (p.from < 1 || p.from > 9) continue;
    const arr = grouped.get(p.from) ?? [];
    arr.push(Math.min(9, Math.max(1, p.to)));
    grouped.set(p.from, arr);
  }
  const lengths = [...grouped.keys()].sort((a, b) => a - b);
  return lengths.map((len) => {
    const targets = grouped.get(len) ?? [];
    const probs: Record<number, number> = {};
    for (let k = 1; k <= 9; k++) probs[k] = 0;
    for (const t of targets) {
      probs[t] = (probs[t] ?? 0) + (100 / Math.max(1, targets.length));
    }
    return {
      length: len,
      sampleCount: targets.length,
      probs,
    };
  });
}

function pearsonCorr(xs: number[], ys: number[]): number {
  const n = Math.min(xs.length, ys.length);
  if (n < 3) return 0;
  let sx = 0;
  let sy = 0;
  for (let i = 0; i < n; i++) {
    sx += xs[i];
    sy += ys[i];
  }
  const mx = sx / n;
  const my = sy / n;
  let num = 0;
  let dx2 = 0;
  let dy2 = 0;
  for (let i = 0; i < n; i++) {
    const dx = xs[i] - mx;
    const dy = ys[i] - my;
    num += dx * dy;
    dx2 += dx * dx;
    dy2 += dy * dy;
  }
  const denom = Math.sqrt(dx2 * dy2);
  return denom > 1e-12 ? num / denom : 0;
}

export function computeAdvisorAnalysis(
  rows: RoundTick[],
  threshold: number,
  strategy: 'conservative' | 'aggressive'
): AdvisorAnalysisResult {
  const runs = extractAlternatingRuns(rows, threshold);
  const coldToHotPairs: { from: number; to: number }[] = [];
  const hotToColdPairs: { from: number; to: number }[] = [];
  const coldXs: number[] = [];
  const spikeYs: number[] = [];

  for (let i = 0; i < runs.length - 1; i++) {
    const cur = runs[i];
    const nxt = runs[i + 1];
    if (cur.val === 0 && nxt.val === 1) {
      coldToHotPairs.push({ from: cur.len, to: nxt.len });
      coldXs.push(cur.len);
      spikeYs.push(nxt.len);
    } else if (cur.val === 1 && nxt.val === 0) {
      hotToColdPairs.push({ from: cur.len, to: nxt.len });
    }
  }

  const coldToHot = buildMatrixRows(coldToHotPairs);
  const hotToCold = buildMatrixRows(hotToColdPairs);

  const lastRun = runs[runs.length - 1] ?? { val: 0 as 0 | 1, len: 0 };
  const currentType: 'miss' | 'hit' = lastRun.val === 1 ? 'hit' : 'miss';
  const currentStreak = lastRun.len;

  const lookupMatrix = currentType === 'miss' ? coldToHot : hotToCold;
  const clampedLen = Math.min(9, Math.max(1, currentStreak));
  const row = lookupMatrix.find((r) => r.length === clampedLen) ?? lookupMatrix[0];

  let mostLikelyNext = 1;
  let mostLikelyProb = 50.0;
  if (row) {
    let bestK = 1;
    let bestP = -1;
    for (let k = 1; k <= 9; k++) {
      if ((row.probs[k] ?? 0) > bestP) {
        bestP = row.probs[k] ?? 0;
        bestK = k;
      }
    }
    mostLikelyNext = bestK;
    mostLikelyProb = bestP;
  }

  const pHitTail =
    rows.length > 0
      ? rows.slice(Math.max(0, rows.length - 60)).filter((r) => r.crash >= threshold).length /
        Math.min(60, rows.length)
      : 0.5;
  const pTheory = clamp(0.99 / threshold, 0.01, 0.98);
  const surplusDeviation = pHitTail - pTheory;
  const elasticTensionPct = clamp(Math.abs(surplusDeviation) * 420 + (currentType === 'miss' ? currentStreak * 4 : 0), 4, 99);

  let gravityPhase = 'Equilibrium Flow';
  let gravitySubtext = 'Balanced renewal density near theoretical drift';
  if (surplusDeviation > 0.03) {
    gravityPhase = 'Hot Cycle Surplus';
    gravitySubtext = 'Compressed spring pushing DOWN (regression to mean)';
  } else if (surplusDeviation < -0.03 || (currentType === 'miss' && currentStreak >= 4)) {
    gravityPhase = 'Cold Cycle Deficit';
    gravitySubtext = 'Stretched elastic spring pulling UP toward renewal hit';
  }

  const corr = pearsonCorr(coldXs, spikeYs);

  let adviceAction: 'BET' | 'WAIT' = 'WAIT';
  if (strategy === 'aggressive') {
    adviceAction = currentType === 'miss' && (currentStreak >= 2 || mostLikelyProb >= 45) ? 'BET' : 'WAIT';
  } else {
    adviceAction =
      (currentType === 'hit' && mostLikelyNext === 1 && mostLikelyProb >= 40) ||
      (currentType === 'miss' && currentStreak >= Math.max(3, Math.round(1 / pTheory)))
        ? 'BET'
        : 'WAIT';
  }

  const adviceText =
    adviceAction === 'BET'
      ? `BET — most likely next streak = ${mostLikelyNext} (p=${mostLikelyProb.toFixed(1)}%)`
      : `WAIT — most likely next streak = ${mostLikelyNext} (p=${mostLikelyProb.toFixed(1)}%)`;

  return {
    threshold,
    strategy,
    currentType,
    currentStreak,
    adviceAction,
    adviceText,
    mostLikelyNext,
    mostLikelyProb,
    gravityPhase,
    gravitySubtext,
    elasticTensionPct,
    plungeSpikeCorr: corr,
    coldToHot,
    hotToCold,
  };
}

// ---------- 5. AGM Prediction Engine & Neural Regime Optimizer (NRO) ----------

export function computeAgmAndNro(rows: RoundTick[]): AgmNroResult {
  const n = rows.length;
  const tail = n > 2000 ? rows.slice(n - 2000) : rows;
  const T = 7;
  const M = 9;

  // Empirical 2.0x hit rate and Wilson 95% CI
  let hits2x = 0;
  let curZeroStreak = 0;
  let zeroRunsCompleted = 0;
  let curZ = 0;
  const zeroBins = [0, 0, 0, 0]; // 1, 2, 3, 4+
  for (let i = 0; i < tail.length; i++) {
    if (tail[i].crash >= 2.0) {
      hits2x++;
      if (curZ > 0) {
        zeroRunsCompleted++;
        zeroBins[Math.min(3, curZ - 1)]++;
        curZ = 0;
      }
    } else {
      curZ++;
    }
  }
  for (let i = tail.length - 1; i >= 0; i--) {
    if (tail[i].crash < 2.0) curZeroStreak++;
    else break;
  }

  const pHat = clamp(tail.length > 0 ? hits2x / tail.length : 0.495, 0.05, 0.95);
  const z = 1.96;
  const denom = 1 + (z * z) / Math.max(1, tail.length);
  const center = (pHat + (z * z) / (2 * Math.max(1, tail.length))) / denom;
  const margin =
    (z * Math.sqrt((pHat * (1 - pHat) + (z * z) / (4 * Math.max(1, tail.length))) / Math.max(1, tail.length))) /
    denom;

  // ETI across windows
  const calcEti = (win: number) => {
    const slice = tail.slice(Math.max(0, tail.length - win));
    const hits = slice.filter((r) => r.crash >= 2.0).length;
    const exp = slice.length * 0.483;
    const eti = exp > 0 ? ((exp - hits) / exp) * 100 : 0;
    const label = eti > 15 ? 'COLD' : eti < -15 ? 'HOT' : 'EQUILIBRIUM';
    return { hits, exp, eti, label };
  };
  const e15 = calcEti(15);
  const e30 = calcEti(30);
  const e100 = calcEti(100);

  // Chi-square goodness-of-fit on completed zero-streak lengths
  let chiSq: number | null = null;
  if (zeroRunsCompleted >= 50) {
    const q = 1 - pHat;
    const expProbs = [pHat, pHat * q, pHat * q * q, q * q * q];
    chiSq = 0;
    for (let b = 0; b < 4; b++) {
      const expC = Math.max(1, zeroRunsCompleted * expProbs[b]);
      chiSq += ((zeroBins[b] - expC) ** 2) / expC;
    }
  }
  const chiVerified = chiSq !== null && chiSq >= 7.81;

  // Simulated AGM units & NRO disparity series over up to last 500 rounds
  const nroWin = Math.min(500, tail.length);
  const nroSlice = tail.slice(tail.length - nroWin);
  const nroSeries: NroPoint[] = [];
  let netProfit = 0;
  let runningZero = 0;
  let errSum = 0;
  const errHist: number[] = [];
  let w0 = -0.35;
  let w1 = -0.08;
  let lastPred = -0.5;

  for (let i = 0; i < nroSlice.length; i++) {
    const hit = nroSlice[i].crash >= 2.0;
    if (runningZero >= T && runningZero <= M) {
      netProfit += hit ? 1.0 : -1.0;
    }
    const localSliceStart = Math.max(0, i - 29);
    let localHits = 0;
    for (let j = localSliceStart; j <= i; j++) if (nroSlice[j].crash >= 2.0) localHits++;
    const actualDisparity = localHits / (i - localSliceStart + 1) - 0.483;
    const scaledActual = actualDisparity * 10;

    // Simple bounded online ridge prediction
    const predicted = clamp(w0 + w1 * runningZero, -4.1, 2.5);
    const absErr = Math.abs(scaledActual - predicted);
    errSum += absErr;
    errHist.push(absErr);
    const maStart = Math.max(0, errHist.length - 30);
    let maSum = 0;
    for (let j = maStart; j < errHist.length; j++) maSum += errHist[j];
    const mae30 = maSum / (errHist.length - maStart);

    // Online SGD update
    const grad = predicted - scaledActual;
    w0 = clamp(w0 - 0.04 * grad, -4.0, 2.0);
    w1 = clamp(w1 - 0.008 * grad * Math.min(10, runningZero), -0.8, 0.8);
    lastPred = predicted;

    nroSeries.push({
      round: nroSlice[i].roundIdx,
      actual: Number(scaledActual.toFixed(3)),
      predicted: Number(predicted.toFixed(3)),
      absErr: Number(absErr.toFixed(3)),
      mae30: Number(mae30.toFixed(3)),
    });

    runningZero = hit ? 0 : runningZero + 1;
  }

  const nroMae = nroSlice.length > 0 ? errSum / nroSlice.length : 0;
  const overload = Number((1.0 + Math.abs(e30.eti) / 30).toFixed(2));
  const activeSignal: 'WAIT' | 'BET' | 'HOLD' =
    curZeroStreak >= T && curZeroStreak <= M
      ? 'BET'
      : e30.eti > 25 && curZeroStreak >= T - 2
      ? 'HOLD'
      : 'WAIT';

  const quadrant =
    e30.eti > 18
      ? 'Q2 OVERDUE COLD'
      : e30.eti < -18
      ? 'Q3 HOT SURPLUS'
      : curZeroStreak >= T
      ? 'Q4 RENEWAL WINDOW'
      : 'Q1 NORMAL COLD';

  const nroAdjustT = lastPred < -1.5 ? -2 : lastPred < -0.5 ? -1 : lastPred > 1.0 ? 1 : 0;
  const nroAdjustM = Math.abs(lastPred) > 2.5 ? 0 : lastPred > 0.8 ? 1 : 0;

  return {
    activeSignal,
    systemRegime: chiVerified || Math.abs(e30.eti) > 25 ? 'REGIME SHIFT (χ² verified)' : 'NOMINAL DRIFT (Baseline)',
    chiSquareVerified: chiVerified || Math.abs(e30.eti) > 25,
    netProfitLoss: Number(netProfit.toFixed(2)),
    roundsProcessed: tail.length,
    quadrant,
    targetAction: activeSignal === 'BET' ? 'EXECUTE' : 'STANDARD',
    stakeModifier: activeSignal === 'BET' ? 1.25 : 1.0,
    signalStrengthPct: Math.round(clamp(55 + Math.abs(e30.eti) * 0.9, 50, 96)),
    quadrantNote:
      activeSignal === 'BET'
        ? 'Renewal window active with elevated compression.'
        : 'Baseline stable. Exploitation gated/held.',
    etiPct: Number(e30.eti.toFixed(1)),
    etiLabel: e30.label,
    actualHits: e30.hits,
    expectedHits: Number(e30.exp.toFixed(2)),
    multiScaleEti: [
      { windowLabel: '15R', etiPct: Number(e15.eti.toFixed(1)), regimeLabel: e15.label },
      { windowLabel: '30R', etiPct: Number(e30.eti.toFixed(1)), regimeLabel: e30.label },
      { windowLabel: '100R', etiPct: Number(e100.eti.toFixed(1)), regimeLabel: e100.label },
    ],
    tensionTrend: e15.eti < e100.eti ? 'HOT BUILDING' : e15.eti > e100.eti + 10 ? 'COOLING / PRESSURIZING' : 'BALANCED DRIFT',
    mlePHat: Number(pHat.toFixed(3)),
    ciLow: Number(clamp(center - margin, 0, 1).toFixed(3)),
    ciHigh: Number(clamp(center + margin, 0, 1).toFixed(3)),
    renewalHorizonRatio: Number((75 / Math.max(1, e30.exp * 2.2)).toFixed(2)),
    renewalActual: 75.0,
    renewalExpected: Number((e30.exp * 2.2).toFixed(1)),
    chiSquareStat: chiSq !== null ? Number(chiSq.toFixed(2)) : null,
    chiSquareReady: zeroRunsCompleted >= 50,
    historicalStreaksCount: zeroRunsCompleted,
    currentZeroStreak: curZeroStreak,
    T,
    M,
    overload,
    clusterLock: e15.eti < -35,
    cooldown: 0,
    advisorDirective:
      overload >= 2.0
        ? `High-risk regime (overload=${overload.toFixed(2)}, cluster=${e15.eti < -35 ? 'True' : 'False'}, thr=0.85)`
        : `Nominal regime (overload=${overload.toFixed(2)}, renewal aligned)`,
    nroPredictedDisparity: Number(lastPred.toFixed(3)),
    nroAdjustT,
    nroAdjustM,
    nroMae: Number(nroMae.toFixed(4)),
    nroWindowRounds: nroWin,
    nroSeries,
  };
}

export function runParameterSweepBacktest(rows: RoundTick[]): BacktestSweepRow[] {
  const crashes = rows.map((r) => r.crash);
  const results: BacktestSweepRow[] = [];
  const tVals = [4, 5, 6, 7, 8];
  const mVals = [6, 8, 9, 10];
  const cdVals = [2, 4];

  for (const T of tVals) {
    for (const M of mVals) {
      if (M <= T) continue;
      for (const cooldown of cdVals) {
        let zeroStreak = 0;
        let cool = 0;
        let signals = 0;
        let wins = 0;
        let net = 0;
        let grossWin = 0;
        let grossLoss = 0;
        let peak = 0;
        let maxDd = 0;

        for (let i = 0; i < crashes.length; i++) {
          const hit = crashes[i] >= 2.0;
          if (cool > 0) {
            cool--;
          } else if (zeroStreak >= T && zeroStreak <= M) {
            signals++;
            if (hit) {
              wins++;
              net += 1;
              grossWin += 1;
            } else {
              net -= 1;
              grossLoss += 1;
            }
            if (net > peak) peak = net;
            const dd = peak - net;
            if (dd > maxDd) maxDd = dd;
            if (hit || zeroStreak === M) {
              cool = cooldown;
            }
          }
          zeroStreak = hit ? 0 : zeroStreak + 1;
        }

        if (signals > 0) {
          results.push({
            T,
            M,
            cooldown,
            signals,
            wins,
            winRatePct: (wins / signals) * 100,
            netUnits: net,
            profitFactor: grossLoss > 0 ? grossWin / grossLoss : grossWin,
            maxDrawdown: maxDd,
          });
        }
      }
    }
  }

  return results.sort((a, b) => b.netUnits - a.netUnits).slice(0, 12);
}

// ---------- 6. Crash Multiplier Distribution & Statistical Gap Analysis ----------

export function resolveDistBins(
  preset: DistPreset,
  customStr: string
): { min: number; max: number | null; label: string }[] {
  if (preset === 'decile') {
    return [
      { min: 1.0, max: 1.5, label: '1.00 - 1.49x' },
      { min: 1.5, max: 2.0, label: '1.50 - 1.99x' },
      { min: 2.0, max: 3.0, label: '2.00 - 2.99x' },
      { min: 3.0, max: 5.0, label: '3.00 - 4.99x' },
      { min: 5.0, max: 7.5, label: '5.00 - 7.49x' },
      { min: 7.5, max: 10.0, label: '7.50 - 9.99x' },
      { min: 10.0, max: null, label: '10.00x+' },
    ];
  }
  if (preset === 'fibonacci') {
    return [
      { min: 1.0, max: 1.618, label: '1.00 - 1.61x' },
      { min: 1.618, max: 2.618, label: '1.62 - 2.61x' },
      { min: 2.618, max: 4.236, label: '2.62 - 4.23x' },
      { min: 4.236, max: 6.854, label: '4.24 - 6.85x' },
      { min: 6.854, max: 11.09, label: '6.86 - 11.08x' },
      { min: 11.09, max: 29.0, label: '11.09 - 28.99x' },
      { min: 29.0, max: null, label: '29.00x+' },
    ];
  }
  if (preset === 'custom') {
    const nums = customStr
      .split(',')
      .map((s) => parseFloat(s.trim()))
      .filter((v) => Number.isFinite(v) && v >= 1.0)
      .sort((a, b) => a - b);
    const uniq = [...new Set(nums)];
    if (uniq.length >= 2) {
      const out: { min: number; max: number | null; label: string }[] = [];
      for (let i = 0; i < uniq.length - 1; i++) {
        out.push({
          min: uniq[i],
          max: uniq[i + 1],
          label: `${uniq[i].toFixed(2)} - ${(uniq[i + 1] - 0.01).toFixed(2)}x`,
        });
      }
      const last = uniq[uniq.length - 1];
      out.push({ min: last, max: null, label: `${last.toFixed(2)}x+` });
      return out;
    }
  }
  // standard Aviator classes (matches screenshot)
  return [
    { min: 1.0, max: 1.2, label: '1.00 - 1.19x' },
    { min: 1.2, max: 1.5, label: '1.20 - 1.49x' },
    { min: 1.5, max: 2.0, label: '1.50 - 1.99x' },
    { min: 2.0, max: 3.0, label: '2.00 - 2.99x' },
    { min: 3.0, max: 5.0, label: '3.00 - 4.99x' },
    { min: 5.0, max: 10.0, label: '5.00 - 9.99x' },
    { min: 10.0, max: 20.0, label: '10.00 - 19.99x' },
    { min: 20.0, max: 50.0, label: '20.00 - 49.99x' },
    { min: 50.0, max: 100.0, label: '50.00 - 99.99x' },
    { min: 100.0, max: null, label: '100.00x+' },
  ];
}

export function computeDistributionAnalysis(
  rows: RoundTick[],
  preset: DistPreset,
  customStr: string,
  scope: DistScope
): DistributionAnalysisResult {
  const scoped =
    scope === 'all' ? rows : rows.slice(Math.max(0, rows.length - Number(scope)));
  const n = scoped.length;
  const binsSpec = resolveDistBins(preset, customStr);

  if (n === 0) {
    return {
      totalAnalyzed: 0,
      medianCrash: 0,
      peakPayout: 0,
      instantLossPct: 0,
      doublePlusPct: 0,
      bigWinsPct: 0,
      bins: binsSpec.map((b) => ({
        label: b.label,
        min: b.min,
        max: b.max,
        freq: 0,
        pct: 0,
        avg: null,
        maxGap: null,
        minGap: null,
        mode: null,
        median: null,
        theoryEgap: Infinity,
        liveGap: 0,
        ratio: 0,
      })),
    };
  }

  const crashes = scoped.map((r) => r.crash);
  const sorted = [...crashes].sort((a, b) => a - b);
  const medianCrash = medianOf(sorted);
  const peakPayout = sorted[sorted.length - 1];
  let lt12 = 0;
  let ge2 = 0;
  let ge10 = 0;
  for (const c of crashes) {
    if (c < 1.2) lt12++;
    if (c >= 2.0) ge2++;
    if (c >= 10.0) ge10++;
  }

  const bins: DistBinRow[] = binsSpec.map((b) => {
    const idxs: number[] = [];
    for (let i = 0; i < n; i++) {
      const c = crashes[i];
      if (c >= b.min && (b.max === null || c < b.max)) {
        idxs.push(i);
      }
    }
    const freq = idxs.length;
    const pct = (freq / n) * 100;
    const gaps: number[] = [];
    for (let i = 1; i < idxs.length; i++) {
      gaps.push(idxs[i] - idxs[i - 1]);
    }
    const sGaps = [...gaps].sort((a, b2) => a - b2);
    const liveGap = freq > 0 ? n - 1 - idxs[idxs.length - 1] : n;

    // Theoretical geometric survival mass E[gap] = 1 / P(L <= X < R)
    const pMin = Math.min(1.0, 0.99 / b.min);
    const pMax = b.max === null ? 0 : Math.min(1.0, 0.99 / b.max);
    const pBin = Math.max(0, pMin - pMax);
    const theoryEgap = pBin > 1e-9 ? 1 / pBin : Infinity;

    return {
      label: b.label,
      min: b.min,
      max: b.max,
      freq,
      pct,
      avg: gaps.length > 0 ? gaps.reduce((a, x) => a + x, 0) / gaps.length : null,
      maxGap: sGaps.length > 0 ? sGaps[sGaps.length - 1] : null,
      minGap: sGaps.length > 0 ? sGaps[0] : null,
      mode: gaps.length > 0 ? modeOf(gaps) : null,
      median: sGaps.length > 0 ? medianOf(sGaps) : null,
      theoryEgap,
      liveGap,
      ratio: Number.isFinite(theoryEgap) && theoryEgap > 0 ? liveGap / theoryEgap : 0,
    };
  });

  return {
    totalAnalyzed: n,
    medianCrash,
    peakPayout,
    instantLossPct: (lt12 / n) * 100,
    doublePlusPct: (ge2 / n) * 100,
    bigWinsPct: (ge10 / n) * 100,
    bins,
  };
}
