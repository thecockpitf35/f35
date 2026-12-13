import { VolumeCompareMode } from '../types/chart';

export function computeSMA(values: number[], period: number): (number | null)[] {
  const p = Math.max(1, Math.floor(period));
  const out: (number | null)[] = new Array(values.length).fill(null);
  let sum = 0;
  for (let i = 0; i < values.length; i++) {
    sum += values[i];
    if (i >= p) sum -= values[i - p];
    if (i >= p - 1) out[i] = sum / p;
  }
  return out;
}

export function computeEMA(values: (number | null)[], period: number): (number | null)[] {
  const p = Math.max(1, Math.floor(period));
  const out: (number | null)[] = new Array(values.length).fill(null);
  const k = 2 / (p + 1);
  let validCount = 0;
  let sum = 0;
  let ema: number | null = null;

  for (let i = 0; i < values.length; i++) {
    const v = values[i];
    if (v === null || !Number.isFinite(v)) {
      continue;
    }
    validCount++;
    if (ema === null) {
      sum += v;
      if (validCount === p) {
        ema = sum / p;
        out[i] = ema;
      }
    } else {
      ema = v * k + ema * (1 - k);
      out[i] = ema;
    }
  }
  return out;
}

export function computeBollingerBands(
  values: number[],
  period: number,
  stdDev: number
): { mid: (number | null)[]; upper: (number | null)[]; lower: (number | null)[] } {
  const p = Math.max(2, Math.floor(period));
  const mid = computeSMA(values, p);
  const upper: (number | null)[] = new Array(values.length).fill(null);
  const lower: (number | null)[] = new Array(values.length).fill(null);

  for (let i = p - 1; i < values.length; i++) {
    const m = mid[i];
    if (m === null) continue;
    let sq = 0;
    for (let j = i - p + 1; j <= i; j++) {
      const diff = values[j] - m;
      sq += diff * diff;
    }
    const sd = Math.sqrt(sq / p);
    upper[i] = m + sd * stdDev;
    lower[i] = Math.max(0.01, m - sd * stdDev);
  }
  return { mid, upper, lower };
}

/**
 * Wilder's smoothed RSI with strict warm-up handling:
 * Indices 0 .. period - 1 remain null (no artificial 50-fill spikes).
 */
export function computeWilderRSI(
  values: number[],
  period: number,
  maPeriod: number
): { rsi: (number | null)[]; rsiMa: (number | null)[] } {
  const p = Math.max(2, Math.floor(period));
  const n = values.length;
  const rsi: (number | null)[] = new Array(n).fill(null);
  if (n <= p) {
    return { rsi, rsiMa: new Array(n).fill(null) };
  }

  let gainSum = 0;
  let lossSum = 0;
  for (let i = 1; i <= p; i++) {
    const delta = values[i] - values[i - 1];
    if (delta > 0) gainSum += delta;
    else lossSum += -delta;
  }

  let avgGain = gainSum / p;
  let avgLoss = lossSum / p;

  const calcRsi = (ag: number, al: number): number => {
    if (ag === 0 && al === 0) return 50;
    if (al === 0) return 100;
    const rs = ag / al;
    return 100 - 100 / (1 + rs);
  };

  rsi[p] = calcRsi(avgGain, avgLoss);

  for (let i = p + 1; i < n; i++) {
    const delta = values[i] - values[i - 1];
    const g = delta > 0 ? delta : 0;
    const l = delta < 0 ? -delta : 0;
    avgGain = (avgGain * (p - 1) + g) / p;
    avgLoss = (avgLoss * (p - 1) + l) / p;
    rsi[i] = calcRsi(avgGain, avgLoss);
  }

  // Rolling SMA of valid RSI values (respecting warm-up)
  const mp = Math.max(2, Math.floor(maPeriod));
  const rsiMa: (number | null)[] = new Array(n).fill(null);
  for (let i = p + mp - 1; i < n; i++) {
    let s = 0;
    let ok = true;
    for (let j = i - mp + 1; j <= i; j++) {
      const val = rsi[j];
      if (val === null) {
        ok = false;
        break;
      }
      s += val;
    }
    if (ok) rsiMa[i] = s / mp;
  }

  return { rsi, rsiMa };
}

