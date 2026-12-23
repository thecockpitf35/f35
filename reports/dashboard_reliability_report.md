# Dashboard & Telemetry Reliability Hardening Report (`DASH-001`..`DASH-006`)

**Date:** 2026-12-23  
**Scope:** `chartpro995.py`, `dashboard_server.py`, `round_data_store.py`, `src/F35CockpitDashboard.tsx`, `test_dashboard_reliability.py`, `scripts/dashboard_soak_harness.py`  
**Preserved Boundaries:** `/config_enhanced.yaml` and `/research/phase1b/` were **not** modified. Existing chart/table contracts, auth guards, and unnamed default SSE event compatibility (`EventSource.onmessage`) were preserved.

---

## 1. Hardening Fixes Applied

| ID | File(s) | Hardening Change |
|---|---|---|
| **DASH-001** | `chartpro995.py` | Added thread-safe `_FeedHealthTracker` (`_feed_health`) tracking `last_success_ts`, `last_error_ts`, `last_error`, `consecutive_failures`, `total_failures`, `stale`, `stale_reason`, `feed_age_sec`, `feed_version`, `last_good_rows`, `using_last_good`. `refresh_data()` logs exceptions, updates failure/recovery state explicitly, and marks last-good snapshots stale. `update_status()` surfaces explicit `FEED ERR` / `STALE (<reason>)` badges and error text. |
| **DASH-002** | `chartpro995.py` | Added explicit caps (`MAX_LOADED_ROWS_CAP = MAX_ROWS_IN_MEMORY`, `MAX_RENDER_POINTS = 1800`, `MAX_INDICATOR_PERIOD = 500`, `MAX_CHART_PAYLOAD_BYTES_EST = 4_000_000`), clamping helpers (`_clamp_period`, `_clamp_points_limit`), and thread-safe `_CallbackTelemetry` (`_CALLBACK_TELEMETRY`) recording per-callback duration, max duration, input rows, rendered points, payload estimate, feed version, stale flag, and exceptions. `_update_chart_impl()` annotates stale data directly on the chart and records exceptions cleanly instead of silently failing. |
| **DASH-003** | `chartpro995.py` | Added bounded O(1) `_CoalescingScheduler` (`_SCHEDULERS`) storing only the newest requested feed version and executing at most one follow-up run after an in-flight execution finishes (no unbounded queue, no lost latest state). Wired into `update_chart`, `update_counters`, `update_stats_callback`, `update_binary_callback`, and `update_advisor_callback`. |
| **DASH-004** | `dashboard_server.py`, `src/F35CockpitDashboard.tsx` | Added monotonic global SSE `seq` (`id: <seq>`, `sse_seq`, `sse_event_id`, `sse_resync`) on unnamed default SSE messages so existing `EventSource.onmessage` clients stay compatible; enforced `Cache-Control: no-cache, no-transform`, `X-Accel-Buffering: no`, and `Connection: keep-alive` in both route response and `after_request`; added `try/finally` active-client tracking and `Last-Event-ID` resync; replaced the 2-second `<meta http-equiv="refresh" content="2">` fallback on `/` with an HTTP `503` static diagnostic page explaining missing `dist/`. Hardened `F35CockpitDashboard.tsx` with `cache_stale` surfacing, `!res.ok` disconnect handling, 5s `AbortController` fetch timeout, and `sse_seq` gap resync. |
| **DASH-005** | `dashboard_server.py` | Upgraded `build_state()` to single-flight execution via `threading.Condition`, bounded peer wait (`_STATE_BUILD_WAIT_TIMEOUT_SEC = 0.5s`), explicit stale/timeout tagging (`cache_stale`, `build_in_progress`, `stale_reason`), and `get_state_cache_metrics()` exposed on `/healthz` and `/api/debug`. |
| **DASH-006** | `chartpro995.py` | Gated dummy Dash/Plotly/pandas/NumPy shims behind explicit `--smoke` or `CHARTPRO_ALLOW_DUMMY_IMPORTS=1`. Normal startup fails fast naming exact missing packages and supported versions (`requirements.txt`). Exposed `render_stack`, `feed_health`, `callbacks`, and `schedulers` on `/healthz` (returns HTTP `503` if degraded/stubbed) and `/api/boot-status`. |

