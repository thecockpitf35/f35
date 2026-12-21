import { RoundRecord, CockpitConfig, EngineState, QuadrantType, GovernorPosture, SignalType, SecondaryState } from './types';

export const P_HIT = 0.483;
export const Q = 1 - P_HIT;

export function computeEti(crashes: number[], window: number = 30) {
  const segment = crashes.slice(-window);
  const n = segment.length;
  if (n === 0) return { eti: 0, phase: 'EQUILIBRIUM' as const, actual: 0, expected: 0 };
  const actual = segment.filter(c => c >= 2.0).length;
  const expected = n * P_HIT;
  const eti = expected > 0 ? ((expected - actual) / expected) * 100 : 0;
  const sigma = Math.sqrt(n * P_HIT * Q);
  const sigmaPct = expected > 0 ? (sigma / expected) * 100 : 0;

  let phase: 'COLD' | 'HOT' | 'EQUILIBRIUM' = 'EQUILIBRIUM';
  if (eti > sigmaPct) phase = 'COLD';
  else if (eti < -sigmaPct) phase = 'HOT';

  return { eti: Math.round(eti * 100) / 100, phase, actual, expected: Math.round(expected * 100) / 100 };
}

export function computeEtiMulti(crashes: number[]) {
  const short = computeEti(crashes, 15);
  const medium = computeEti(crashes, 30);
  const long = computeEti(crashes, 60);

  const p = [short.phase, medium.phase, long.phase];
  let trend = 'STABLE';
  if (p[0] === 'HOT' && p[1] === 'HOT' && p[2] === 'HOT') trend = 'ENTRENCHED_HOT';
  else if (p[0] === 'COLD' && p[1] === 'COLD' && p[2] === 'COLD') trend = 'ENTRENCHED_COLD';
  else if (p[0] === 'HOT' && p[1] === 'HOT') trend = 'HOT_BUILDING';
  else if (p[0] === 'COLD' && p[1] === 'COLD') trend = 'COLD_BUILDING';
  else if (p[0] === 'HOT' && p[2] === 'COLD') trend = 'COLD_FADING';
  else if (p[0] === 'COLD' && p[2] === 'HOT') trend = 'HOT_FADING';

  return { short, medium, long, trend };
}

export function computeStreaks(crashes: number[], threshold: number = 2.0) {
  const streaks: number[] = [];
  let curr = 0;
  for (const c of crashes) {
    if (c < threshold) {
      curr++;
    } else {
      if (curr > 0) streaks.push(curr);
      curr = 0;
    }
  }
  return streaks;
}

export function computeChisq(streaks: number[]) {
  const n = streaks.length;
  if (n < 10) return { chi2: 0, pValue: 1.0, significant: false, p_hat: P_HIT };

  const counts: Record<number, number> = {};
  for (const s of streaks) counts[s] = (counts[s] || 0) + 1;

  let totalRounds = n;
  for (const [k, count] of Object.entries(counts)) {
    totalRounds += Number(k) * count;
  }
  const p_hat = totalRounds > 0 ? n / totalRounds : P_HIT;

  let chi2 = 0;
  const maxK = Math.min(10, Math.max(...streaks));
  for (let k = 0; k <= maxK; k++) {
    const p_k = Math.pow(Q, k) * P_HIT;
    const exp_k = n * p_k;
    const obs_k = counts[k] || 0;
    if (exp_k >= 2) {
      chi2 += Math.pow(obs_k - exp_k, 2) / exp_k;
    }
  }

  // Approximation for chi2 p-value (k around 5-8 dof)
  const dof = Math.max(1, maxK - 1);
  const pValue = Math.max(0.001, Math.min(1.0, Math.exp(-chi2 / (2 * dof))));
  return {
    chi2: Math.round(chi2 * 100) / 100,
    pValue: Math.round(pValue * 10000) / 10000,
    significant: pValue < 0.05,
    p_hat: Math.round(p_hat * 1000) / 1000
  };
}

export function evaluateRegime(etiPhase: 'COLD' | 'HOT' | 'EQUILIBRIUM', chisqSig: boolean, etiVal: number) {
  let quadrant: QuadrantType = 'Q1_NORMAL_COLD';
  let action = 'STANDARD';
  let t_adj = 0;
  let stakeMult = 1.0;
  let label = '❄️ Normal Cold Variance';

  if (etiPhase === 'COLD' && !chisqSig) {
    quadrant = 'Q1_NORMAL_COLD';
    action = 'STANDARD';
    t_adj = 0;
    stakeMult = 1.0;
    label = '❄️ Normal Cold Variance';
  } else if (etiPhase === 'COLD' && chisqSig) {
    quadrant = 'Q2_CONFIRMED_COLD_SHIFT';
    action = 'DEFEND';
    t_adj = +1;
    stakeMult = 0.5;
    label = '🔴 Confirmed Cold Regime Shift';
  } else if (etiPhase === 'HOT' && !chisqSig) {
    quadrant = 'Q3_NORMAL_HOT';
    action = 'EXPLOIT_MILD';
    t_adj = -1;
    stakeMult = 1.25;
    label = '🟡 Normal Hot Variance — Mild Exploit';
  } else {
    quadrant = 'Q4_CONFIRMED_HOT_SHIFT';
    action = 'EXPLOIT_AGGRESSIVE';
    t_adj = -1;
    stakeMult = 1.5;
    label = '🟢 Confirmed Hot Shift — Aggressive Exploit';
  }

  const signalStrength = Math.min(1.0, Math.max(0.1, (Math.abs(etiVal) / 40.0) * 0.5 + (chisqSig ? 0.5 : 0.2)));

  return { quadrant, action, t_adj, stakeMult, label, signalStrength };
}

