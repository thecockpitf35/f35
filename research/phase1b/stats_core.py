"""Pure-stdlib statistical primitives for Phase 1B, reusing production helpers from triangle_acd."""

from __future__ import annotations

import math
import sys
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

# Reuse production statistical helpers directly from triangle_acd
from triangle_acd import benjamini_hochberg, two_proportion_z_pvalue, wilson_ci


def norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def norm_sf_two_sided(z: float) -> float:
    return max(0.0, min(1.0, math.erfc(abs(z) / math.sqrt(2.0))))


def norm_ppf(p: float) -> float:
    """Acklam's rational approximation to the standard normal inverse CDF (max err < 1.15e-9)."""
    if p <= 0.0:
        return -math.inf
    if p >= 1.0:
        return math.inf
    a = (
        -3.969683028665376e01,
        2.209460984245205e02,
        -2.759285104469687e02,
        1.383577518672690e02,
        -3.066479806614716e01,
        2.506628277459239e00,
    )
    b = (
        -5.447609879822406e01,
        1.615858368580409e02,
        -1.556989798598866e02,
        6.680131188771972e01,
        -1.328068155288572e01,
    )
    c = (
        -7.784894002430293e-03,
        -3.223964580411365e-01,
        -2.400758277161838e00,
        -2.549732539343734e00,
        4.374664141464968e00,
        2.938163982698783e00,
    )
    d = (
        7.784695709041462e-03,
        3.224671290700398e-01,
        2.445134137142996e00,
        3.754408661907416e00,
    )
    plow = 0.02425
    phigh = 1.0 - plow
    if p < plow:
        q = math.sqrt(-2.0 * math.log(p))
        return (
            ((((c[0] * q + c[1]) * q + c[2]) * q + c[3]) * q + c[4]) * q + c[5]
        ) / ((((d[0] * q + d[1]) * q + d[2]) * q + d[3]) * q + 1.0)
    if p > phigh:
        q = math.sqrt(-2.0 * math.log(1.0 - p))
        return -(
            ((((c[0] * q + c[1]) * q + c[2]) * q + c[3]) * q + c[4]) * q + c[5]
        ) / ((((d[0] * q + d[1]) * q + d[2]) * q + d[3]) * q + 1.0)
    q = p - 0.5
    r = q * q
    return (
        (((((a[0] * r + a[1]) * r + a[2]) * r + a[3]) * r + a[4]) * r + a[5]) * q
    ) / (((((b[0] * r + b[1]) * r + b[2]) * r + b[3]) * r + b[4]) * r + 1.0)


def _gammainc_p_series(a: float, x: float) -> float:
    gln = math.lgamma(a)
    ap = a
    summ = 1.0 / a
    delt = summ
    for _ in range(300):
        ap += 1.0
        delt *= x / ap
        summ += delt
        if abs(delt) < abs(summ) * 1e-13:
            break
    return summ * math.exp(-x + a * math.log(x) - gln)


def _gammainc_q_cf(a: float, x: float) -> float:
    gln = math.lgamma(a)
    fpmin = 1e-300
    b = x + 1.0 - a
    c = 1.0 / fpmin
    d = 1.0 / (b if abs(b) > fpmin else fpmin)
    h = d
    for i in range(1, 300):
        an = -i * (i - a)
        b += 2.0
        d = an * d + b
        if abs(d) < fpmin:
            d = fpmin
        c = b + an / c
        if abs(c) < fpmin:
            c = fpmin
        d = 1.0 / d
        delt = d * c
        h *= delt
        if abs(delt - 1.0) < 1e-13:
            break
    return math.exp(-x + a * math.log(x) - gln) * h


def chi2_sf(stat: float, df: int) -> float:
    """Upper-tail chi-square p-value P(X >= stat) for X ~ chi2(df)."""
    if df <= 0:
        return 1.0
    if stat <= 0.0:
        return 1.0
    if not math.isfinite(stat):
        return 0.0
    a = 0.5 * float(df)
    x = 0.5 * float(stat)
    if x < a + 1.0:
        return max(0.0, min(1.0, 1.0 - _gammainc_p_series(a, x)))
    return max(0.0, min(1.0, _gammainc_q_cf(a, x)))


def corrected_z_for_family(n_tests: int, alpha: float = 0.05) -> float:
    """Bonferroni-adjusted two-sided normal quantile."""
    m = max(1, int(n_tests))
    return norm_ppf(1.0 - alpha / (2.0 * float(m)))


