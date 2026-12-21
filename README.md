# TheCockpit_f35

Unified live telemetry cockpit, risk governor, and automated multi-panel strategy suite merging the React HUD (`src/`), Flask SSE observer server (`dashboard_server.py`), live Dash analytics terminals (`chartlivepro3.py`, `chartpro995.py`), and the Python execution engine (`scraper_rebuilt.py`, `betting_manager.py`, `capital_risk_authority.py`).

## Local Setup

Use Python 3.10+ and Node.js. From the repository folder:

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
python -m playwright install chromium
npm install
Copy-Item .env.example .env
npm run build
```

Edit the private `.env` for local paths and credentials. To read a data folder outside the repository, set `AVIATOR_JSONL_PATH` to its absolute `all_rounds.jsonl` path. The reader opens the file read-only. Do not commit `.env`, round data, decision snapshots, or runtime logs.

Start the local cockpit and analytics services with one supervisor:

```powershell
python cockpit_launcher.py --open
```

The scraper is opt-in and starts in the configured dry-run mode:

```powershell
python cockpit_launcher.py --with-scraper --open
```

### Local account security

Before the first launch, create the owner account from the project folder (the password is prompted securely):

```powershell
python security_manager.py create-user --username YOUR_NAME --role ceo
```

Starting or stopping services prompts for a Cockpit account. Start with `python cockpit_launcher.py --open`; stop from another project terminal with `python cockpit_launcher.py --stop`. See [SECURITY.md](SECURITY.md) for the CEO, supervisor, and telemetry-user access boundaries and Windows PC protection guidance.

The supervisor starts the Flask cockpit at `http://127.0.0.1:5000`, streak analytics at `http://127.0.0.1:8050`, and AGM analytics at `http://127.0.0.1:8051`. It writes separate logs under `logs/` and stops child processes on Ctrl+C. Use `--no-charts` to run only the cockpit server. If `dist/index.html` is absent, the launcher builds it; run `npm install` first.

The local APIs bind to `127.0.0.1` by default. Set `F35_DASH_HOST` only when you intentionally need another interface. Live mode requires `F35_ALLOW_LIVE_MODE=true` in the private `.env`; manual test-round ingestion requires `F35_ALLOW_TEST_ROUND_INGEST=true` and should be enabled only for local simulations.

## Data Quality and Replay

Run a streaming data-quality summary without loading the full JSONL into memory:

```powershell
python analyze_round_data_quality.py --input "C:\path\to\all_rounds.jsonl"
```

The default output is `analysis_report/round_data_quality.json`. It reports malformed rows, duplicate IDs, timestamp coverage/order, numeric type and sentinel anomalies, and multiplier ranges. It never changes the source file.

Decision records are written to the configured data directory as `decision_snapshots.jsonl` and `decision_traces.jsonl`. The trace records the observed-through round, causal recent outcomes, T/M and sequence state, selected opportunity/risk decisions, final action/reason, run mode, and a redacted-config hash for later replay audits.

For a causal, file-order check of candidate cold-streak entry settings (without changing live settings):

```powershell
python analyze_entry_signals.py --input "C:\path\to\all_rounds.jsonl" --output "analysis_report\entry_signal_candidates.json"
```

This reports one flat-stake recovery sequence per completed cold streak. It is diagnostic only; it does not model the Martingale ladder, bankroll limits, fees, or claim predictive value from a high recovery-within-M rate.

## Canonical Round History

The project reads and appends its canonical JSONL history at `round_data/all_rounds.jsonl`. The three supplied source files were merged in chronological timestamp order. Each valid event now has a unique sequential `round_number` for the SQLite importer, its original number in `source_round_number`, and a stable `round_event_id`. The original source files were not modified. Five malformed lines from the Downloads source are preserved in `round_data/round_data_rejected.jsonl`; see `round_data/round_data_merge_manifest.json` for counts and verification details. These local data files are excluded from Git.

Do not set `AVIATOR_JSONL_PATH` or `F35_ROUNDS_FILE` to one of the old Desktop/Downloads files. Leave them unset or point them to `round_data/all_rounds.jsonl` so the dashboard, importer, and scraper share the same history.
