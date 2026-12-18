#!/usr/bin/env python3
"""
build_desktop_app.py — Generates the multi-res Windows .ico from the circular F-35 badge
and packages THE COCKPIT Armageddon v15.3 into a clean PyInstaller --onedir bundle.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from cockpit_launcher import ensure_badge_ico, resolve_app_root, resolve_data_root


def main() -> int:
    app_root = resolve_app_root()
    data_root = resolve_data_root()
    ico_path = ensure_badge_ico(app_root, data_root)

    dist_dir = app_root / "dist_desktop"
    cmd = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--noconfirm",
        "--onedir",
        "--windowed",
        "--name",
        "TheCockpit",
        "--distpath",
        str(dist_dir),
    ]
    if ico_path and ico_path.is_file():
        cmd.extend(["--icon", str(ico_path)])

    for mod in (
        "chartpro995.py",
        "network_guardian.py",
        "backbone_guardian.py",
        "feed_reliability.py",
        "cockpit_config.py",
        "dual_panel_sniper.py",
        "chart_indicators.py",
        "drawing_tools.py",
        "signal_hit_timing.py",
        "triangle_acd.py",
    ):
        p = app_root / mod
        if p.is_file():
            cmd.extend(["--add-data", f"{p}{os.pathsep}."])

    assets_dir = app_root.parent / "assets" / "aistudio"
    for asset_name in (
        "The_Cockpit_Armageddon_Trading_Badge_Updated_d97c5d81.png",
        "The_Clever_Monkey_Cockpit_Poster-3_65074e95.png",
        "image_4ce459cf.png",
    ):
        ap = assets_dir / asset_name
        if ap.is_file():
            cmd.extend(["--add-data", f"{ap}{os.pathsep}assets"])

    cmd.append(str(app_root / "cockpit_launcher.py"))
    print("Running:", " ".join(cmd))
    return subprocess.call(cmd)


if __name__ == "__main__":
    raise SystemExit(main())