def one_proportion_z_test(hits: int, n: int, p0: float) -> Tuple[float, float]:
    if n <= 0 or p0 <= 0.0 or p0 >= 1.0:
        return 0.0, 1.0
    phat = hits / float(n)
    se = math.sqrt(p0 * (1.0 - p0) / float(n))
    if se <= 0.0:
        return 0.0, 1.0
    z = (phat - p0) / se
    return z, norm_sf_two_sided(z)


def minimum_detectable_effect(
    n: int,
    p0: float,
    alpha: float = 0.05,
    power: float = 0.80,
) -> float:
    """Smallest positive departure delta above p0 detectable at given power (two-sided normal approx)."""
    if n <= 0:
        return math.inf
    z_alpha = norm_ppf(1.0 - alpha / 2.0)
    z_beta = norm_ppf(power)
    se0 = math.sqrt(max(1e-12, p0 * (1.0 - p0) / float(n)))
    return min(1.0 - p0, (z_alpha + z_beta) * se0)


def evaluate_signal_stats(
    name: str,
    hits: int,
    n: int,
    baseline_p: float,
    target_mult: float,
    n_tests_family: int = 1,
    alpha: float = 0.05,
    min_n_pass: int = 30,
) -> Dict[str, Any]:
    """Compute hit rate, raw & Bonferroni-corrected Wilson CI, z/p vs baseline, MDE, and 3-way status."""
    breakeven = 1.0 / float(target_mult)
    p_hat, ci_lo, ci_hi = wilson_ci(hits, n)
    z_corr = corrected_z_for_family(n_tests_family, alpha=alpha)
    _, corr_lo, corr_hi = wilson_ci(hits, n, z=z_corr)
    z_base, p_base = one_proportion_z_test(hits, n, baseline_p)
    z_be, p_be = one_proportion_z_test(hits, n, breakeven)
    mde_raw = minimum_detectable_effect(n, breakeven, alpha=alpha)
    mde_corr = minimum_detectable_effect(n, breakeven, alpha=alpha / max(1, n_tests_family))
    return {
        "name": name,
        "target_mult": target_mult,
        "breakeven": round(breakeven, 6),
        "n": int(n),
        "hits": int(hits),
        "hit_rate": round(p_hat, 6),
        "baseline_p": round(baseline_p, 6),
        "diff_vs_baseline": round(p_hat - baseline_p, 6) if n > 0 else 0.0,
        "diff_vs_breakeven": round(p_hat - breakeven, 6) if n > 0 else 0.0,
        "wilson_95_lo": round(ci_lo, 6),
        "wilson_95_hi": round(ci_hi, 6),
        "corr_wilson_lo": round(corr_lo, 6),
        "corr_wilson_hi": round(corr_hi, 6),
        "corr_z": round(z_corr, 4),
        "z_vs_baseline": round(z_base, 4),
        "p_vs_baseline": p_base,
        "z_vs_breakeven": round(z_be, 4),
        "p_vs_breakeven": p_be,
        "mde_raw_80pct": round(mde_raw, 6) if math.isfinite(mde_raw) else None,
        "mde_corr_80pct": round(mde_corr, 6) if math.isfinite(mde_corr) else None,
        "min_n_ok": int(n) >= min_n_pass,
        "bh_q": None,
        "passed": False,
        "abstain_candidate": False,
        "status": "inconclusive",
        "label": "inconclusive",
    }


