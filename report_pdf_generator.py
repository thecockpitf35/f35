#!/usr/bin/env python3
# =============================================================================
#  ARMAGEDDON SUPREME v15.2 - AUTOMATED REPORT PDF GENERATOR & DISPATCHER
#  Generates professional multi-page PDF reports and dispatches via Telegram & Email.
# =============================================================================

import os
import sys
import json
import time
import urllib.request
import urllib.parse
import smtplib
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.mime.base import MIMEBase
from email import encoders
from datetime import datetime
from typing import Optional, Dict, Any, List

try:
    import yaml
except ImportError:
    yaml = None


# =============================================================================
# 1. Pure-Python Standalone PDF Document Engine (Zero External Dependencies)
# =============================================================================

class SimplePDFBuilder:
    """
    High-fidelity, pure Python PDF 1.4 writer.
    Renders styled headers, KPI cards, structured data tables, and preformatted text
    without requiring any external C-libraries or third-party packages.
    """
    def __init__(self, page_width=595, page_height=842): # Standard A4 (points)
        self.w = page_width
        self.h = page_height
        self.margin_x = 36
        self.margin_y = 36
        self.pages = []
        self.current_stream = []
        self.cursor_y = self.h - self.margin_y
        self.page_num = 1
        self._new_page()

    def _new_page(self):
        if self.current_stream:
            self._draw_page_decorations()
            self.pages.append("".join(self.current_stream))
            self.current_stream = []
            self.page_num += 1
        self.cursor_y = self.h - self.margin_y - 20
        # Background canvas subtle tone
        self._rect(0, 0, self.w, self.h, fill_color=(0.98, 0.98, 0.99), stroke=False)
        self._rect(self.margin_x - 10, self.margin_y - 10, self.w - 2*(self.margin_x - 10), self.h - 2*(self.margin_y - 10),
                   fill_color=(1.0, 1.0, 1.0), stroke_color=(0.88, 0.90, 0.93), stroke=True)

    def _draw_page_decorations(self):
        # Header banner line
        self._rect(self.margin_x, self.h - 35, self.w - 2*self.margin_x, 1.5, fill_color=(0.15, 0.35, 0.65), stroke=False)
        # Header text
        self._text("ARMAGEDDON SUPREME v15.2 | HOLISTIC BACKTEST & SYSTEM AUDIT", self.margin_x, self.h - 30, font="F2", size=8, color=(0.4, 0.45, 0.55))
        # Footer
        footer_text = f"Page {self.page_num}  •  Generated {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}  •  CONFIDENTIAL & PROPRIETARY"
        self._text(footer_text, self.margin_x, 22, font="F1", size=7.5, color=(0.5, 0.55, 0.65))

    def _text(self, text: str, x: float, y: float, font="F1", size=10, color=(0.1, 0.1, 0.1)):
        r, g, b = color
        safe_text = (text.replace("\\", "\\\\")
                         .replace("(", "\\(")
                         .replace(")", "\\)")
                         .encode("latin-1", "replace").decode("latin-1"))
        self.current_stream.append(
            f"BT /{font} {size:.1f} Tf {r:.3f} {g:.3f} {b:.3f} rg {x:.2f} {y:.2f} Td ({safe_text}) Tj ET\n"
        )

    def _rect(self, x: float, y: float, width: float, height: float, fill_color=None, stroke_color=None, stroke=True):
        cmd = []
        if fill_color:
            r, g, b = fill_color
            cmd.append(f"{r:.3f} {g:.3f} {b:.3f} rg\n")
        if stroke_color:
            r, g, b = stroke_color
            cmd.append(f"{r:.3f} {g:.3f} {b:.3f} RG\n")
        elif stroke:
            cmd.append("0.85 0.87 0.90 RG\n")

        cmd.append(f"{x:.2f} {y:.2f} {width:.2f} {height:.2f} re\n")
        if fill_color and stroke:
            cmd.append("B\n")
        elif fill_color:
            cmd.append("f\n")
        elif stroke:
            cmd.append("S\n")
        self.current_stream.append("".join(cmd))

    def check_page_space(self, needed_height: float):
        if self.cursor_y - needed_height < self.margin_y + 30:
            self._new_page()

    def add_title(self, title: str, subtitle: str = None):
        self.check_page_space(60)
        # Header banner box
        box_h = 50 if subtitle else 35
        self.cursor_y -= box_h
        self._rect(self.margin_x, self.cursor_y, self.w - 2*self.margin_x, box_h,
                   fill_color=(0.08, 0.18, 0.36), stroke=False)
        self._text(title, self.margin_x + 12, self.cursor_y + box_h - 22, font="F2", size=15, color=(1.0, 1.0, 1.0))
        if subtitle:
            self._text(subtitle, self.margin_x + 12, self.cursor_y + 10, font="F1", size=8.5, color=(0.80, 0.88, 1.0))
        self.cursor_y -= 15

    def add_section_header(self, text: str):
        self.check_page_space(35)
        self.cursor_y -= 24
        self._rect(self.margin_x, self.cursor_y, self.w - 2*self.margin_x, 20,
                   fill_color=(0.92, 0.94, 0.97), stroke_color=(0.75, 0.80, 0.88), stroke=True)
        self._rect(self.margin_x, self.cursor_y, 4, 20, fill_color=(0.12, 0.35, 0.70), stroke=False)
        self._text(text.upper(), self.margin_x + 10, self.cursor_y + 6, font="F2", size=9.5, color=(0.10, 0.20, 0.40))
        self.cursor_y -= 8

    def add_kpi_cards(self, kpi_list: List[Dict[str, Any]]):
        """Renders responsive 2 or 3 column KPI summary cards."""
        self.check_page_space(55)
        cols = len(kpi_list)
        card_w = (self.w - 2*self.margin_x - (cols - 1)*8) / cols
        card_h = 42
        self.cursor_y -= card_h
        
        for i, kpi in enumerate(kpi_list):
            cx = self.margin_x + i * (card_w + 8)
            # Card background
            bg_color = kpi.get("bg_color", (0.96, 0.97, 0.99))
            border_color = kpi.get("border_color", (0.80, 0.85, 0.92))
            self._rect(cx, self.cursor_y, card_w, card_h, fill_color=bg_color, stroke_color=border_color, stroke=True)
            # Title
            self._text(kpi.get("label", "").upper(), cx + 8, self.cursor_y + card_h - 13, font="F2", size=7.5, color=(0.35, 0.40, 0.50))
            # Value
            val_color = kpi.get("color", (0.1, 0.1, 0.1))
            self._text(str(kpi.get("value", "")), cx + 8, self.cursor_y + 11, font="F2", size=12, color=val_color)
            if "sub" in kpi:
                self._text(str(kpi.get("sub", "")), cx + card_w - 55, self.cursor_y + 11, font="F1", size=7, color=(0.4, 0.45, 0.5))
        self.cursor_y -= 10

    def add_table(self, headers: List[str], rows: List[List[str]], col_widths: List[float] = None):
        if not rows:
            return
        total_w = self.w - 2 * self.margin_x
        if not col_widths:
            cw = total_w / len(headers)
            col_widths = [cw] * len(headers)
        else:
            # Normalize widths to total_w
            s = sum(col_widths)
            col_widths = [(w / s) * total_w for w in col_widths]

        row_h = 16
        # Header space
        self.check_page_space(row_h * 2 + 10)
        self.cursor_y -= row_h
        # Draw header row
        self._rect(self.margin_x, self.cursor_y, total_w, row_h, fill_color=(0.15, 0.28, 0.48), stroke=False)
        x_pos = self.margin_x
        for h_text, cw in zip(headers, col_widths):
            self._text(h_text, x_pos + 4, self.cursor_y + 4.5, font="F2", size=8, color=(1.0, 1.0, 1.0))
            x_pos += cw

        # Draw data rows
        for r_idx, row in enumerate(rows):
            self.check_page_space(row_h)
            self.cursor_y -= row_h
            bg_col = (1.0, 1.0, 1.0) if r_idx % 2 == 0 else (0.95, 0.97, 0.99)
            self._rect(self.margin_x, self.cursor_y, total_w, row_h, fill_color=bg_col, stroke_color=(0.85, 0.88, 0.92), stroke=True)
            x_pos = self.margin_x
            for c_idx, cell_text in enumerate(row):
                cw = col_widths[c_idx]
                c_str = str(cell_text)
                font_name = "F2" if c_idx == 0 or "KES" in c_str or "%" in c_str else "F1"
                # Text color based on content
                t_color = (0.15, 0.15, 0.15)
                if "+" in c_str and ("KES" in c_str or "%" in c_str):
                    t_color = (0.05, 0.50, 0.15)
                elif "-" in c_str and ("KES" in c_str or "%" in c_str):
                    t_color = (0.70, 0.10, 0.10)
                self._text(c_str, x_pos + 4, self.cursor_y + 4.5, font=font_name, size=7.5, color=t_color)
                x_pos += cw
        self.cursor_y -= 10

    def add_key_value_grid(self, kv_dict: Dict[str, str], cols=2):
        items = list(kv_dict.items())
        total_w = self.w - 2 * self.margin_x
        col_w = total_w / cols
        row_h = 15
        
        for i in range(0, len(items), cols):
            self.check_page_space(row_h)
            self.cursor_y -= row_h
            chunk = items[i:i+cols]
            for c_idx, (k, v) in enumerate(chunk):
                cx = self.margin_x + c_idx * col_w
                self._rect(cx, self.cursor_y, col_w - 4, row_h, fill_color=(0.97, 0.98, 1.0), stroke_color=(0.88, 0.91, 0.95), stroke=True)
                self._text(f"{k}:", cx + 4, self.cursor_y + 4, font="F2", size=7.5, color=(0.25, 0.30, 0.40))
                self._text(str(v), cx + 115, self.cursor_y + 4, font="F1", size=7.5, color=(0.10, 0.10, 0.15))
        self.cursor_y -= 8

    def add_preformatted_text(self, text_lines: List[str], font="F3", size=7.0):
        """Renders monospace code/log block with page wrapping."""
        line_h = size * 1.35
        for line in text_lines:
            self.check_page_space(line_h)
            self.cursor_y -= line_h
            # Draw subtle line
            self._text(line[:120], self.margin_x + 6, self.cursor_y + 2, font=font, size=size, color=(0.15, 0.18, 0.22))
        self.cursor_y -= 6

    def add_line_chart(
        self,
        title: str,
        series_list: List[Dict[str, Any]], # [{"name": str, "points": [(x, y)], "color": (r,g,b)}]
        x_label: str = "Hours Elapsed",
        y_label: str = "Profit (KES)",
        chart_height: float = 120.0
    ):
        """
        Draws a pure vector line chart directly in PDF stream with grid, axes, multi-line series, and legend.
        """
        self.check_page_space(chart_height + 35)
        total_w = self.w - 2 * self.margin_x
        self.cursor_y -= 18
        self._text(title, self.margin_x + 4, self.cursor_y + 4, font="F2", size=9, color=(0.15, 0.25, 0.45))
        
        # Plot area dimensions
        plot_x = self.margin_x + 45
        plot_w = total_w - 55
        plot_h = chart_height - 30
        self.cursor_y -= chart_height
        plot_y = self.cursor_y + 18

        # Draw plot background and border
        self._rect(plot_x, plot_y, plot_w, plot_h, fill_color=(0.98, 0.99, 1.0), stroke_color=(0.82, 0.86, 0.92), stroke=True)

        # Collect global min/max
        all_x = []
        all_y = []
        for s in series_list:
            for pt in s.get("points", []):
                all_x.append(pt[0])
                all_y.append(pt[1])

        if not all_x or not all_y:
            return

        min_x, max_x = min(all_x), max(all_x)
        min_y, max_y = min(0.0, min(all_y)), max(100.0, max(all_y))
        if max_x == min_x:
            max_x += 1.0
        if max_y == min_y:
            max_y += 1.0

        # Draw horizontal grid lines and Y-axis tick labels
        num_y_ticks = 4
        for i in range(num_y_ticks + 1):
            y_val = min_y + (max_y - min_y) * (i / num_y_ticks)
            cur_y = plot_y + plot_h * (i / num_y_ticks)
            # Grid line
            self.current_stream.append(
                f"0.88 0.90 0.94 RG 0.5 w [2 2] 0 d {plot_x:.2f} {cur_y:.2f} m {plot_x + plot_w:.2f} {cur_y:.2f} l S [] 0 d\n"
            )
            # Y label
            lbl_y = f"{y_val:,.0f}" if y_val >= 1000 or y_val <= -1000 else f"{y_val:.0f}"
            self._text(lbl_y, self.margin_x + 2, cur_y - 3, font="F1", size=6.5, color=(0.40, 0.45, 0.55))

        # Draw X-axis tick labels
        num_x_ticks = 5
        for i in range(num_x_ticks + 1):
            x_val = min_x + (max_x - min_x) * (i / num_x_ticks)
            cur_x = plot_x + plot_w * (i / num_x_ticks)
            lbl_x = f"{x_val:.0f}h" if x_val < 24 else f"{x_val/24:.1f}d"
            self._text(lbl_x, cur_x - 8, plot_y - 10, font="F1", size=6.5, color=(0.40, 0.45, 0.55))

        # Axis Titles
        self._text(y_label, self.margin_x + 2, plot_y + plot_h + 3, font="F2", size=6.5, color=(0.30, 0.35, 0.45))
        self._text(x_label, plot_x + plot_w - 45, plot_y - 12, font="F2", size=6.5, color=(0.30, 0.35, 0.45))

        # Draw lines for each series
        for s in series_list:
            pts = s.get("points", [])
            if len(pts) < 2:
                continue
            r, g, b = s.get("color", (0.2, 0.4, 0.8))
            self.current_stream.append(f"q {r:.3f} {g:.3f} {b:.3f} RG 1.5 w 1 j 1 J\n")
            first = True
            for px, py in pts:
                cx = plot_x + ((px - min_x) / (max_x - min_x)) * plot_w
                cy = plot_y + ((py - min_y) / (max_y - min_y)) * plot_h
                if first:
                    self.current_stream.append(f"{cx:.2f} {cy:.2f} m\n")
                    first = False
                else:
                    self.current_stream.append(f"{cx:.2f} {cy:.2f} l\n")
            self.current_stream.append("S Q\n")

        # Draw Legend
        leg_x = plot_x + 10
        leg_y = plot_y + plot_h - 12
        for idx, s in enumerate(series_list):
            r, g, b = s.get("color", (0.2, 0.4, 0.8))
            lx = leg_x + idx * 125
            self._rect(lx, leg_y + 1, 10, 4, fill_color=(r, g, b), stroke=False)
            self._text(s.get("name", ""), lx + 14, leg_y, font="F2", size=6.5, color=(0.2, 0.25, 0.35))

        self.cursor_y -= 8

    def compile(self) -> bytes:
        if self.current_stream:
            self._draw_page_decorations()
            self.pages.append("".join(self.current_stream))
            self.current_stream = []

        objects = []
        
        # Object 1: Catalog
        objects.append("1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n")
        
        # Object 2: Pages root
        page_refs = " ".join([f"{3 + i*2} 0 R" for i in range(len(self.pages))])
        objects.append(f"2 0 obj\n<< /Type /Pages /Kids [{page_refs}] /Count {len(self.pages)} >>\nendobj\n")
        
        # Object 3, 4 ...: Pages and Content Streams
        obj_id = 3
        for page_content in self.pages:
            content_bytes = page_content.encode("latin-1")
            content_obj_id = obj_id + 1
            # Page object
            page_obj = (
                f"{obj_id} 0 obj\n"
                f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {self.w} {self.h}] "
                f"/Contents {content_obj_id} 0 R /Resources << /Font << "
                f"/F1 << /Type /Font /Subtype /Type1 /BaseFont /Helvetica >> "
                f"/F2 << /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold >> "
                f"/F3 << /Type /Font /Subtype /Type1 /BaseFont /Courier >> "
                f"/F4 << /Type /Font /Subtype /Type1 /BaseFont /Courier-Bold >> "
                f">> >> >>\nendobj\n"
            )
            objects.append(page_obj)
            
            # Content stream object
            stream_obj = (
                f"{content_obj_id} 0 obj\n"
                f"<< /Length {len(content_bytes)} >>\n"
                f"stream\n{page_content}\nendstream\nendobj\n"
            )
            objects.append(stream_obj)
            obj_id += 2

        # Build xref table
        header = "%PDF-1.4\n%\xe2\xe3\xcf\xd3\n"
        body = "".join(objects)
        
        offsets = [0]
        curr_offset = len(header.encode("latin-1"))
        for obj_str in objects:
            offsets.append(curr_offset)
            curr_offset += len(obj_str.encode("latin-1"))
            
        xref = f"xref\n0 {len(offsets)}\n0000000000 65535 f \n"
        for off in offsets[1:]:
            xref += f"{off:010d} 00000 n \n"
            
        trailer = (
            f"trailer\n<< /Size {len(offsets)} /Root 1 0 R >>\n"
            f"startxref\n{curr_offset}\n%%EOF\n"
        )
        
        full_pdf = header.encode("latin-1") + body.encode("latin-1") + xref.encode("latin-1") + trailer.encode("latin-1")
        return full_pdf