### Additional Real Defects Found & Fixed During Verification
1. **Self-deadlock in `dashboard_server.build_state()`:** Calling `_attach_cache_meta()` inside `with _STATE_CACHE_COND:` re-acquired non-reentrant `_STATE_CACHE_LOCK` and deadlocked on the first cache hit. Fixed by using `_meta_unlocked()` inside the condition lock.
2. **Partial-trailing-line data loss in `round_data_store.RoundDataStore._reset()`:** When a JSONL file ended mid-write (no trailing `\n`), `_reset()` set `_read_offset = size` past the incomplete fragment, permanently corrupting/dropping that round on completion. Fixed by rewinding `_read_offset` and `_start_count()` to the last complete newline boundary.

---

## 2. Offline Verification Results (Container — Pure Python 3.11 Stdlib)

- `python3 -m py_compile chartpro995.py dashboard_server.py round_data_store.py test_dashboard_reliability.py scripts/dashboard_soak_harness.py` -> **PASS (`PY_COMPILE_OK`)**
- Static guards (`"or True"` absent from `test_remediation_suite.py`, `F35_ALLOW_CONFIG_ERRORS` absent from `betting_manager.py`, no `<meta http-equiv="refresh"` in `dashboard_server.py`) -> **PASS (`STATIC_GUARDS_OK`)**
- `python3 test_dashboard_reliability.py` -> **7/7 PASS (0.470s)**
  - `test_dash001_feed_health_failure_stale_and_recovery` — ok
  - `test_dash002_bounds_and_callback_telemetry` — ok
  - `test_dash003_coalescing_scheduler_runs_single_followup_at_latest_version` — ok
  - `test_dash004_sse_headers_ids_resync_cleanup_and_diagnostic_root` — ok
  - `test_dash005_single_flight_no_stampede_and_timeout_stale` — ok
  - `test_dash006_startup_fails_fast_without_deps_and_flags_smoke_override` — ok
  - `test_round_data_store_fault_injection` — ok
- `python3 test_module_fusion_contract.py` -> **PASS**
- `python3 test_remediation_suite.py` -> **26/26 PASS (1.991s)**
- `python3 config_validator.py --config config_enhanced.yaml --strict` -> **PASS (`Valid: True`, 0 ERRORs, 2 WARNs)**
- **3-second offline baseline soak (`reports/soak_baseline.json`):**
  - `mode`: `offline_stdlib_baseline` (`short_offline_baseline` — **not** a 24h/72h Windows soak)
  - `duration_sec`: `3.06`, `clients`: `4`, `state_requests`: `574`, `store_ops`: `59`
  - `state_latency_ms`: p50 `0.401`, p95 `1.417`, p99 `2.327` (`slo_api_state_p95_under_250ms`: `true`)
  - `store_latency_ms`: p50 `0.658`, p95 `1.376`, p99 `1.704`
  - `cache_metrics`: `builds=4`, `cache_hits=570`, `single_flight_waits=1`, `single_flight_timeouts=0`, `errors=0`
  - `faults_injected`: `7`, `fault_recoveries`: `7`, `thread_delta`: `0`, `errors`: `0`

> **Honesty Note:** No live Windows browser session, scraper/manager runtime, real Dash/Plotly rendering, or 24h/72h soak was executed inside this container.

---

## 3. Open Cards

| ID | File/Symbol | Observed | Unknown | Risk | Safe Fail-Closed Default |
|---|---|---|---|---|---|
| **DASH-OC-001** | `dist/` (absent) | Workspace contains React source (`src/`) but no compiled `dist/index.html`. | Whether Windows deployment runs `npm run build` prior to starting `dashboard_server.py`. | Users hit diagnostic fallback page instead of SPA. | Return HTTP `503` static diagnostic page (no auto-refresh loop) until `dist/` is built. |
| **DASH-OC-002** | Runtime Python deps (`flask`, `yaml`, `dash`, `plotly`, `pandas`, `numpy`) | Absent in this Linux container; verified via stdlib AST + stubs + subprocess check. | Exact installed versions and Dash callback behavior under live Windows browser. | Version mismatches or Dash runtime callback schema issues could surface on Windows. | `chartpro995.py` fails fast on missing deps outside explicit `--smoke` / `CHARTPRO_ALLOW_DUMMY_IMPORTS=1`. |
| **DASH-OC-003** | Live Windows scraper/manager runtime | Not running in this container. | Live file locking (Windows share modes / antivirus scans) and real-time feed latency p95/p99. | Transient `PermissionError` or sharing violations on Windows JSONL/JSON replacement. | `_FeedHealthTracker` and `RoundDataStore` surface read errors explicitly while preserving last-good stale state. |
| **DASH-OC-004** | 24h / 72h Soak Validation | Only a 3.06s offline baseline ran here. | Long-horizon RSS growth, handle leaks, browser DOM bloat, and SSE reconnect stability. | Slow leaks may only manifest after hours/days. | Run `scripts/dashboard_soak_harness.py --url http://127.0.0.1:5000 --duration-sec 86400` (and `259200`) on Windows before live sign-off. |
| **DASH-OC-005** | `src/App.tsx` (`handleToggleDryRun`, lines 458–460; dual polling line 410) | `catch` block flips `dryRun` optimistically even when `/api/toggle_mode` fails; `App.tsx` also polls `/api/state` every 5s alongside `F35CockpitDashboard` SSE. | Whether backend toggle state is always intended to be authoritative. | Misleading UI mode indicator if toggle request fails; extra load on `/api/state`. | Keep unchanged until explicitly approved; document for next client hardening pass. |