def apply_pass_rule(
    records: List[Dict[str, Any]],
    alpha: float = 0.05,
    family_size: Optional[int] = None,
) -> List[Dict[str, Any]]:
    """
    Apply Benjamini-Hochberg FDR + strict break-even Pass Rule across a family of records.
    Three-way status:
      - PASS: n>=30, BH q<alpha, diff_vs_baseline>0, corr_wilson_lo > break-even (1/T)
      - rejected: not PASS AND n>=30 AND corr_wilson_hi <= break-even (1/T)
      - inconclusive: otherwise (including profitable-looking signals whose CI still straddles 1/T)
    Also flags symmetric negative-edge `abstain_candidate`:
      - n>=30, BH q<alpha, diff_vs_baseline<0, corr_wilson_hi < baseline_p
    When `family_size` is provided (> len(records)), Bonferroni z and MDE use `family_size`
    (BH-FDR is always computed over the passed `records` family, so pass the full pooled family
    to apply global BH-FDR + Bonferroni together).
    """
    if not records:
        return records
    pvals = [float(r.get("p_vs_baseline", 1.0)) for r in records]
    qvals = benjamini_hochberg(pvals)
    m = max(len(records), int(family_size)) if family_size is not None else len(records)
    z_corr = corrected_z_for_family(m, alpha=alpha)
    for r, q in zip(records, qvals):
        n_i = int(r["n"])
        h_i = int(r["hits"])
        be = float(r["breakeven"])
        base_p = float(r.get("baseline_p", be))
        _, clo, chi = wilson_ci(h_i, n_i, z=z_corr)
        r["family_size_used"] = int(m)
        r["corr_z"] = round(z_corr, 4)
        r["corr_wilson_lo"] = round(clo, 6)
        r["corr_wilson_hi"] = round(chi, 6)
        r["bh_q"] = round(q, 8)
        mde_corr = minimum_detectable_effect(n_i, be, alpha=alpha / max(1, m))
        r["mde_corr_80pct"] = round(mde_corr, 6) if math.isfinite(mde_corr) else None
        min_n_ok = bool(r.get("min_n_ok", n_i >= 30))

        passed = (
            min_n_ok
            and q < alpha
            and float(r.get("diff_vs_baseline", 0.0)) > 0.0
            and clo > be
        )
        abstain = (
            min_n_ok
            and q < alpha
            and float(r.get("diff_vs_baseline", 0.0)) < 0.0
            and chi < base_p
        )
        # Reject ONLY when the Bonferroni-corrected upper bound is <= break-even (1/T).
        # Never reject profitable-looking signals purely because MDE <= 0.05!
        rejected = (not passed) and min_n_ok and (chi <= be)
        if passed:
            status = "PASS"
        elif rejected:
            status = "rejected"
        else:
            status = "inconclusive"

        r["passed"] = bool(passed)
        r["abstain_candidate"] = bool(abstain)
        r["status"] = status
        r["label"] = status
    return records


def autocorrelation_ljung_box(
    segments: Sequence[Sequence[float]],
    max_lag: int = 20,
) -> Dict[str, Any]:
    """Compute pooled segment-safe autocorrelations r_1..r_L and Ljung-Box Q(L)."""
    all_vals: List[float] = []
    for seg in segments:
        all_vals.extend(seg)
    n_tot = len(all_vals)
    if n_tot < max_lag + 5:
        return {"n": n_tot, "lags": {}, "ljung_box_q": 0.0, "df": max_lag, "p_value": 1.0}
    mean = sum(all_vals) / float(n_tot)
    var_sum = sum((v - mean) ** 2 for v in all_vals)
    if var_sum <= 1e-12:
        return {"n": n_tot, "lags": {}, "ljung_box_q": 0.0, "df": max_lag, "p_value": 1.0}

    lags: Dict[int, float] = {}
    q_stat = 0.0
    n_pairs_total = 0
    for lag in range(1, max_lag + 1):
        cov_num = 0.0
        pairs = 0
        for seg in segments:
            m = len(seg)
            if m <= lag:
                continue
            for i in range(m - lag):
                cov_num += (seg[i] - mean) * (seg[i + lag] - mean)
            pairs += m - lag
        if pairs <= 0:
            lags[lag] = 0.0
            continue
        # Scale consistently to sample autocovariance / variance
        r_k = (cov_num / float(pairs)) / (var_sum / float(n_tot))
        lags[lag] = round(r_k, 6)
        q_stat += (r_k * r_k) / float(max(1, pairs))
        n_pairs_total = max(n_pairs_total, pairs)
    # Use pooled pair scaling n*(n+2)*sum(r_k^2/(n-k))
    q_lb = float(n_tot) * float(n_tot + 2) * q_stat
    return {
        "n": n_tot,
        "max_lag": max_lag,
        "lags": lags,
        "ljung_box_q": round(q_lb, 4),
        "df": max_lag,
        "p_value": chi2_sf(q_lb, max_lag),
    }