# =============================================================================
# 2. High-Level Report PDF Compiler
# =============================================================================

def build_pdf_report(
    report_text: str,
    json_data: Dict[str, Any],
    output_pdf_path: str = "betting_deep_analysis_report.pdf"
) -> str:
    """
    Builds a beautifully styled, comprehensive PDF report from the backtest output.
    """
    pdf = SimplePDFBuilder()
    
    # ─── Page 1: Executive Dashboard & Top Archetypes ─────────────────────────
    pdf.add_title(
        "ARMAGEDDON SUPREME v15.2 - DEEP-CALIBRATED REPORT",
        f"Multi-Source Unified Ingestion & Backtest Engine  •  {datetime.now().strftime('%B %d, %Y - %H:%M:%S UTC')}"
    )

    top_arch = json_data.get("top_archetypes", {})
    top_bal = top_arch.get("top_balanced", {})
    top_agg = top_arch.get("top_aggressive", {})
    top_con = top_arch.get("top_conservative", {})
    crash_analysis = json_data.get("crash_analysis", {})
    ab_bench = json_data.get("ab_benchmark", {}).get("delta", {})

    # Top KPI Cards
    kpis = [
        {"label": "Net Profit", "value": f"+{top_bal.get('net_profit', 0.0):.2f} KES", "color": (0.05, 0.55, 0.15), "bg_color": (0.92, 0.98, 0.92)},
        {"label": "Vault Reserves", "value": f"+{top_bal.get('banked_reserves', 0.0):.2f} KES", "color": (0.10, 0.35, 0.75), "bg_color": (0.92, 0.95, 1.0)},
        {"label": "Win Rate", "value": f"{top_bal.get('win_rate', 0.0):.1f}%", "color": (0.2, 0.2, 0.2)},
        {"label": "Profit Factor", "value": f"{top_bal.get('profit_factor', 0.0):.2f}", "color": (0.1, 0.45, 0.2)},
        {"label": "Max Drawdown", "value": f"{top_bal.get('max_drawdown_pct', 0.0):.1f}%", "color": (0.75, 0.15, 0.15), "bg_color": (1.0, 0.94, 0.94)},
    ]
    pdf.add_kpi_cards(kpis)

    # Ingestion & System Telemetry Grid
    pdf.add_section_header("1. Ingestion Telemetry & Empirical Dataset")
    
    # Calculate robust hit rates and entropy with fallbacks if not directly present in crash_analysis
    hit_rate_2x = crash_analysis.get('empirical_2x_hit_rate')
    if hit_rate_2x is None or hit_rate_2x == 0.0:
        under_2x = crash_analysis.get('under_2x_pct', 0.0)
        hit_rate_2x = round(100.0 - under_2x, 2) if under_2x > 0 else 0.0

    hit_rate_10x = crash_analysis.get('empirical_10x_pink_rate')
    if hit_rate_10x is None or hit_rate_10x == 0.0:
        classes = crash_analysis.get('classes', {})
        total_r = crash_analysis.get('total_rounds', 0)
        if total_r > 0 and classes:
            pink_sum = sum(v for k, v in classes.items() if any(x in k for x in ("10.00x", "20.00x", "50.00x", "100.00x")))
            hit_rate_10x = round((pink_sum / total_r) * 100.0, 2)
        else:
            hit_rate_10x = 0.0

    entropy_val = crash_analysis.get('entropy', 0.0)
    if entropy_val == 0.0:
        classes = crash_analysis.get('classes', {})
        total_r = crash_analysis.get('total_rounds', 0)
        if total_r > 0 and classes:
            for count in classes.values():
                if count > 0:
                    p = count / float(total_r)
                    entropy_val -= p * math.log2(p)
            entropy_val = round(entropy_val, 3)

    ds_grid = {
        "Total Historical Rounds": f"{json_data.get('total_rounds', 0):,}",
        "Configurations Simulated": f"{json_data.get('total_configs_tested', 0):,}",
        "2.00x+ Hit Rate": f"{hit_rate_2x:.2f}%",
        "10.00x+ Pink Rate": f"{hit_rate_10x:.2f}%",
        "Max Cold Streak Observed": f"{crash_analysis.get('max_cold_streak', 15)} consecutive rounds",
        "Average Crash Multiplier": f"{crash_analysis.get('avg_crash', 0.0):.2f}x",
        "Shannon Entropy": f"{entropy_val:.3f} bits",
        "Solvency Capital Anchor": "2,500.00 KES Baseline"
    }
    pdf.add_key_value_grid(ds_grid, cols=2)

    # Top Archetypes Comparison Table
    pdf.add_section_header("2. Core Calibrated Strategy Archetypes")
    arch_headers = ["Archetype", "Label", "Net Profit", "Reserves", "Win Rate", "Drawdown", "Profit Factor", "T / M Setup"]
    arch_rows = []
    
    for name, item in [("Balanced", top_bal), ("Aggressive", top_agg), ("Conservative", top_con)]:
        if item:
            cfg = item.get("config", {})
            arch_rows.append([
                name,
                item.get("label", "N/A"),
                f"+{item.get('net_profit', 0.0):.2f} KES",
                f"+{item.get('banked_reserves', 0.0):.2f} KES",
                f"{item.get('win_rate', 0.0):.1f}%",
                f"{item.get('max_drawdown_pct', 0.0):.1f}%",
                f"{item.get('profit_factor', 0.0):.2f}",
                f"T={cfg.get('T', 6)}, M={cfg.get('M', 11)}"
            ])
    pdf.add_table(arch_headers, arch_rows, col_widths=[75, 95, 80, 75, 55, 55, 60, 80])

    # ColdPreHit Benchmark Delta
    if ab_bench:
        pdf.add_section_header("3. ColdPreHit & AI Shield Performance Uplift (A/B Test)")
        profit_delta = ab_bench.get('profit_delta_kes', ab_bench.get('net_profit_diff_kes', 0.0))
        traps_defended = ab_bench.get('catastrophic_traps_defended', ab_bench.get('cold_traps_intercepted', 0))
        traps_intercepted = ab_bench.get('cold_traps_intercepted', traps_defended)
        hot_surges = ab_bench.get('hot_surges_exploited', 0)
        drawdown_red = ab_bench.get('max_drawdown_reduction_kes', 0.0)

        shield_grid = {
            "Max Drawdown Reduction": f"-{drawdown_red:.2f} KES (Drawdown Protection)",
            "Catastrophic Traps Defended": f"{traps_defended} Deep Cold Traps Defended",
            "False Flag Traps Blocked": f"{traps_intercepted} Precursors Intercepted",
            "Hot Surges Exploited": f"{hot_surges} Winning Runs Multiplied",
            "Net Profit Enhancement": f"+{profit_delta:.2f} KES Higher Capital Growth",
            "Dynamic Safe T Boundaries": "4 <= T <= 9 Strictly Enforced"
        }
        pdf.add_key_value_grid(shield_grid, cols=2)

    # ─── Page 2: Capital Scaling & Profit Accumulation Analysis ───────────────
    profit_acc = json_data.get("profit_accumulation_table", [])
    if profit_acc:
        pdf.add_section_header("4. Profit Accumulation Roadmap by Starting Capital (10k - 100k Milestones)")
        p_headers = ["Milestone", "Cap 2,500 (Norm)", "Cap 5,000 (Norm)", "Cap 10,000 (Norm)", "Cap 20,000 (Norm)", "Cap 50,000 (Norm)", "Cap 50,000 (High-Yield)"]
        p_rows = []
        for r in profit_acc[:7]:
            t_map = r.get("times_by_capital_mode", {})
            p_rows.append([
                r.get("milestone_label", ""),
                t_map.get(2500, {}).get("normal", "N/A"),
                t_map.get(5000, {}).get("normal", "N/A"),
                t_map.get(10000, {}).get("normal", "N/A"),
                t_map.get(20000, {}).get("normal", "N/A"),
                t_map.get(50000, {}).get("normal", "N/A"),
                t_map.get(50000, {}).get("profit_driven", "N/A"),
            ])
        pdf.add_table(p_headers, p_rows, col_widths=[75, 75, 75, 75, 75, 75, 80])

    # Profit vs. Time Line Chart (Vector Graphics)
    scaling_sims = json_data.get("capital_scaling_simulations", {}).get("by_mode", {})
    if scaling_sims:
        chart_series = []
        
        # 1. 2.5k Cautious
        cautious_eq = scaling_sims.get("extra_cautious", {}).get("by_capital", {}).get(2500, {}).get("sampled_equity", [])
        if cautious_eq:
            pts = [(pt["hours"], pt["profit"]) for pt in cautious_eq]
            chart_series.append({"name": "2.5k Extra Cautious", "points": pts, "color": (0.20, 0.45, 0.85)})
        
        # 2. 10k Balanced
        normal_eq = scaling_sims.get("normal", {}).get("by_capital", {}).get(10000, {}).get("sampled_equity", [])
        if normal_eq:
            pts = [(pt["hours"], pt["profit"]) for pt in normal_eq]
            chart_series.append({"name": "10k Balanced (Normal)", "points": pts, "color": (0.10, 0.65, 0.25)})

        # 3. 50k Profit-Driven
        profit_eq = scaling_sims.get("profit_driven", {}).get("by_capital", {}).get(50000, {}).get("sampled_equity", [])
        if profit_eq:
            pts = [(pt["hours"], pt["profit"]) for pt in profit_eq]
            chart_series.append({"name": "50k Profit-Driven", "points": pts, "color": (0.85, 0.40, 0.10)})

        if chart_series:
            pdf.add_line_chart(
                title="Profit Growth vs. Operational Hours Elapsed (Multi-Capital Simulation)",
                series_list=chart_series,
                x_label="Hours Elapsed (~180 rounds/hr)",
                y_label="Net Profit (KES)",
                chart_height=110.0
            )

    # Capital Guidance Table
    cap_guidance = json_data.get("capital_guidance_table", [])
    if cap_guidance:
        pdf.add_section_header("5. Strategic Capital Guidance & Operational Horizon Roadmap")
        g_headers = ["Time Horizon", "Target Range (2.5k)", "Expected (10k)", "Expected (50k)", "Recommended Capital & Strategy Advice"]
        g_rows = []
        for g in cap_guidance:
            lbl = g.get("horizon_label", "")
            r_2500 = g.get("expected_range_2500", "")
            p_10k = f"+{g.get('expected_profit_10k_kes', 0.0):,.0f} KES"
            p_50k = f"+{g.get('expected_profit_50k_kes', 0.0):,.0f} KES"
            rec = f"{g.get('recommended_capital', '')} ({g.get('recommended_mode', '')})"
            g_rows.append([lbl, r_2500, p_10k, p_50k, rec])
        pdf.add_table(g_headers, g_rows, col_widths=[105, 95, 80, 80, 170])

    # ─── Page 3: Top 10 Configurations Leaderboard & ML ───────────────────────
    top_10 = json_data.get("top_10_configurations", [])
    if top_10:
        pdf.add_section_header("6. Top-10 Global Calibrated Configurations Leaderboard")
        l_headers = ["#", "Configuration Label", "Net Return", "Banked Vault", "Win Rate", "Max DD", "P.Factor", "Sharpe", "Score"]
        l_rows = []
        for c in top_10:
            l_rows.append([
                str(c.get("rank", "-")),
                str(c.get("label", "")),
                f"+{c.get('net_profit', 0.0):.2f} KES",
                f"+{c.get('banked_reserves', 0.0):.2f} KES",
                f"{c.get('win_rate', 0.0):.1f}%",
                f"{c.get('max_drawdown_pct', 0.0):.1f}%",
                f"{c.get('profit_factor', 0.0):.2f}",
                f"{c.get('sharpe_ratio', 0.0):.3f}",
                f"{c.get('composite_score', 0.0):.2f}"
            ])
        pdf.add_table(l_headers, l_rows, col_widths=[20, 150, 75, 75, 50, 50, 50, 45, 45])

    # Machine Learning Analytics Summary
    ml_report = json_data.get("ml_analytics", {})
    if ml_report:
        pdf.add_section_header("7. Machine Learning & Statistical Predictors (Random Forest & Mutual Info)")
        rf_imp = ml_report.get("feature_importances", {})
        if rf_imp:
            rf_rows = [[feat, f"{score*100:.2f}%", "Top Predictor" if idx < 3 else "Secondary Feature"]
                       for idx, (feat, score) in enumerate(list(rf_imp.items())[:6])]
            pdf.add_table(["Feature Name / Indicator", "Importance Weight", "Signal Tier"], rf_rows, col_widths=[200, 100, 100])

    # ─── Page 4: Full Detailed Forensics & Analysis Text ──────────────────────
    pdf.add_section_header("8. Complete Forensic Audit & Deep Diagnostics Text")
    # Split text into lines for monospace block
    raw_lines = [line.rstrip() for line in report_text.splitlines() if line.strip()]
    pdf.add_preformatted_text(raw_lines, font="F3", size=6.5)

    # Compile binary PDF
    pdf_bytes = pdf.compile()
    with open(output_pdf_path, "wb") as f:
        f.write(pdf_bytes)

    return output_pdf_path