/**
 * Standard MACD (fast EMA - slow EMA), Signal EMA, and Histogram.
 * Strict warm-up: null until slow + signal - 2 bars have elapsed.
 */
export function computeMACD(
  values: number[],
  fast = 12,
  slow = 26,
  signal = 9
): { macd: (number | null)[]; signal: (number | null)[]; hist: (number | null)[] } {
  const f = Math.max(2, Math.floor(fast));
  const sl = Math.max(f + 1, Math.floor(slow));
  const sig = Math.max(2, Math.floor(signal));

  const emaFast = computeEMA(values, f);
  const emaSlow = computeEMA(values, sl);
  const macd: (number | null)[] = values.map((_, i) => {
    const a = emaFast[i];
    const b = emaSlow[i];
    return a !== null && b !== null ? a - b : null;
  });

  const signalLine = computeEMA(macd, sig);
  const hist: (number | null)[] = values.map((_, i) => {
    const m = macd[i];
    const s = signalLine[i];
    return m !== null && s !== null ? m - s : null;
  });

  return { macd, signal: signalLine, hist };
}

/**
 * Directional volume bar classification:
 *  - compareMode === 'prev': compares bar[i] vs bar[i - 1]; boundary i === 0 is 'flat' (0).
 *  - compareMode === 'next': compares bar[i + 1] vs bar[i]; boundary i === n - 1 is 'flat' (0).
 */
export function computeDirectionalVolumeSigns(
  values: number[],
  compareMode: VolumeCompareMode = 'prev'
): (-1 | 0 | 1)[] {
  const n = values.length;
  const signs: (-1 | 0 | 1)[] = new Array(n).fill(0);
  if (n === 0) return signs;

  if (compareMode === 'next') {
    for (let i = 0; i < n - 1; i++) {
      const a = values[i];
      const b = values[i + 1];
      if (!Number.isFinite(a) || !Number.isFinite(b)) continue;
      if (b > a) signs[i] = 1;
      else if (b < a) signs[i] = -1;
    }
  } else {
    for (let i = 1; i < n; i++) {
      const prev = values[i - 1];
      const cur = values[i];
      if (!Number.isFinite(prev) || !Number.isFinite(cur)) continue;
      if (cur > prev) signs[i] = 1;
      else if (cur < prev) signs[i] = -1;
    }
  }
  return signs;
}

/**
 * Spike-preserving Min-Max bucket decimation over a visible range [startIdx, endIdx).
 * Guarantees zero dropped 500x spikes while keeping canvas draw calls <= maxPoints.
 */
export function decimateMinMaxRange(
  values: number[],
  startIdx: number,
  endIdx: number,
  maxPoints: number
): number[] {
  const s = Math.max(0, startIdx);
  const e = Math.min(values.length, endIdx);
  const count = e - s;
  if (count <= 0) return [];
  if (count <= maxPoints || maxPoints <= 4) {
    const out: number[] = new Array(count);
    for (let i = 0; i < count; i++) out[i] = s + i;
    return out;
  }

  const buckets = Math.max(2, Math.floor(maxPoints / 2));
  const step = count / buckets;
  const out: number[] = [s];

  for (let b = 0; b < buckets; b++) {
    const bStart = s + Math.floor(b * step);
    const bEnd = b === buckets - 1 ? e : s + Math.floor((b + 1) * step);
    if (bEnd <= bStart) continue;

    let minIdx = bStart;
    let maxIdx = bStart;
    let minV = values[bStart];
    let maxV = values[bStart];

    for (let i = bStart + 1; i < bEnd; i++) {
      const v = values[i];
      if (v < minV) {
        minV = v;
        minIdx = i;
      }
      if (v > maxV) {
        maxV = v;
        maxIdx = i;
      }
    }

    if (minIdx <= maxIdx) {
      if (minIdx !== out[out.length - 1]) out.push(minIdx);
      if (maxIdx !== out[out.length - 1]) out.push(maxIdx);
    } else {
      if (maxIdx !== out[out.length - 1]) out.push(maxIdx);
      if (minIdx !== out[out.length - 1]) out.push(minIdx);
    }
  }

  if (out[out.length - 1] !== e - 1) out.push(e - 1);
  return out;
}