def runs_test_binary(segments: Sequence[Sequence[int]]) -> Dict[str, Any]:
    """Wald-Wolfowitz runs test pooled across continuous binary segments (no cross-gap runs)."""
    n1 = 0
    n0 = 0
    runs = 0
    for seg in segments:
        if not seg:
            continue
        prev = seg[0]
        runs += 1
        if prev:
            n1 += 1
        else:
            n0 += 1
        for v in seg[1:]:
            if v:
                n1 += 1
            else:
                n0 += 1
            if v != prev:
                runs += 1
                prev = v
    n = n1 + n0
    if n < 20 or n1 == 0 or n0 == 0:
        return {"n": n, "n1": n1, "n0": n0, "runs": runs, "expected_runs": 0.0, "z": 0.0, "p_value": 1.0}
    exp_r = 1.0 + (2.0 * n1 * n0) / float(n)
    var_r = (2.0 * n1 * n0 * (2.0 * n1 * n0 - n)) / float(n * n * (n - 1))
    if var_r <= 0.0:
        return {"n": n, "n1": n1, "n0": n0, "runs": runs, "expected_runs": exp_r, "z": 0.0, "p_value": 1.0}
    z = (runs - exp_r) / math.sqrt(var_r)
    return {
        "n": n,
        "n1": n1,
        "n0": n0,
        "runs": runs,
        "expected_runs": round(exp_r, 2),
        "z": round(z, 4),
        "p_value": norm_sf_two_sided(z),
    }


def markov_order_test(segments: Sequence[Sequence[int]], order: int) -> Dict[str, Any]:
    """Likelihood-ratio G-test testing whether P(X_t=1 | X_{t-order..t-1}) depends on state."""
    counts: Dict[Tuple[int, ...], List[int]] = defaultdict(lambda: [0, 0])
    total0 = 0
    total1 = 0
    for seg in segments:
        m = len(seg)
        if m <= order:
            continue
        for i in range(order, m):
            key = tuple(seg[i - order : i])
            y = 1 if seg[i] else 0
            counts[key][y] += 1
            if y:
                total1 += 1
            else:
                total0 += 1
    n = total0 + total1
    if n <= 0 or total0 == 0 or total1 == 0 or len(counts) < 2:
        return {"order": order, "n": n, "g_stat": 0.0, "df": max(1, (2 ** order) - 1), "p_value": 1.0, "states": {}}
    p1 = total1 / float(n)
    p0 = total0 / float(n)
    g_stat = 0.0
    state_summary: Dict[str, Dict[str, Any]] = {}
    for key in sorted(counts.keys()):
        c0, c1 = counts[key]
        ns = c0 + c1
        if ns == 0:
            continue
        e0 = ns * p0
        e1 = ns * p1
        if c0 > 0 and e0 > 0:
            g_stat += 2.0 * c0 * math.log(c0 / e0)
        if c1 > 0 and e1 > 0:
            g_stat += 2.0 * c1 * math.log(c1 / e1)
        state_summary["".join(str(b) for b in key)] = {
            "n": ns,
            "hits": c1,
            "hit_rate": round(c1 / float(ns), 5),
        }
    df = max(1, len(counts) - 1)
    return {
        "order": order,
        "n": n,
        "g_stat": round(g_stat, 4),
        "df": df,
        "p_value": chi2_sf(g_stat, df),
        "min_state_n": min((c[0] + c[1]) for c in counts.values()),
        "states": state_summary if order <= 3 else {},
    }