# =============================================================================
# 3. Telegram & Email Dispatchers
# =============================================================================

def send_telegram_pdf(
    pdf_path: str,
    caption: Optional[str] = None,
    config: Optional[dict] = None,
    target_chat_id: Optional[str] = None,
    custom_token: Optional[str] = None
) -> dict:
    """
    Sends the generated PDF directly to the user's Telegram chat via sendDocument.
    Supports routing through primary or secondary/custom bot tokens.
    """
    if config is None:
        config = {}
    tg_cfg = config.get("telegram") or {}
    if not isinstance(tg_cfg, dict):
        tg_cfg = {}
    sec_cfg = config.get("secondary_telegram") or {}
    if not isinstance(sec_cfg, dict):
        sec_cfg = {}
        
    def _clean_tg_val(raw_val) -> str:
        if raw_val is None:
            return ""
        s = str(raw_val).strip()
        while len(s) >= 2 and s[0] == s[-1] and s[0] in ('"', "'", "\\"):
            s = s[1:-1].strip()
        return s.strip('"').strip("'").strip("\\").strip()

    def _valid_tg_token(raw_val) -> str:
        s = _clean_tg_val(raw_val)
        if not s or s.lower() in ("dummy", "placeholder", "none", "null", "your_bot_token", "changeme"):
            return ""
        if ":" not in s:
            return ""
        bot_id, secret = s.split(":", 1)
        if not bot_id.isdigit() or len(secret.strip()) < 10:
            return ""
        return s

    token = _valid_tg_token(custom_token) or _valid_tg_token(os.environ.get("TELEGRAM_BOT_TOKEN")) or _valid_tg_token(tg_cfg.get("bot_token"))
    if not token:
        token = _valid_tg_token(os.environ.get("SECONDARY_TELEGRAM_BOT_TOKEN")) or _valid_tg_token(sec_cfg.get("bot_token"))

    chat_id = _clean_tg_val(target_chat_id) or _clean_tg_val(os.environ.get("TELEGRAM_CHAT_ID")) or _clean_tg_val(tg_cfg.get("chat_id"))
    if not chat_id or chat_id in ("12345", "0", "dummy", "placeholder", "none", "null"):
        admin_ids = tg_cfg.get("admin_user_ids") or []
        first_admin = admin_ids[0] if isinstance(admin_ids, list) and admin_ids else None
        chat_id = _clean_tg_val(tg_cfg.get("alert_chat_id")) or _clean_tg_val(first_admin) or _clean_tg_val(sec_cfg.get("chat_id"))

    if not token or not chat_id:
        return {"ok": False, "error": "Telegram bot token or chat ID is missing or invalid."}

    if not os.path.exists(pdf_path):
        return {"ok": False, "error": f"PDF file not found at {pdf_path}"}

    url = f"https://api.telegram.org/bot{token}/sendDocument"
    boundary = f"----ArmageddonSupremeBoundary{int(time.time() * 1000)}"

    with open(pdf_path, "rb") as f:
        file_bytes = f.read()

    filename = os.path.basename(pdf_path)
    body = bytearray()

    def add_field(name: str, val: str):
        body.extend(f"--{boundary}\r\n".encode("utf-8"))
        body.extend(f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode("utf-8"))
        body.extend(f"{val}\r\n".encode("utf-8"))

    add_field("chat_id", str(chat_id))
    if caption:
        add_field("caption", caption[:1024])
        add_field("parse_mode", "Markdown")

    # Add PDF attachment
    body.extend(f"--{boundary}\r\n".encode("utf-8"))
    body.extend(f'Content-Disposition: form-data; name="document"; filename="{filename}"\r\n'.encode("utf-8"))
    body.extend(b"Content-Type: application/pdf\r\n\r\n")
    body.extend(file_bytes)
    body.extend(b"\r\n")
    body.extend(f"--{boundary}--\r\n".encode("utf-8"))

    req = urllib.request.Request(
        url,
        data=bytes(body),
        headers={
            "Content-Type": f"multipart/form-data; boundary={boundary}",
            "Content-Length": str(len(body))
        },
        method="POST"
    )

    try:
        with urllib.request.urlopen(req, timeout=40) as response:
            res_data = json.loads(response.read().decode("utf-8"))
            return res_data
    except Exception as e:
        return {"ok": False, "error": str(e)}


