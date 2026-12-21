#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Cold Depth Transition Analysis
--------------------------------
Analyzes cold-run depths (<2.00x), T-triggered martingale depth experienced,
break multipliers, and high/low regime transitions. Writes JSON + PDF + charts.

Usage:
  python cold_depth_transition_analysis.py
  python cold_depth_transition_analysis.py --data-dir round_data --out analysis_report
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from statistics import mean, median, mode, pstdev, StatisticsError
from typing import Any, Dict, List, Tuple


def ensure_deps() -> None:
    """Install numpy / matplotlib / reportlab into the active env if missing."""
    need = []
    for mod, pip_name in (
        ("numpy", "numpy"),
        ("matplotlib", "matplotlib"),
        ("reportlab", "reportlab"),
    ):
        try:
            __import__(mod)
        except ImportError:
            need.append(pip_name)
    if not need:
        return
    print(f"Installing missing packages: {', '.join(need)} ...")
    subprocess.check_call(
        [sys.executable, "-m", "pip", "install", *need, "-q"],
        stdout=subprocess.DEVNULL,
    )


ensure_deps()

import numpy as np  # noqa: E402
import matplotlib  # noqa: E402

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402

from reportlab.lib import colors  # noqa: E402
from reportlab.lib.pagesizes import A4  # noqa: E402
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet  # noqa: E402
from reportlab.lib.units import mm  # noqa: E402
from reportlab.platypus import (  # noqa: E402
    HRFlowable,
    Image,
    PageBreak,
    Paragraph,
    SimpleDocTemplate,
    Spacer,
    Table,
    TableStyle,
)


# ---------------------------------------------------------------------------
# Data load
# ---------------------------------------------------------------------------