export function computeDualPanelParameters(bal: number, cfg: CockpitConfig) {
  const stakeFloor = cfg.minStake;
  const baseP1Unit = 64.0;
  const secRounds = 10;
  const maxStartCap = 50.0;

  if (bal < cfg.minStake * 10) {
    return {
      p1Start: stakeFloor,
      p2Start: stakeFloor,
      effectiveM: 4,
      p2Reserve: secRounds * stakeFloor,
      solvencyAlert: 'Low Bankroll Warning'
    };
  }

  const dualUnitCost = baseP1Unit + (secRounds * stakeFloor);
  const units = Math.max(1, Math.floor(bal / dualUnitCost));
  let calculatedP1 = Math.min(maxStartCap, units * stakeFloor);

  let effectiveM = cfg.baseM;
  const survivableM = Math.floor(Math.log2(1.0 + (bal / Math.max(0.01, calculatedP1))));
  effectiveM = Math.max(4, Math.min(effectiveM, survivableM, 15));

  const p2Start = calculatedP1;
  const p2Reserve = secRounds * p2Start;

  return {
    p1Start: calculatedP1,
    p2Start,
    effectiveM,
    p2Reserve,
    solvencyAlert: effectiveM < 6 ? 'Defensive Margin Clamped' : 'Solvent Standard'
  };
}

export function computeMultiplierBins(crashes: number[]) {
  const bins = [
    { min: 1.0, max: 1.2, label: '1.00 - 1.19x' },
    { min: 1.2, max: 1.5, label: '1.20 - 1.49x' },
    { min: 1.5, max: 2.0, label: '1.50 - 1.99x' },
    { min: 2.0, max: 3.0, label: '2.00 - 2.99x' },
    { min: 3.0, max: 5.0, label: '3.00 - 4.99x' },
    { min: 5.0, max: 10.0, label: '5.00 - 9.99x' },
    { min: 10.0, max: 20.0, label: '10.00 - 19.99x' },
    { min: 20.0, max: 50.0, label: '20.00 - 49.99x' },
    { min: 50.0, max: 100.0, label: '50.00 - 99.99x' },
    { min: 100.0, max: Infinity, label: '100.00x+' },
  ];

  const total = crashes.length || 1;
  return bins.map(b => {
    const indices: number[] = [];
    crashes.forEach((c, i) => {
      if (c >= b.min && c < b.max) indices.push(i);
    });
    const count = indices.length;
    const pct = (count / total) * 100;

    let avgGap = 0;
    if (indices.length > 1) {
      let sumGap = 0;
      for (let i = 1; i < indices.length; i++) sumGap += (indices[i] - indices[i - 1]);
      avgGap = sumGap / (indices.length - 1);
    }

    const pL = b.min <= 1.01 ? 1.0 : (0.97 / b.min);
    const pR = b.max === Infinity ? 0.0 : (0.97 / b.max);
    const pTheory = Math.max(0.0001, pL - pR);
    const theoryEGap = 1.0 / pTheory;

    const liveGap = indices.length > 0 ? (total - 1 - indices[indices.length - 1]) : total;
    const ratio = theoryEGap > 0 ? liveGap / theoryEGap : 0;

    return {
      label: b.label,
      count,
      pct: Math.round(pct * 10) / 10,
      avgGap: Math.round(avgGap * 10) / 10,
      theoryEGap: Math.round(theoryEGap * 10) / 10,
      liveGap,
      ratio: Math.round(ratio * 100) / 100,
      isDrought: ratio >= 3.0,
      isElevated: ratio >= 1.5 && ratio < 3.0
    };
  });
}

export function computeSolvencyAudit(balance: number, startStake: number, T: number, M: number) {
  const maxM = Math.floor(Math.log2(1.0 + (balance / Math.max(0.1, startStake))));
  const maxColdStreak = T + maxM;
  const maxHistorical = 15;
  const safetyMargin = maxColdStreak - maxHistorical;

  let tier = '🟢 BULLETPROOF IMMUNITY';
  let tierDesc = 'Survives 17+ cold rounds (exceeds all historical extremes). 0.00% bust risk.';
  if (maxColdStreak < 12) {
    tier = '🔴 ELEVATED RISK';
    tierDesc = 'Survives <12 cold rounds. Under-capitalized for deep sequences.';
  } else if (maxColdStreak < 15) {
    tier = '🟠 MODERATE DEFENSE';
    tierDesc = 'Covers 99.8% of historical rounds; exposed to extreme 13-15 cold runs.';
  } else if (maxColdStreak < 17) {
    tier = '🟡 HIGH SAFETY';
    tierDesc = 'Covers 100% of 64k historical rounds, including rare 15-streak outliers.';
  }

  const ladder = [];
  let cum = 0;
  for (let s = 1; s <= Math.min(12, M + 1); s++) {
    const sCost = startStake * Math.pow(2, s - 1);
    cum += sCost;
    ladder.push({
      step: s,
      stake: sCost,
      cumCost: cum,
      covered: cum <= balance
    });
  }

  const recStandard = (startStake * 511) + (startStake * 10) + (startStake * 50);
  const recBulletproof = (startStake * 2047) + (startStake * 10) + (startStake * 100);

  return {
    balance,
    startStake,
    T,
    M,
    maxM,
    maxColdStreak,
    maxHistorical,
    safetyMargin,
    tier,
    tierDesc,
    ladder,
    recStandard: Math.round(recStandard),
    recBulletproof: Math.round(recBulletproof)
  };
}