def send_email_pdf(
    pdf_path: str,
    subject: Optional[str] = None,
    body_text: Optional[str] = None,
    config: Optional[dict] = None,
    recipient: Optional[str] = None
) -> dict:
    """
    Sends the generated PDF report via SMTP Email with attachment.
    """
    if config is None:
        config = {}
    email_cfg = config.get("email") or {}
    if not isinstance(email_cfg, dict):
        email_cfg = {}

    smtp_server = os.environ.get("SMTP_SERVER") or email_cfg.get("smtp_server", "smtp.gmail.com")
    smtp_port = int(os.environ.get("SMTP_PORT") or email_cfg.get("smtp_port", 587))
    sender_email = os.environ.get("SMTP_SENDER") or email_cfg.get("sender_email", "")
    sender_password = os.environ.get("SMTP_PASSWORD") or email_cfg.get("sender_password", "")
    use_tls = bool(email_cfg.get("use_tls", True))

    recipients_list = []
    if recipient:
        recipients_list = [recipient]
    else:
        rec_val = os.environ.get("SMTP_RECIPIENT") or email_cfg.get("recipients", [])
        if isinstance(rec_val, list):
            recipients_list = rec_val
        elif isinstance(rec_val, str) and rec_val.strip():
            recipients_list = [r.strip() for r in rec_val.split(",") if r.strip()]

    if not sender_email or not sender_password or not recipients_list:
        return {
            "ok": False,
            "error": "Email configuration incomplete. Provide sender_email, sender_password, and recipients."
        }

    if not os.path.exists(pdf_path):
        return {"ok": False, "error": f"PDF file not found at {pdf_path}"}

    if subject is None:
        subject = f"📊 Armageddon Supreme v15.2 - Holistic Backtest Report ({datetime.now().strftime('%Y-%m-%d')})"

    if body_text is None:
        body_text = (
            "Greetings,\n\n"
            "Attached is the full comprehensive PDF analytics, backtest, and machine learning report "
            "for Armageddon Supreme v15.2.\n\n"
            "All telemetry, solvency audits, and optimal parameter sets have been compiled successfully.\n\n"
            "Best regards,\nArmageddon Supreme Analytics Engine"
        )

    try:
        msg = MIMEMultipart()
        msg["From"] = sender_email
        msg["To"] = ", ".join(recipients_list)
        msg["Subject"] = subject

        msg.attach(MIMEText(body_text, "plain", "utf-8"))

        with open(pdf_path, "rb") as f:
            part = MIMEBase("application", "octet-stream")
            part.set_payload(f.read())

        encoders.encode_base64(part)
        part.add_header("Content-Disposition", f'attachment; filename="{os.path.basename(pdf_path)}"')
        msg.attach(part)

        if use_tls:
            server = smtplib.SMTP(smtp_server, smtp_port, timeout=20)
            server.ehlo()
            server.starttls()
            server.ehlo()
        else:
            server = smtplib.SMTP_SSL(smtp_server, smtp_port, timeout=20)

        server.login(sender_email, sender_password)
        server.sendmail(sender_email, recipients_list, msg.as_string())
        server.quit()
        return {"ok": True, "recipients": recipients_list}
    except Exception as e:
        return {"ok": False, "error": str(e)}