---

## 4. 10-Point Dashboard Acceptance Checklist

| # | Criterion | Status | Evidence / Pending Action |
|---|---|---|---|
| 1 | No silent `refresh_data()` error swallowing; stale/error surfaced | **PASS (offline)** | `_FeedHealthTracker` + `update_status()` + `test_dash001` |
| 2 | Bounded chart rows, render points, indicator periods & callback telemetry | **PASS (offline)** | `_clamp_period`, `_clamp_points_limit`, `MAX_RENDER_POINTS=1800`, `_CALLBACK_TELEMETRY`, `test_dash002` |
| 3 | Coalescing refresh scheduler (no dropped latest update, O(1) memory) | **PASS (offline)** | `_CoalescingScheduler` + `test_dash003` (15 ticks -> 1 follow-up at v16) |
| 4 | SSE monotonic `id:`/`seq`, no-buffering headers, reconnect resync & cleanup | **PASS (offline)** | `dashboard_server.py` + `test_dash004` (`active_clients` returns to 0) |
| 5 | Fallback `/` diagnostic page without 2s meta-refresh loop | **PASS (offline)** | Returns HTTP `503` diagnostic HTML; verified by `STATIC_GUARDS_OK` & `test_dash004` |
| 6 | Single-flight `build_state()` with bounded wait & stale timeout reporting | **PASS (offline)** | `build_state()` deadlock fixed; `test_dash005` (10 threads -> 1 build) |
| 7 | Fail-fast dependency check & degraded `/healthz` reporting | **PASS (offline)** | Subprocess check confirms fail-fast & smoke override flag (`test_dash006`) |
| 8 | Partial/malformed/rotated JSONL fault tolerance without data loss | **PASS (offline)** | Fixed `RoundDataStore._reset()` newline rewind; `test_round_data_store_fault_injection` |
| 9 | Compiled `dist/` SPA verified in live Windows browser | **PENDING (Windows)** | Build `npm run build`, launch server, verify chart + SSE reconnect in browser (`DASH-OC-001`) |
| 10 | Live SLOs (`/api/state` p95 `<250ms`, live p95 `<2s`/p99 `<5s`, chart p95 `<1.5s`) & 24h/72h soak | **PENDING (Windows)** | Offline `/api/state` baseline p95=`1.417ms`; run full Windows live soak commands below (`DASH-OC-004`) |

---

## 5. Repeatable Windows Verification Commands

```powershell
# 1. Install dependencies & build frontend bundle
pip install -r requirements.txt
npm run build

# 2. Run offline unit & contract suite
python test_dashboard_reliability.py
python test_module_fusion_contract.py
python test_remediation_suite.py
python config_validator.py --config config_enhanced.yaml --strict

# 3. Verify normal fail-fast startup & health endpoints
python chartpro995.py
# In another terminal:
curl http://127.0.0.1:8051/healthz
curl http://127.0.0.1:5000/healthz

# 4. Run 24h / 72h live Windows soak against dashboard_server.py
python scripts/dashboard_soak_harness.py --url http://127.0.0.1:5000 --duration-sec 86400 --clients 6 --output reports/soak_24h.json
python scripts/dashboard_soak_harness.py --url http://127.0.0.1:5000 --duration-sec 259200 --clients 6 --output reports/soak_72h.json
```
