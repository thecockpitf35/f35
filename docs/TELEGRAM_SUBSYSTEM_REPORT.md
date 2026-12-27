# Telegram Subsystem Integration, Defect Closure & Operational Readiness Report

**Project:** THE COCKPIT — F-35 Aviator Automation System  
**Repository:** `https://github.com/thecockpitf35/f35`  
**Scope:** Telegram subsystem only (`telegram_pipeline.py`, `betting_manager.py`, `f35_telegram_broadcaster.py`, `test_telegram_pipeline.py`, `test_telegram_health.py`, `.github/workflows/ci.yml`).  
**Protected files untouched:** `config_enhanced.yaml`, `research/phase1b/`.  
**Repository & CI status:** The Telegram hardening changes are reconciled in commit `10e380f541966b9dc4b6a004c6fe4bfa6664571c`, pushed to `main`, and verified green in GitHub Actions [Run #13](https://github.com/thecockpitf35/f35/actions/runs/52073273446). (This documentation reconciliation update itself was authored in the `/app/applet` workspace container, which has no `.git` directory; commit and push this follow-up diff from the synced Windows checkout.)

---

## 1. Defect Closure Register

| ID | Severity | Defect | Root Cause | Closure & Verification | Status |
|---|---|---|---|---|---|
| TG-01 | **P0** | Primary admin auth fail-open | Empty/malformed `admin_user_ids` allowed commands through | Added `_resolve_primary_admin_ids()` (rejects empty, malformed, `bool`, `0`, non-numeric); `run_telegram_bot()` enforces `is_admin = bool(admin_ids) and (...)` and logs unauthorized attempts to journal | **CLOSED** (`test_telegram_health`) |
| TG-02 | **P0** | Secondary observer auto-registration bypass | Default `open_registration` and `or not chat_id` registered unknown users | Defaulted `open_registration` to `False` across all call sites (`run_telegram_bot`, `run_secondary_telegram_bot`, `/subscribers`); removed `or not chat_id` bypass; empty `sender_id`/`from_id` never match | **CLOSED** (`test_telegram_health`) |
| TG-03 | **P1** | Secondary bot delivery coupled to primary bot | `send_telegram_alert()` checked primary `enabled` and `get_primary_telegram_credentials()` fell back to secondary bot token/chat ID | Removed cross-bot fallback in `get_primary_telegram_credentials()`; `send_telegram_alert(custom_token=...)` resolves bot enablement and fallback `chat_id` independently per bot across all 6 combinations | **CLOSED** (`TestIndependentBotMatrix` 6/6) |
| TG-04 | **P1** | Missing durable command receipt/recovery & polling offset persistence | In-memory dedup only; restarts could lose offsets or replay in-flight commands | Added `TelegramCommandJournal` (SHA-256[:12] bot key only, atomic tmp+`fsync`+`os.replace`, permanent dedup, `EXECUTING -> AMBIGUOUS_RESTART` on reload, per-bot offsets, fail-closed on persist failure) and monotonic `last_processed_update_id` | **CLOSED** (`TestTelegramCommandJournal` 6/6) |
| TG-05 | **P1** | F-35 integrated broadcaster ignored API `ok` and lacked retry/dedup/redaction | Fire-and-forget dispatch logged delivery without verifying `resp["ok"]` | Hardened `betting_manager._dispatch_f35_broadcast()`: verifies `resp.get("ok") is True`, tracks per-channel stats, deduplicates `(channel_id, round_no, action, int(stake))` for 300s, handles HTTP 429 `retry_after` and transient/5xx backoff (max 3 attempts), never retries permanent 400/401/403/404, redacts tokens | **CLOSED** (`TestF35IntegratedBroadcaster`) |
| TG-06 | **P1** | Standalone `f35_telegram_broadcaster.py` timestamp, delayed queue, retry, health, and 401/403 fallback defects | Naive vs aware timestamp mismatch, dropped rate-limited delayed items, plain-text retry on non-400 errors, health bound to `0.0.0.0` | Added UTC-safe `_parse_signal_age_seconds()` (fail-closed on invalid timestamps), retained rate-limited delayed items, requeued failed delayed items to `retry_queue`, restricted plain-text retry to HTTP 400 Markdown parse errors, added 300s dedup, redacted tokens, bound health server to `127.0.0.1` with real status | **CLOSED** (`TestStandaloneBroadcasterFixes`) |
| TG-07 | **P2** | Coarse health reporting & incomplete shutdown awaiting | Process liveness alone implied healthy; cancelled tasks not awaited | Added `get_telegram_health_status()` distinguishing `DISABLED` / `MISCONFIGURED` / `MISCONFIGURED_NO_ADMIN` / `DEGRADED` / `STARTING` / `STOPPED` / `OPERATIONAL`, exposed in `get_health_status_data()`, tracked restart counters in `ensure_telegram_bots_running()`, awaited cancelled tasks in `stop()` | **CLOSED** (`TestTelegramHealthStatesAndLifecycle`) |
| TG-08 | **P2** | Telegram tests missing from CI workflow | `.github/workflows/ci.yml` did not run Telegram and P0 suites | Added `test_telegram_pipeline`, `test_telegram_health`, and `test_p0_upgrade_roadmap` steps to `.github/workflows/ci.yml` | **CLOSED** (verified green in [CI Run #13](https://github.com/thecockpitf35/f35/actions/runs/52073273446) on `10e380f541966b9dc4b6a004c6fe4bfa6664571c`) |

---

## 2. Architecture Reconciliation & Ownership

The repository maintains three distinct Telegram responsibilities with clear non-overlapping ownership:

1. **Primary Admin Bot (`betting_manager.run_telegram_bot`)** — Remote control, safety halts, Turbo lane commands, Governor queries, and operational alerts. Driven through `TelegramCommandPipeline` and `TelegramOutboundDispatcher`.
2. **Secondary Observer Bot (`betting_manager.run_secondary_telegram_bot`)** — Isolated read-only telemetry bot with strict command allowlist (`process_telegram_command(..., is_secondary=True)`), closed registration by default, and independent credentials/enablement.
3. **F-35 Channel Broadcaster**
   - **Canonical integrated owner:** `betting_manager._dispatch_f35_broadcast()` registered via `publish_signal()` hook.
   - **Optional standalone fallback:** `f35_telegram_broadcaster.py` (not auto-started by `cockpit_launcher.py`; must **never** run concurrently with the integrated hook to avoid duplicate channel posts).

Startup path verified: `scraper_rebuilt.py` calls `self.betting_manager.ensure_telegram_bots_running()` on the active event loop (lines 1346 and 2785), in addition to lazy initialization when `BettingManager` runs inside an existing loop.

---

## 3. Command Lifecycle & Crash Recovery

Every incoming command progresses through explicit durable states in `p0_state/telegram_command_journal.json` (keyed by `<sha256[:12]>:<update_id>` — **raw bot tokens are never written to disk**):

```
RECEIVED -> AUTHORIZED / REJECTED
        -> QUEUED -> EXECUTING -> COMPLETED | FAILED | REJECTED
                              \-> (process restart) -> AMBIGUOUS_RESTART (never replayed)
```

- **Priority lanes:** `CRITICAL_SAFETY` (0) → `TURBO_PRIORITY` (1) → `CONTROL` (2) → `READ_ONLY` (3).
- **Preemption & reconciliation:** Deduplicates `update_id`s across restarts, enforces per-class TTLs (`turbo_action=20s`, `risk_exposure=30s`, `safety_halt=900s`), lets safety halts veto/abort queued risk-increasing commands, supersedes duplicate parameter writes, blocks ambiguous relative toggles in bursts, and coalesces duplicate read-only commands.
- **Persistence failure:** Atomic temp-file + `os.fsync()` + `os.replace()` under `RLock`. Save failures raise `RuntimeError` and refuse execution rather than running untracked.
- **Monotonic progress tracking:** `last_processed_update_id` uses `max()` so slower lanes completing after a preempting safety command cannot regress the reported cursor.
- **Polling offsets:** Per-bot offsets are stored and reloaded independently on startup; unfinished (`RECEIVED`/`AUTHORIZED`/`QUEUED`) and `AMBIGUOUS_RESTART` items are logged without blind replay.

---

## 4. Permission Matrix

| Actor / Channel | Config Source | Default Access | Admin Commands (`/stop`, `/run`, `/dryrun`, `/turbo_on`, `/set_*`, `/bypass`, `/master_reset`) | Read-Only Commands (`/status`, `/stats`, `/help`, etc.) |
|---|---|---|---|---|
| Primary Admin (valid `admin_user_ids` / `chat_id`) | `telegram.admin_user_ids` / `TELEGRAM_CHAT_ID` | Allowed only when non-empty & valid | **Allowed** | **Allowed** |
| Primary Unknown / Empty `admin_user_ids` | — | **Denied (fail-closed)** | **Denied** (journaled `REJECTED`) | **Denied** (journaled `REJECTED`) |
| Secondary Known Subscriber | `secondary_telegram.allowed_chat_ids` / persisted subscribers | Allowlisted only | **Denied** (`Access Denied` in `process_telegram_command`) | **Allowed** if in `allowed_commands` |
| Secondary Unknown User (`open_registration: false`) | Default `false` | **Denied (even if `chat_id` empty)** | **Denied** | **Denied** (journaled `closed_registration_denied`) |
| Secondary Unknown User (`open_registration: true`) | Explicit opt-in only | Auto-registered observer | **Denied** | **Allowed** if in `allowed_commands` |

---

## 5. Delivery Reliability

- **Outbound Dispatcher (`TelegramOutboundDispatcher`):** 4-tier priority queue (`EXPRESS`, `HIGH`, `NORMAL`, `LOW`), sheds `LOW -> NORMAL` under saturation (never drops `EXPRESS`), short-window dedup for `NORMAL`/`LOW` only, non-blocking per-token HTTP 429 `retry_after` cooldown and requeue, token redaction in `last_error`.
- **Direct Alert Path (`send_telegram_alert`):** Checks bot enablement independently when `custom_token` is supplied, routes omitted `target_chat_id` to the secondary `chat_id` when `custom_token` matches the secondary bot, increments `failed_delivery_count`, and records `primary_last_delivery_ts` / `secondary_last_delivery_ts`.
- **Integrated F-35 Broadcaster (`_dispatch_f35_broadcast`):** Verifies `resp["ok"] is True`, per-channel telemetry (`attempted`, `delivered`, `failed`, `rate_limited_429`, `last_delivery_ts`, `last_error`), 300s dedup window, bounded 3-attempt retries on HTTP 429 and transient/5xx errors, no retry on 400/401/403/404, token redaction.
- **Standalone Fallback (`f35_telegram_broadcaster.py`):** UTC-aware staleness check (15s), delayed queue retention under rate limiting, failed delayed send requeue into bounded `retry_queue` (maxlen 200, max 3 attempts), 300s dedup, HTTP 400-only plain-text fallback, localhost-only health endpoint (`127.0.0.1:5001`).

---

## 6. Startup, Supervision & Shutdown

- Calling `ensure_telegram_bots_running()` without a running event loop is a safe no-op.
- Active loop spawns/verifies `telegram_bot_task`, `secondary_telegram_bot_task` (only when distinct token), `telegram_hourly_task`, `daily_summary_task`, `auto_backtest_task`, command pipeline, and outbound dispatcher.
- Exited non-cancelled bot tasks increment `primary_restarts` / `secondary_restarts` and update `recovery_state`.
- `stop()` awaits cancelled background tasks before shutting down health server, command pipeline, and outbound dispatcher.
- `get_telegram_health_status()` is surfaced inside `get_health_status_data()` under `"telegram_health"`.

---

## 7. Automated Test Results (Executed in This Environment)

1. **Syntax compilation (`python3 -m py_compile`):** `telegram_pipeline.py`, `f35_telegram_broadcaster.py`, `betting_manager.py`, `test_telegram_pipeline.py`, `test_telegram_health.py` → **exit 0**.
2. **Full runnable unit test suite (`python3 -m unittest ... -q`):**
   - `test_telegram_pipeline`: **18/18 OK**
   - `test_telegram_health`: **34/34 OK**
   - Combined suite (`test_telegram_pipeline`, `test_telegram_health`, `test_p0_upgrade_roadmap`, `test_step6_injector_intelligence`, `test_ma_wave_study`, `test_remediation_suite`, `test_module_fusion_contract`): **Ran 136 tests in 16.684s — OK**.
3. **Config validator (`python3 config_validator.py --strict`):** `Config: config_enhanced.yaml | Hash: a95783a1e8023834 | Valid: True` (2 pre-existing warnings: `CFG-UNIT-001`, `CFG-SIZE-002`).
4. **Deterministic 12-Step Dry-Run Telegram Communication Lifecycle (mocked API, zero live credentials):**
   - Health transition: `DEGRADED -> OPERATIONAL`
   - Admin `/status` executed & ACKed: `True`
   - Unauthorized primary `/stop` denied & journaled `REJECTED`: `True`
   - Unknown secondary `/status` denied (`open_registration: false`): `True`
   - Authorized secondary `/stop` blocked by allowlist: `True`
   - Burst preemption order before gate release: `["/status", "/stop"]` (`/run` aborted: `True`)
   - F-35 broadcast: `delivered=2`, `failed=1` (403), `rate_limited_429=1`, `retried=1`, `deduped=1`, `secret_redacted=True`
   - Primary `last_delivery_ts` updated: `True`
   - Crash/restart recovery: `AMBIGUOUS_RESTART=[15]`, `unfinished=[16]`, `replayed=0`, `dup_rejected=1`, `offset_primary=17`, `offset_secondary=21`
   - Raw tokens persisted in journal: `False`
   - Outbound dispatcher stats: `enqueued=5, sent=5, dropped_saturation=0, deduped=0, errors=0, rate_limited_429=0, express_sent=1`

---

## 8. CI Workflow Update

Updated `/.github/workflows/ci.yml` to run:
- `test_telegram_pipeline`
- `test_telegram_health`
- `test_p0_upgrade_roadmap`

> **Verified status:** Pushed to `main` in commit `10e380f541966b9dc4b6a004c6fe4bfa6664571c` and verified green in GitHub Actions [Run #13](https://github.com/thecockpitf35/f35/actions/runs/52073273446). *(Historical note: initial implementation runs were executed in an isolated container without `.git` before the changes were pushed and CI-verified on GitHub.)*

---

## 9. Environment & Configuration Instructions (No Secrets)

Set credentials exclusively via environment variables / local `.env` (never commit tokens):

- **Primary Admin Bot:** `TELEGRAM_ENABLED=true`, `TELEGRAM_BOT_TOKEN=<token>`, `TELEGRAM_CHAT_ID=<admin_chat_id>`, and configure `telegram.admin_user_ids` in local config/env.
- **Secondary Observer Bot (optional, disabled by default):** `SECONDARY_TELEGRAM_ENABLED=false` (set `true` only with a distinct `SECONDARY_TELEGRAM_BOT_TOKEN` and `SECONDARY_TELEGRAM_CHAT_ID`; keep `open_registration: false`).
- **F-35 Channel Broadcaster (optional):** Use integrated `betting_manager._dispatch_f35_broadcast()` via `f35_cockpit_broadcast` config (`F35_BROADCAST_BOT_TOKEN`, `F35_BROADCAST_CHANNEL_ID`). Do **not** run `f35_telegram_broadcaster.py` concurrently with the integrated hook.

---

## 10. Dry-Run Operating Instructions (Windows PowerShell)

```powershell
# 1. Verify syntax, validator, and all Telegram + P0 tests locally
python -m py_compile telegram_pipeline.py f35_telegram_broadcaster.py betting_manager.py test_telegram_pipeline.py test_telegram_health.py
python config_validator.py --strict
python -m unittest test_telegram_pipeline test_telegram_health test_p0_upgrade_roadmap -v

# 2. Check Telegram health while running in dry-run mode
# Inspect "telegram_health" in GET http://127.0.0.1:<health_port>/health
```

---

## 11. Remaining Operational Limitations

1. **No live Telegram API validation yet:** Automated tests and the 12-step lifecycle simulation used mocked Telegram API responses; real BotFather auth, Windows SSL/truststore behavior, webhook clearing (`409 Conflict`), and live channel formatting still require one controlled live test-bot dry-run verification.
2. **Optional runtime deps in container:** `flask` / Playwright / full browser runtime were not exercised in the container (see GitHub Actions [Run #13](https://github.com/thecockpitf35/f35/actions/runs/52073273446) for the pushed CI run, and run local Windows `.venv` smoke checks during live dry-run launch).
3. **Standalone broadcaster token fallback:** `f35_telegram_broadcaster.py` retains a fallback from `f35_cockpit_broadcast.bot_token` to secondary/primary tokens only when invoked standalone; supply a dedicated `F35_BROADCAST_BOT_TOKEN` if running the optional fallback daemon.
4. **Journal compaction:** `TelegramCommandJournal` keeps the newest `max_entries=2000` records; very high-volume multi-day bursts beyond 2,000 updates rely on polling offset progression (`offsets`) once older entries rotate out.

---

## 12. Completed vs. Outstanding Verification Checklist

### Completed
- [x] P0/P1/P2 Telegram hardening changes integrated in `telegram_pipeline.py`, `betting_manager.py`, `f35_telegram_broadcaster.py`, `test_telegram_pipeline.py`, `test_telegram_health.py`, and `.github/workflows/ci.yml`.
- [x] Reconciled commit `10e380f541966b9dc4b6a004c6fe4bfa6664571c` pushed to `main`.
- [x] GitHub Actions [Run #13](https://github.com/thecockpitf35/f35/actions/runs/52073273446) passed green.
- [x] `config_enhanced.yaml` and `research/phase1b/` remain unmodified.

### Genuinely Outstanding
- [ ] Run one controlled live test-bot dry-run verification (BotFather token, `/status`, unauthorized denial, `/stop`, and one test channel broadcast delivery).
- [ ] Push the follow-up secondary-panel dry-run rejection fix and reconciled docs from the synced Windows checkout (since `/app/applet` has no `.git` directory).
