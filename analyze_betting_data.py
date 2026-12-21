#!/usr/bin/env python3
"""
Deep Betting Analysis & Telemetry Forensics Tool (Unified Wrapper)
Armageddon Supreme Advanced AI Calibration & Pattern Extraction Engine

Directly routes into the unified holistic engine in `analyze_data.py`
to provide complete multi-source historical ingestion, live betting telemetry,
machine learning predictive modeling, multi-dimensional parameter search,
and actionable upgrade roadmaps.
"""

import sys
import argparse
from analyze_data import run_unified_analysis

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Armageddon Supreme Deep Betting Analysis & Telemetry Forensics Engine")
    parser.add_argument("--mode", choices=["fast", "comprehensive", "deep"], default="comprehensive",
                        help="Backtest depth mode (fast=sensitivities only, comprehensive=sensitivities+pairwise+grid, deep=dense multi-grid)")
    parser.add_argument("--apply-best", action="store_true",
                        help="Automatically adopt and write the best-performing parameters to config_enhanced.yaml")
    args = parser.parse_args()

    run_unified_analysis(mode=args.mode, apply_best=args.apply_best)