def load_crashes(data_dir: Path) -> List[Tuple[int, float, str]]:
    """Load unique (round_number, crash_multiplier, timestamp) sorted by round."""
    # Deduplicate candidate paths (same file can appear twice via cwd vs data_dir)
    raw_candidates = [
        data_dir / "all_rounds.jsonl",
        data_dir / "rounds.json",
        Path("round_data") / "all_rounds.jsonl",
        Path("rounds.json"),
        Path("all_rounds.jsonl"),
    ]
    candidates: List[Path] = []
    seen_paths = set()
    for p in raw_candidates:
        try:
            key = str(p.resolve()) if p.exists() else str(p)
        except Exception:
            key = str(p)
        if key in seen_paths:
            continue
        seen_paths.add(key)
        candidates.append(p)

    crashes: List[Tuple[int, float, str]] = []
    seen_rounds: set = set()

    for path in candidates:
        if not path.exists():
            continue
        print(f"Loading {path} ...")
        before = len(seen_rounds)
        if path.suffix == ".jsonl":
            with path.open(encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        o = json.loads(line)
                    except Exception:
                        continue
                    n = o.get("round_number") or o.get("round")
                    m = o.get("crash_multiplier") or o.get("multiplier") or o.get("crash")
                    if n is None or m is None:
                        continue
                    try:
                        n, m = int(n), float(m)
                    except Exception:
                        continue
                    if n in seen_rounds:
                        continue
                    seen_rounds.add(n)
                    crashes.append((n, m, str(o.get("timestamp") or o.get("round_end_time") or "")))
        else:
            try:
                raw = json.loads(path.read_text(encoding="utf-8", errors="replace"))
            except Exception as e:
                print(f"  skip {path}: {e}")
                continue
            rows = raw if isinstance(raw, list) else (raw.get("rounds") or raw.get("data") or [])
            for o in rows:
                n = o.get("round_number") or o.get("round")
                m = o.get("crash_multiplier") or o.get("multiplier") or o.get("crash")
                if n is None or m is None:
                    continue
                try:
                    n, m = int(n), float(m)
                except Exception:
                    continue
                if n in seen_rounds:
                    continue
                seen_rounds.add(n)
                crashes.append((n, m, str(o.get("timestamp") or "")))
        print(f"  +{len(seen_rounds) - before} new | unique total: {len(seen_rounds)}")

    crashes.sort(key=lambda x: x[0])
    return crashes


# ---------------------------------------------------------------------------
# Cold-run analytics
# ---------------------------------------------------------------------------

def find_cold_runs(mults: List[float], thresh: float = 2.0) -> List[Dict[str, Any]]:
    runs: List[Dict[str, Any]] = []
    i, n = 0, len(mults)
    while i < n:
        if mults[i] < thresh:
            j = i
            while j < n and mults[j] < thresh:
                j += 1
            runs.append(
                {
                    "start_idx": i,
                    "end_idx": j - 1,
                    "length": j - i,
                    "break_mult": mults[j] if j < n else None,
                    "break_idx": j if j < n else None,
                }
            )
            i = j if j > i else i + 1
        else:
            i += 1
    return runs


def safe_mode(xs: List[Any]) -> Any:
    if not xs:
        return None
    try:
        return mode(xs)
    except StatisticsError:
        return Counter(xs).most_common(1)[0][0]


def dist_stats(xs) -> Dict[str, Any]:
    xs = list(xs)
    if not xs:
        return {"n": 0}
    out: Dict[str, Any] = {
        "n": len(xs),
        "mean": float(mean(xs)),
        "median": float(median(xs)),
        "mode": safe_mode(xs),
        "variance": float(pstdev(xs) ** 2) if len(xs) > 1 else 0.0,
        "stdev": float(pstdev(xs)) if len(xs) > 1 else 0.0,
        "min": float(min(xs)),
        "max": float(max(xs)),
        "p25": float(np.percentile(xs, 25)),
        "p75": float(np.percentile(xs, 75)),
        "p90": float(np.percentile(xs, 90)),
    }
    return out


def t_triggered(cold_runs: List[Dict[str, Any]], T: int) -> List[Dict[str, Any]]:
    evs = []
    for r in cold_runs:
        if r["length"] >= T and r["break_mult"] is not None:
            evs.append(
                {
                    "T": T,
                    "cold_length": r["length"],
                    "depth_experienced": r["length"] - T + 1,
                    "break_mult": float(r["break_mult"]),
                }
            )
    return evs


def wait_to_other(seq: List[int], high_thr: int, from_high: bool) -> List[int]:
    waits: List[int] = []
    i, n = 0, len(seq)
    while i < n:
        if (seq[i] >= high_thr) == from_high:
            j = i + 1
            while j < n and ((seq[j] >= high_thr) == from_high):
                j += 1
            if j < n:
                waits.append(j - i)
            i = j
        else:
            i += 1
    return waits


# ---------------------------------------------------------------------------
# Charts
# ---------------------------------------------------------------------------

def make_charts(
    fig_dir: Path,
    depths_seq: List[int],
    stats_all: Dict[str, Any],
    max_d: int,
    high_thr: int,
    next3_by_pos: Dict[int, List[int]],
    next3_stats: Dict[int, Dict[str, Any]],
    break_by_depth: Dict[int, List[float]],
    transitions: Counter,
    t_depth_stats: Dict[int, Dict[str, Any]],
    wait_HL: List[int],
    wait_LH: List[int],
) -> Dict[str, Path]:
    fig_dir.mkdir(parents=True, exist_ok=True)
    paths: Dict[str, Path] = {}
    plt.style.use("seaborn-v0_8-whitegrid")

    # 1 histogram
    fig, ax = plt.subplots(figsize=(10, 4.2), dpi=150)
    ax.hist(depths_seq, bins=range(1, max_d + 2), color="#1565C0", edgecolor="white", align="left")
    ax.axvline(stats_all["mean"], color="#C62828", ls="--", label=f"mean={stats_all['mean']:.2f}")
    ax.axvline(stats_all["median"], color="#2E7D32", ls="--", label=f"median={stats_all['median']:.1f}")
    ax.set_xlabel("Cold depth (consecutive rounds < 2.00x)")
    ax.set_ylabel("Count")
    ax.set_title("Distribution of Cold Depths")
    ax.legend()
    fig.tight_layout()
    p = fig_dir / "fig1_cold_depth_hist.png"
    fig.savefig(p, bbox_inches="tight", facecolor="white")
    plt.close()
    paths["fig1"] = p

    # 2 next-3
    fig, axes = plt.subplots(1, 3, figsize=(11, 3.6), dpi=150)
    cols = ["#6A1B9A", "#00838F", "#EF6C00"]
    for i, pos in enumerate([1, 2, 3]):
        axes[i].hist(
            next3_by_pos.get(pos, []),
            bins=range(1, max_d + 2),
            color=cols[i],
            edgecolor="white",
            align="left",
        )
        st = next3_stats.get(pos, {})
        axes[i].set_title(f"Next+{pos}\nμ={st.get('mean', 0):.2f} med={st.get('median', 0):.1f}")
        axes[i].set_xlabel("Cold depth")
    axes[0].set_ylabel("Count")
    fig.suptitle(f"Next 3 cold-run depths after depth ≥ {high_thr}", y=1.02)
    fig.tight_layout()
    p = fig_dir / "fig2_next3_after_high.png"
    fig.savefig(p, bbox_inches="tight", facecolor="white")
    plt.close()
    paths["fig2"] = p

    # 3 break mult by depth
    ds = sorted(break_by_depth.keys())
    fig, ax = plt.subplots(figsize=(10, 4), dpi=150)
    if ds:
        means_b = [mean(break_by_depth[d]) for d in ds]
        ax.bar(ds, means_b, color="#455A64", edgecolor="white")
        for d, m_, c in zip(ds, means_b, [len(break_by_depth[d]) for d in ds]):
            if c >= 5:
                ax.text(d, m_ + 0.03, f"n={c}", ha="center", fontsize=7)
    ax.set_xlabel("Cold depth at break")
    ax.set_ylabel("Mean break crash multiplier")
    ax.set_title(f"Average break (≥2x) multiplier by preceding cold depth (≥{high_thr})")
    fig.tight_layout()
    p = fig_dir / "fig3_break_mult_by_depth.png"
    fig.savefig(p, bbox_inches="tight", facecolor="white")
    plt.close()
    paths["fig3"] = p

    # 4 transitions
    fig, axes = plt.subplots(1, 2, figsize=(10, 4), dpi=150)
    labels = ["H→H", "H→L", "L→H", "L→L"]
    vals = [transitions.get(k, 0) for k in labels]
    axes[0].bar(labels, vals, color=["#C62828", "#1565C0", "#2E7D32", "#F9A825"])
    axes[0].set_title(f"Class transitions (H = depth ≥ {high_thr})")
    axes[0].set_ylabel("Count")
    for lab, v in zip(labels, vals):
        axes[0].text(lab, v, str(v), ha="center", va="bottom", fontsize=8)
    # deeper/shallower filled by caller via transitions side channel — use placeholder bars from vals sum
    axes[1].axis("off")
    axes[1].text(
        0.05,
        0.5,
        "See report body for deeper / shallower / equal counts\nand after-high transition splits.",
        transform=axes[1].transAxes,
        fontsize=9,
        va="center",
    )
    fig.tight_layout()
    p = fig_dir / "fig4_transitions.png"
    fig.savefig(p, bbox_inches="tight", facecolor="white")
    plt.close()
    paths["fig4"] = p

    # 5 T-triggered depth
    fig, ax = plt.subplots(figsize=(9, 4), dpi=150)
    Ts = sorted(t_depth_stats.keys())
    ax.plot(Ts, [t_depth_stats[T].get("mean", 0) for T in Ts], "o-", color="#1565C0", label="mean depth exp.")
    ax.plot(Ts, [t_depth_stats[T].get("median", 0) for T in Ts], "s--", color="#C62828", label="median depth exp.")
    ax.set_xlabel("Entry T")
    ax.set_ylabel("Depth experienced (L − T + 1)")
    ax.set_title("T-triggered sequences: martingale depth until break")
    ax.legend()
    fig.tight_layout()
    p = fig_dir / "fig5_T_depth_experienced.png"
    fig.savefig(p, bbox_inches="tight", facecolor="white")
    plt.close()
    paths["fig5"] = p

    # 6 regime waits
    fig, axes = plt.subplots(1, 2, figsize=(10, 3.8), dpi=150)
    if wait_HL:
        axes[0].hist(wait_HL, bins=range(1, max(wait_HL) + 2), color="#C62828", edgecolor="white", align="left")
    axes[0].set_title(f"Episodes until H→L (mean={mean(wait_HL) if wait_HL else 0:.2f})")
    axes[0].set_xlabel("Cold-run steps in high regime")
    if wait_LH:
        axes[1].hist(wait_LH, bins=range(1, max(wait_LH) + 2), color="#2E7D32", edgecolor="white", align="left")
    axes[1].set_title(f"Episodes until L→H (mean={mean(wait_LH) if wait_LH else 0:.2f})")
    axes[1].set_xlabel("Cold-run steps in low regime")
    fig.tight_layout()
    p = fig_dir / "fig6_regime_wait.png"
    fig.savefig(p, bbox_inches="tight", facecolor="white")
    plt.close()
    paths["fig6"] = p

    # 7 frequency
    fig, ax = plt.subplots(figsize=(10, 3.8), dpi=150)
    ds = list(range(1, max_d + 1))
    freq = [depths_seq.count(d) for d in ds]
    ax.bar(ds, freq, color="#37474F", edgecolor="white")
    ax.set_xlabel("Cold depth")
    ax.set_ylabel("Frequency")
    ax.set_title("Frequency of each cold depth")
    fig.tight_layout()
    p = fig_dir / "fig7_depth_freq.png"
    fig.savefig(p, bbox_inches="tight", facecolor="white")
    plt.close()
    paths["fig7"] = p

    # 8 mean next by current
    next_after: Dict[int, List[int]] = defaultdict(list)
    for a, b in zip(depths_seq, depths_seq[1:]):
        next_after[a].append(b)
    fig, ax = plt.subplots(figsize=(10, 4), dpi=150)
    ds = sorted(next_after.keys())
    if ds:
        ax.plot(ds, [mean(next_after[d]) for d in ds], "o-", color="#1A237E")
    ax.axhline(high_thr, color="#C62828", ls=":", label=f"high threshold={high_thr}")
    ax.set_xlabel("Current cold depth")
    ax.set_ylabel("Mean next cold depth")
    ax.set_title("Mean next cold-run depth conditioned on current depth")
    ax.legend()
    fig.tight_layout()
    p = fig_dir / "fig8_mean_next_by_depth.png"
    fig.savefig(p, bbox_inches="tight", facecolor="white")
    plt.close()
    paths["fig8"] = p

    return paths


# ---------------------------------------------------------------------------
# PDF
# ---------------------------------------------------------------------------

def build_pdf(
    pdf_path: Path,
    summary: Dict[str, Any],
    figs: Dict[str, Path],
    high_thr: int,
) -> None:
    doc = SimpleDocTemplate(
        str(pdf_path),
        pagesize=A4,
        leftMargin=14 * mm,
        rightMargin=14 * mm,
        topMargin=12 * mm,
        bottomMargin=12 * mm,
    )
    styles = getSampleStyleSheet()
    styles.add(ParagraphStyle("CT", parent=styles["Title"], fontSize=13, spaceAfter=6))
    styles.add(ParagraphStyle("H1c", parent=styles["Heading1"], fontSize=11, spaceBefore=8, spaceAfter=4))
    styles.add(ParagraphStyle("B", parent=styles["BodyText"], fontSize=8.2, leading=11, spaceAfter=3))
    styles.add(
        ParagraphStyle("S", parent=styles["BodyText"], fontSize=7, leading=9.5, textColor=colors.HexColor("#444"))
    )

    story = []
    story.append(Paragraph("COLD DEPTH TRANSITION ANALYSIS REPORT", styles["CT"]))
    story.append(
        Paragraph(
            f"Rounds={summary['n_rounds']:,} | Cold runs={summary['n_cold_runs']:,} | "
            f"Max cold={summary['stats_all_depths'].get('max', 'n/a')} | High≥{high_thr} | "
            f"UTC {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M')}",
            styles["S"],
        )
    )
    story.append(HRFlowable(width="100%", thickness=1.2, color=colors.HexColor("#222")))

    story.append(Paragraph("1. Objective", styles["H1c"]))
    story.append(
        Paragraph(
            "Map cold depth (consecutive crashes &lt; 2.00x), T-triggered martingale depth experienced, "
            "break multipliers, and high/low regime transitions to support T/M calibration.",
            styles["B"],
        )
    )

    s = summary["stats_all_depths"]
    story.append(Paragraph("2. Cold depth distribution (all cold runs)", styles["H1c"]))
    if figs.get("fig1") and figs["fig1"].exists() and figs["fig1"].stat().st_size > 1000:
        story.append(Image(str(figs["fig1"]), width=170 * mm, height=72 * mm))
    story.append(
        Paragraph(
            f"n={s.get('n', 0):,} | mean={s.get('mean', 0):.3f} | median={s.get('median', 0):.2f} | "
            f"mode={s.get('mode')} | variance={s.get('variance', 0):.3f} | stdev={s.get('stdev', 0):.3f} | "
            f"min={s.get('min')} max={s.get('max')} | p25={s.get('p25', 0):.1f} "
            f"p75={s.get('p75', 0):.1f} p90={s.get('p90', 0):.1f}",
            styles["B"],
        )
    )

    story.append(Paragraph(f"3. After depth ≥ {high_thr}: next three cold-run depths", styles["H1c"]))
    if figs.get("fig2") and figs["fig2"].exists():
        story.append(Image(str(figs["fig2"]), width=170 * mm, height=62 * mm))
    rows = [["Position", "n", "mean", "median", "mode", "var", "stdev"]]
    for pos in [1, 2, 3]:
        st = summary["next3_after_high"].get(str(pos), {})
        rows.append(
            [
                f"Next+{pos}",
                str(st.get("n", 0)),
                f"{st.get('mean', 0):.3f}",
                f"{st.get('median', 0):.2f}",
                str(st.get("mode")),
                f"{st.get('variance', 0):.3f}",
                f"{st.get('stdev', 0):.3f}",
            ]
        )
    t = Table(rows, colWidths=[28 * mm, 18 * mm, 22 * mm, 22 * mm, 18 * mm, 22 * mm, 22 * mm])
    t.setStyle(
        TableStyle(
            [
                ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
                ("FONTSIZE", (0, 0), (-1, -1), 7.5),
                ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#222")),
                ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
                ("GRID", (0, 0), (-1, -1), 0.3, colors.grey),
            ]
        )
    )
    story.append(t)

    story.append(PageBreak())
    story.append(Paragraph("4. Break / win crash multipliers after deep cold", styles["H1c"]))
    bs = summary["break_mult_after_high"]
    story.append(
        Paragraph(
            f"For cold depth ≥ {high_thr}: n={bs.get('n', 0)}, mean={bs.get('mean', 0):.3f}x, "
            f"median={bs.get('median', 0):.2f}x, mode={bs.get('mode')}, variance={bs.get('variance', 0):.3f}.",
            styles["B"],
        )
    )
    if figs.get("fig3") and figs["fig3"].exists():
        story.append(Image(str(figs["fig3"]), width=170 * mm, height=68 * mm))

    story.append(Paragraph("5. T-triggered martingale depth experienced", styles["H1c"]))
    if figs.get("fig5") and figs["fig5"].exists():
        story.append(Image(str(figs["fig5"]), width=155 * mm, height=68 * mm))
    rows = [["T", "n events", "mean depth", "med depth", "mean break×", "med break×"]]
    td = summary["t_triggered_depth"]
    tb = summary["t_triggered_break"]
    for T in sorted(td.keys(), key=lambda x: int(x)):
        d, b = td[T], tb.get(T, {})
        if d.get("n", 0) == 0:
            continue
        rows.append(
            [
                str(T),
                str(d["n"]),
                f"{d['mean']:.3f}",
                f"{d['median']:.2f}",
                f"{b.get('mean', 0):.3f}",
                f"{b.get('median', 0):.2f}",
            ]
        )
    t = Table(rows, colWidths=[18 * mm, 28 * mm, 28 * mm, 28 * mm, 28 * mm, 28 * mm])
    t.setStyle(
        TableStyle(
            [
                ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
                ("FONTSIZE", (0, 0), (-1, -1), 7.5),
                ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#222")),
                ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
                ("GRID", (0, 0), (-1, -1), 0.3, colors.grey),
            ]
        )
    )
    story.append(t)

    story.append(Paragraph("6. Transitions (deeper / shallower / H-L regime)", styles["H1c"]))
    if figs.get("fig4") and figs["fig4"].exists():
        story.append(Image(str(figs["fig4"]), width=160 * mm, height=64 * mm))
    tr = summary["transitions"]
    g = summary["gt_lt_eq_prev"]
    ah = summary["after_high"]
    tot = sum(tr.values()) or 1
    story.append(
        Paragraph(
            f"Next vs previous: deeper={g.get('deeper', 0):,}, shallower={g.get('shallower', 0):,}, "
            f"equal={g.get('equal', 0):,}. After HIGH: deeper={ah.get('deeper', 0)}, "
            f"shallower={ah.get('shallower', 0)}, equal={ah.get('equal', 0)}. "
            f"H→H={tr.get('H→H', 0)} ({100 * tr.get('H→H', 0) / tot:.1f}%), "
            f"H→L={tr.get('H→L', 0)} ({100 * tr.get('H→L', 0) / tot:.1f}%), "
            f"L→H={tr.get('L→H', 0)} ({100 * tr.get('L→H', 0) / tot:.1f}%), "
            f"L→L={tr.get('L→L', 0)} ({100 * tr.get('L→L', 0) / tot:.1f}%).",
            styles["B"],
        )
    )

    story.append(PageBreak())
    story.append(Paragraph("7. Mean next depth by current depth", styles["H1c"]))
    if figs.get("fig8") and figs["fig8"].exists():
        story.append(Image(str(figs["fig8"]), width=170 * mm, height=68 * mm))

    story.append(Paragraph("8. Regime persistence (wait times)", styles["H1c"]))
    if figs.get("fig6") and figs["fig6"].exists():
        story.append(Image(str(figs["fig6"]), width=170 * mm, height=64 * mm))
    wh = summary["wait_H_to_L"]
    wl = summary["wait_L_to_H"]
    gh = summary["gaps_between_highs"]
    story.append(
        Paragraph(
            f"H→L wait: mean={wh.get('mean', 0):.3f}, median={wh.get('median', 0):.2f}, "
            f"mode={wh.get('mode')}, var={wh.get('variance', 0):.3f}. "
            f"L→H wait: mean={wl.get('mean', 0):.3f}, median={wl.get('median', 0):.2f}. "
            f"Gap between successive HIGH episodes: mean={gh.get('mean', 0):.3f}.",
            styles["B"],
        )
    )

    story.append(Paragraph("9. Frequency of each cold depth", styles["H1c"]))
    if figs.get("fig7") and figs["fig7"].exists():
        story.append(Image(str(figs["fig7"]), width=170 * mm, height=64 * mm))

    story.append(Paragraph("10. Operational takeaways", styles["H1c"]))
    story.append(
        Paragraph(
            f"• Cold depths are right-skewed: median {s.get('median', 0):.1f} vs mean {s.get('mean', 0):.2f}; "
            f"max observed {s.get('max', 0)} — keep design hist_max ≥ this.<br/>"
            f"• After depth ≥{high_thr}, following episodes tend toward the global mean "
            f"(next+1 mean {summary['next3_after_high'].get('1', {}).get('mean', 0):.2f}).<br/>"
            f"• Break multipliers after deep cold average ~{bs.get('mean', 0):.2f}x for 2.00x targets in expectation.<br/>"
            f"• Size M for the upper tail of T-triggered depth experienced, not only the mean.<br/>"
            f"• Descriptive history only — not a guaranteed predictive edge.",
            styles["B"],
        )
    )
    story.append(Spacer(1, 4 * mm))
    story.append(HRFlowable(width="100%", thickness=0.5, color=colors.grey))
    story.append(
        Paragraph(
            "Method: Cold = consecutive mult &lt; 2.00x. High = depth ≥ threshold. "
            "T-triggered depth = L−T+1 for runs with L≥T. "
            "JSON sidecar: cold_depth_transition_analysis.json",
            styles["S"],
        )
    )

    doc.build(story)


# ---------------------------------------------------------------------------
# Text fallback report (always written)
# ---------------------------------------------------------------------------

def write_text_report(path: Path, summary: Dict[str, Any], high_thr: int) -> None:
    s = summary["stats_all_depths"]
    lines = [
        "COLD DEPTH TRANSITION ANALYSIS REPORT",
        f"Generated: {summary.get('generated_at')}",
        f"Rounds: {summary['n_rounds']:,} | Cold runs: {summary['n_cold_runs']:,}",
        "",
        "=== ALL COLD DEPTHS ===",
        f"  n={s.get('n')} mean={s.get('mean'):.4f} median={s.get('median')} mode={s.get('mode')}",
        f"  var={s.get('variance'):.4f} stdev={s.get('stdev'):.4f} min={s.get('min')} max={s.get('max')}",
        f"  p25={s.get('p25')} p75={s.get('p75')} p90={s.get('p90')}",
        "",
        f"=== NEXT 3 AFTER DEPTH ≥ {high_thr} ===",
    ]
    for pos in ["1", "2", "3"]:
        st = summary["next3_after_high"].get(pos, {})
        lines.append(
            f"  Next+{pos}: n={st.get('n')} mean={st.get('mean', 0):.4f} "
            f"median={st.get('median')} mode={st.get('mode')} var={st.get('variance', 0):.4f}"
        )
    bs = summary["break_mult_after_high"]
    lines += [
        "",
        f"=== BREAK MULT AFTER DEPTH ≥ {high_thr} ===",
        f"  n={bs.get('n')} mean={bs.get('mean', 0):.4f}x median={bs.get('median')} mode={bs.get('mode')}",
        "",
        "=== TRANSITIONS ===",
        f"  {summary['transitions']}",
        f"  deeper/shallower/equal: {summary['gt_lt_eq_prev']}",
        f"  after high: {summary['after_high']}",
        "",
        "=== T-TRIGGERED DEPTH EXPERIENCED ===",
    ]
    for T, d in sorted(summary["t_triggered_depth"].items(), key=lambda x: int(x[0])):
        b = summary["t_triggered_break"].get(T, {})
        if d.get("n", 0) == 0:
            continue
        lines.append(
            f"  T={T}: n={d['n']} mean_depth={d['mean']:.4f} med_depth={d['median']} "
            f"mean_break={b.get('mean', 0):.4f}x"
        )
    lines += [
        "",
        "=== REGIME WAITS ===",
        f"  H→L: {summary['wait_H_to_L']}",
        f"  L→H: {summary['wait_L_to_H']}",
        f"  gaps between highs: {summary['gaps_between_highs']}",
        "",
        "END",
    ]
    path.write_text("\n".join(lines), encoding="utf-8")


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main() -> int:
    ap = argparse.ArgumentParser(description="Cold depth transition analysis")
    ap.add_argument("--data-dir", default="round_data")
    ap.add_argument("--out", default="analysis_report")
    ap.add_argument("--high-threshold", type=int, default=3)
    args = ap.parse_args()

    data_dir = Path(args.data_dir)
    out_dir = Path(args.out)
    fig_dir = out_dir / "cold_depth_figures"
    out_dir.mkdir(parents=True, exist_ok=True)
    fig_dir.mkdir(parents=True, exist_ok=True)

    crashes = load_crashes(data_dir)
    if len(crashes) < 50:
        print("ERROR: insufficient rounds loaded (<50). Check --data-dir path.")
        return 1

    mults = [m for _, m, _ in crashes]
    cold_runs = find_cold_runs(mults, 2.0)
    high_thr = int(args.high_threshold)
    depths_seq = [r["length"] for r in cold_runs]
    max_d = max(depths_seq) if depths_seq else 0

    print(f"Rounds: {len(crashes):,} | Cold runs: {len(cold_runs):,} | Max cold: {max_d}")

    stats_all = dist_stats(depths_seq)

    # Next 3 after high
    next3_samples: List[List[int]] = []
    for i, r in enumerate(cold_runs):
        if r["length"] >= high_thr:
            nxt = [cold_runs[i + j]["length"] for j in range(1, 4) if i + j < len(cold_runs)]
            if len(nxt) == 3:
                next3_samples.append(nxt)
    next3_by_pos: Dict[int, List[int]] = {1: [], 2: [], 3: []}
    for s in next3_samples:
        for i, v in enumerate(s):
            next3_by_pos[i + 1].append(v)
    next3_stats = {p: dist_stats(vs) for p, vs in next3_by_pos.items()}

    breaks_ge = [
        float(r["break_mult"])
        for r in cold_runs
        if r["length"] >= high_thr and r["break_mult"] is not None
    ]
    break_stats = dist_stats(breaks_ge)
    break_by_depth: Dict[int, List[float]] = defaultdict(list)
    for r in cold_runs:
        if r["break_mult"] is not None and r["length"] >= high_thr:
            break_by_depth[r["length"]].append(float(r["break_mult"]))

    t_depth_stats: Dict[int, Dict[str, Any]] = {}
    t_break_stats: Dict[int, Dict[str, Any]] = {}
    for T in range(3, 9):
        evs = t_triggered(cold_runs, T)
        t_depth_stats[T] = dist_stats([e["depth_experienced"] for e in evs])
        t_break_stats[T] = dist_stats([e["break_mult"] for e in evs])

    transitions: Counter = Counter()
    for a, b in zip(depths_seq, depths_seq[1:]):
        ha, hb = a >= high_thr, b >= high_thr
        key = ("H" if ha else "L") + "→" + ("H" if hb else "L")
        transitions[key] += 1

    gt_prev = sum(1 for a, b in zip(depths_seq, depths_seq[1:]) if b > a)
    lt_prev = sum(1 for a, b in zip(depths_seq, depths_seq[1:]) if b < a)
    eq_prev = sum(1 for a, b in zip(depths_seq, depths_seq[1:]) if b == a)
    after_high = {
        "deeper": sum(1 for a, b in zip(depths_seq, depths_seq[1:]) if a >= high_thr and b > a),
        "shallower": sum(1 for a, b in zip(depths_seq, depths_seq[1:]) if a >= high_thr and b < a),
        "equal": sum(1 for a, b in zip(depths_seq, depths_seq[1:]) if a >= high_thr and b == a),
    }

    wait_HL = wait_to_other(depths_seq, high_thr, True)
    wait_LH = wait_to_other(depths_seq, high_thr, False)
    high_idx = [i for i, d in enumerate(depths_seq) if d >= high_thr]
    gaps_HH = (
        [high_idx[i + 1] - high_idx[i] for i in range(len(high_idx) - 1)] if len(high_idx) > 1 else []
    )

    summary: Dict[str, Any] = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "n_rounds": len(crashes),
        "n_cold_runs": len(cold_runs),
        "high_threshold": high_thr,
        "stats_all_depths": stats_all,
        "next3_after_high": {str(k): v for k, v in next3_stats.items()},
        "break_mult_after_high": break_stats,
        "transitions": dict(transitions),
        "gt_lt_eq_prev": {"deeper": gt_prev, "shallower": lt_prev, "equal": eq_prev},
        "after_high": after_high,
        "wait_H_to_L": dist_stats(wait_HL),
        "wait_L_to_H": dist_stats(wait_LH),
        "gaps_between_highs": dist_stats(gaps_HH),
        "t_triggered_depth": {str(k): v for k, v in t_depth_stats.items()},
        "t_triggered_break": {str(k): v for k, v in t_break_stats.items()},
    }

    # Always write JSON + text
    json_path = out_dir / "cold_depth_transition_analysis.json"
    json_path.write_text(json.dumps(summary, indent=2), encoding="utf-8")
    txt_path = out_dir / "cold_depth_transition_analysis.txt"
    write_text_report(txt_path, summary, high_thr)

    print(json.dumps({"n_rounds": summary["n_rounds"], "n_cold_runs": summary["n_cold_runs"],
                      "stats_all_depths": stats_all}, indent=2))

    # Charts + PDF
    print("Generating charts ...")
    figs = make_charts(
        fig_dir,
        depths_seq,
        stats_all,
        max_d,
        high_thr,
        next3_by_pos,
        next3_stats,
        break_by_depth,
        transitions,
        t_depth_stats,
        wait_HL,
        wait_LH,
    )

    pdf_path = out_dir / "Cold_Depth_Transition_Analysis_Report.pdf"
    print("Building PDF ...")
    build_pdf(pdf_path, summary, figs, high_thr)

    # Verify outputs are non-empty
    print("\n=== OUTPUT VERIFICATION ===")
    ok = True
    for label, path in [
        ("JSON", json_path),
        ("TXT", txt_path),
        ("PDF", pdf_path),
        *[(k, v) for k, v in figs.items()],
    ]:
        exists = path.exists()
        size = path.stat().st_size if exists else 0
        status = "OK" if exists and size > 500 else "EMPTY/MISSING"
        if status != "OK":
            ok = False
        print(f"  {label:12} {status:14} {size:>10} bytes  {path}")

    if not ok:
        print("WARNING: some outputs are empty — check errors above.")
        return 1
    print("All report files written successfully.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