def streak_lengths_vs_geometric(
    segments: Sequence[Sequence[int]],
    target_val: int,
    p_stop: float,
) -> Dict[str, Any]:
    """Compare empirical streak lengths of `target_val` against Geometric(p_stop) on [1, 2, ...]."""
    lengths: List[int] = []
    for seg in segments:
        run = 0
        for v in seg:
            if v == target_val:
                run += 1
            else:
                if run > 0:
                    lengths.append(run)
                    run = 0
        # Right-censored trailing run excluded so segment endings don't truncate streaks artificially
    n = len(lengths)
    if n < 20 or p_stop <= 0.0 or p_stop >= 1.0:
        return {"n_streaks": n, "chi2": 0.0, "df": 0, "p_value": 1.0, "ks_stat": 0.0, "max_len": 0}
    cnt = Counter(lengths)
    max_len = max(lengths)
    q = 1.0 - p_stop

    # KS-like max CDF discrepancy across integer lengths 1..max_len
    emp_cdf = 0.0
    ks = 0.0
    for k in range(1, max_len + 1):
        emp_cdf += cnt.get(k, 0) / float(n)
        theo_cdf = 1.0 - (q ** k)
        ks = max(ks, abs(emp_cdf - theo_cdf))

    # Chi-square with tail pooled so expected >= 5
    obs_bins: List[float] = []
    exp_bins: List[float] = []
    labels: List[str] = []
    k = 1
    while True:
        prob_k = (q ** (k - 1)) * p_stop
        exp_k = n * prob_k
        tail_prob = q ** (k - 1)
        if n * tail_prob < 5.0 and obs_bins:
            # Pool remaining into previous bin
            rem_obs = sum(c for l, c in cnt.items() if l >= k)
            obs_bins[-1] += rem_obs
            exp_bins[-1] += n * tail_prob
            labels[-1] = labels[-1].split("+")[0] + "+"
            break
        if exp_k < 5.0 or k >= 25:
            rem_obs = sum(c for l, c in cnt.items() if l >= k)
            obs_bins.append(float(rem_obs))
            exp_bins.append(float(n * tail_prob))
            labels.append(f"{k}+")
            break
        obs_bins.append(float(cnt.get(k, 0)))
        exp_bins.append(float(exp_k))
        labels.append(str(k))
        k += 1

    chi2 = sum(((o - e) ** 2) / e for o, e in zip(obs_bins, exp_bins) if e > 0)
    df = max(1, len(obs_bins) - 1)
    top_counts = {str(l): int(cnt.get(l, 0)) for l in range(1, min(max_len, 18) + 1)}
    return {
        "n_streaks": n,
        "mean_len": round(sum(lengths) / float(n), 4),
        "expected_mean_len": round(1.0 / p_stop, 4),
        "max_len": int(max_len),
        "chi2": round(chi2, 4),
        "df": df,
        "p_value": chi2_sf(chi2, df),
        "ks_stat": round(ks, 5),
        "counts_1_to_18": top_counts,
        "binned_obs": [int(x) for x in obs_bins],
        "binned_exp": [round(x, 2) for x in exp_bins],
        "binned_labels": labels,
    }


def chi2_homogeneity_groups(groups: Dict[str, Tuple[int, int]]) -> Dict[str, Any]:
    """Pearson chi-square test of equal hit rate across groups {label: (hits, n)}."""
    valid = [(k, h, n) for k, (h, n) in sorted(groups.items()) if n > 0]
    if len(valid) < 2:
        return {"n_groups": len(valid), "chi2": 0.0, "df": 0, "p_value": 1.0, "groups": {}}
    tot_h = sum(h for _, h, _ in valid)
    tot_n = sum(n for _, _, n in valid)
    if tot_n == 0 or tot_h == 0 or tot_h == tot_n:
        return {"n_groups": len(valid), "chi2": 0.0, "df": len(valid) - 1, "p_value": 1.0, "groups": {}}
    p = tot_h / float(tot_n)
    q = 1.0 - p
    chi2 = 0.0
    out_groups: Dict[str, Dict[str, Any]] = {}
    for k, h, n in valid:
        eh = n * p
        em = n * q
        if eh > 0:
            chi2 += ((h - eh) ** 2) / eh
        if em > 0:
            chi2 += (((n - h) - em) ** 2) / em
        ph, lo, hi = wilson_ci(h, n)
        out_groups[k] = {
            "n": n,
            "hits": h,
            "hit_rate": round(ph, 5),
            "wilson_95_lo": round(lo, 5),
            "wilson_95_hi": round(hi, 5),
        }
    df = len(valid) - 1
    return {
        "n_groups": len(valid),
        "total_n": tot_n,
        "overall_p": round(p, 6),
        "chi2": round(chi2, 4),
        "df": df,
        "p_value": chi2_sf(chi2, df),
        "groups": out_groups,
    }


def quantiles(values: Sequence[float], qs: Sequence[float] = (0.0, 0.05, 0.25, 0.5, 0.75, 0.95, 1.0)) -> Dict[str, float]:
    if not values:
        return {f"q{int(round(q * 100)):02d}": 0.0 for q in qs}
    s = sorted(values)
    n = len(s)
    out: Dict[str, float] = {}
    for q in qs:
        pos = q * (n - 1)
        lo = int(math.floor(pos))
        hi = min(n - 1, lo + 1)
        frac = pos - lo
        val = s[lo] * (1.0 - frac) + s[hi] * frac
        key = "min" if q == 0.0 else ("max" if q == 1.0 else ("median" if q == 0.5 else f"p{int(round(q * 100)):02d}"))
        out[key] = round(val, 4)
    return out
