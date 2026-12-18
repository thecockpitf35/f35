# THE COCKPIT Armageddon v15.3 — Authorized Transfer & Desktop Setup Guide

## 1. Recommended Installation Architecture
- **Program Binaries (Read-Only):** `%LOCALAPPDATA%\Programs\TheCockpit\`
- **Live Data, Logs & Persistent Browser Profile (User-Writable, Outside OneDrive):** `%LOCALAPPDATA%\TheCockpit\`
  - `round_data\all_rounds.jsonl` (hot tail kept fast; overflow compressed to `archive\`)
  - `browser_profile\` (preserves site cookies/auto-login while startup automatically prunes heavy `Cache/` & `GPUCache/`)
  - `vault\` (DPAPI-encrypted site credentials + PBKDF2-salted Operator Login & Admin Master Key hash)

## 2. First-Run Setup After Download or Transfer Disk Copy
From the app directory inside PowerShell:

```powershell
# 1. Initialize Operator Login, Admin Master Key & DPAPI Credential Vault
python cockpit_launcher.py --setup

# 2. Launch unified desktop window (ChartPro + NetworkGuardian + optional scraper/dashboard_server)
python cockpit_launcher.py --scraper ..\scraper.py --dashboard-server ..\dashboard_server.py
```

## 3. Building the Standalone Windows Desktop Executable & Installer
```powershell
pip install pyinstaller pillow pywebview psutil
python build_desktop_app.py
# Compile cockpit_setup.iss with Inno Setup 6 to generate TheCockpit_Armageddon_v15.3_Setup.exe
```

## 4. Intelligent Network Guardian (`network_guardian.py`)
Four real-time sensors run continuously on a 1s cadence and gate live execution inside `chartpro995.py`:
1. **Target Host TCP/TLS RTT & P95 Jitter** (actual game host + `1.1.1.1` backup probe)
2. **Playwright WS Frame Age & DOM Button Readiness**
3. **FeedReliabilityEngine Staleness / Gap Continuity**
4. **Windows NIC Link & Wi-Fi Signal Strength (%)**

When instability trips (`NET_CAUTIOUS` or `NET_LOCKOUT`), **new live bets are automatically held** (`Shadow-Only` continues recording cleanly) until **20s clean link stability + 2 verified live rounds** complete.
