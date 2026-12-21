#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Unit & Integration Tests for the Unified B2 + Workspace Merge:
1. betting_manager.publish_signal (Panel-1 BET preservation, tail_lock atomic write, UTC timestamp)
2. betting_manager Settlement Guard (sg_register_place / sg_validate_settle)
3. dashboard_server.build_state (tail_lock, hunter, fusion, intelligence, settlement_guard)
4. chartpro995 sliding-window index shift past MAX_ROWS_IN_MEMORY + tz normalization
"""

import json
import os
import tempfile
import unittest
from datetime import datetime
from unittest.mock import patch

import betting_manager
import dashboard_server
import chartpro995


class TestMergedCockpitAndGuards(unittest.TestCase):
    def test_publish_signal_tail_lock_and_utc(self):
        with tempfile.TemporaryDirectory() as tmp:
            sig_path = os.path.join(tmp, "signal_state.json")
            tl_path = os.path.join(tmp, "tail_lock_alert.json")
            with patch.object(betting_manager, "F35_SIGNAL_PATH", sig_path), \
                 patch.object(betting_manager, "TAIL_LOCK_ALERT_PATH", tl_path):
                betting_manager.publish_signal(
                    action="BET",
                    panel=1,
                    stake=8.0,
                    target=2.0,
                    step=3,
                    round_number=420,
                    hunter={"state": "ARMED", "tier": "B", "score": 0.84, "target": 12.0, "stake": 1.0},
                    tail_lock={"active": True, "min_p_tail": 0.91},
                    fusion={"fusion_score": 0.72, "p_hat": 0.51},
                )
                betting_manager.publish_signal(
                    action="STANDBY",
                    panel=2,
                    stake=1.0,
                    target=2.0,
                    step=0,
                    round_number=420,
                )
                with open(sig_path, "r", encoding="utf-8") as f:
                    sig = json.load(f)
                self.assertEqual(sig["action"], "BET")
                self.assertEqual(sig["panel"], 1)
                self.assertEqual(sig["stake"], 8.0)
                self.assertIn("+00:00", sig["timestamp"])
                self.assertTrue(sig["tail_lock"]["active"])
                self.assertEqual(sig["fusion"]["fusion_score"], 0.72)
                self.assertTrue(os.path.isfile(tl_path))

    def test_settlement_guard_register_and_validate(self):
        bm = betting_manager.BettingManager(config={
            "bot": {"dry_run": True, "dry_run_balance": 2500.0, "min_stake": 1.0, "enable_health_server": False},
            "strategy": {"T": 6, "M": 10},
        })
        bm.sg_register_place(panel="P1", stake=4.0, round_no=500)
        res_ok = bm.sg_validate_settle(panel="P1", settle_stake=4.0, won=True, crash_val=2.40, round_no=500)
        self.assertTrue(res_ok["ok"])
        self.assertEqual(float(res_ok["accounting_stake"]), 4.0)

        # Mismatched settle stake should prefer place stake and flag identity fail
        bm.sg_register_place(panel="P1", stake=4.0, round_no=501)
        res_mismatch = bm.sg_validate_settle(panel="P1", settle_stake=8.0, won=True, crash_val=2.40, round_no=501)
        self.assertEqual(float(res_mismatch["accounting_stake"]), 4.0)
        self.assertTrue(any("STAKE_IDENTITY_FAIL" in f for f in res_mismatch["flags"]))

    def test_dashboard_server_build_state_exposes_all_merged_fields(self):
        with tempfile.TemporaryDirectory() as tmp:
            status_path = os.path.join(tmp, "betting_status.json")
            signal_path = os.path.join(tmp, "signal_state.json")
            rounds_dir = os.path.join(tmp, "round_data")
            os.makedirs(rounds_dir, exist_ok=True)
            rounds_path = os.path.join(rounds_dir, "all_rounds.jsonl")

            with open(status_path, "w", encoding="utf-8") as f:
                json.dump({
                    "dry_run": True,
                    "dry_run_balance": 2650.0,
                    "real_balance": 0.0,
                    "auto_bet_enabled": True,
                    "last_signal": "BET",
                    "last_stake": 4.0,
                    "last_reason": "Cold trigger",
                    "last_updated": datetime.utcnow().isoformat() + "+00:00",
                    "strategy": {"current_streak": 6, "base_T": 6, "base_M": 10, "martingale_step": 1, "profit": 150.0},
                    "fusion": {"fusion_score": 0.68, "p_hat": 0.50},
                    "intelligence": {"spell_sigma": 0.14},
                    "settlement_guard": {"frozen": False, "pending": 0},
                }, f)

            with open(signal_path, "w", encoding="utf-8") as f:
                json.dump({
                    "action": "BET",
                    "panel": 1,
                    "stake": 4.0,
                    "target": 2.0,
                    "round_number": 901,
                    "timestamp": datetime.utcnow().isoformat() + "+00:00",
                    "hunter": {"state": "CANDIDATE", "tier": "A", "score": 0.61, "target": 10.0, "stake": 1.0},
                    "tail_lock": {"active": True, "min_p_tail": 0.88},
                }, f)

            with open(rounds_path, "w", encoding="utf-8") as f:
                f.write(json.dumps({"round_number": 901, "timestamp": "2026-12-12T00:00:00+00:00", "crash_multiplier": 3.45}) + "\n")

            with patch.dict(os.environ, {
                "F35_STATUS_FILE": status_path,
                "F35_SIGNAL_FILE": signal_path,
                "F35_ROUNDS_FILE": rounds_path,
            }):
                st = dashboard_server.build_state()

            self.assertTrue(st["ok"])
            self.assertEqual(st["data_source"], "live")
            self.assertTrue(st["tail_lock"]["active"])
            self.assertEqual(st["hunter"]["state"], "CANDIDATE")
            self.assertEqual(st["fusion"]["fusion_score"], 0.68)
            self.assertEqual(st["intelligence"]["spell_sigma"], 0.14)
            self.assertIn("frozen", st["settlement_guard"])
            self.assertEqual(st["last_round"]["round_number"], 901)
            self.assertEqual(st["total_rounds"], 1)

    def test_chartpro995_sliding_window_and_live_fixes(self):
        # Verify critical bug fixes in chartpro995 source and runtime behavior
        with open("chartpro995.py", "r", encoding="utf-8") as f:
            src = f.read()
        self.assertNotIn('weight="bold"', src)
        self.assertIn('os.environ.get("CHARTPRO_PORT", "8051")', src)
        self.assertIn("_total_ingested", src)
        self.assertIn("trimmed = len(_state[\"df\"]) - MAX_ROWS_IN_MEMORY", src)

        has_real_pandas = hasattr(chartpro995.pd, "DataFrame") and hasattr(chartpro995.pd.DataFrame(), "empty")
        if not has_real_pandas:
            # Still verify incremental line reader works cleanly without pandas
            with tempfile.TemporaryDirectory() as tmp:
                jsonl_path = os.path.join(tmp, "all_rounds.jsonl")
                with open(jsonl_path, "w", encoding="utf-8") as f:
                    f.write(json.dumps({"timestamp": "2026-12-12T00:00:00Z", "crash_multiplier": 2.5}) + "\n")
                lines, pos = chartpro995._read_new_lines(jsonl_path, 0)
                self.assertEqual(len(lines), 1)
                self.assertGreater(pos, 0)
            return

        with tempfile.TemporaryDirectory() as tmp:
            jsonl_path = os.path.join(tmp, "all_rounds.jsonl")
            with open(jsonl_path, "w", encoding="utf-8") as f:
                for i in range(15):
                    ts = f"2026-12-12T00:00:{i:02d}" + ("Z" if i % 2 == 0 else "")
                    f.write(json.dumps({"timestamp": ts, "crash_multiplier": 1.5 + (i % 4)}) + "\n")

            orig_jsonl = chartpro995.JSONL_PATH
            orig_max = chartpro995.MAX_ROWS_IN_MEMORY
            orig_state = dict(chartpro995._state)
            try:
                chartpro995.JSONL_PATH = jsonl_path
                chartpro995.MAX_ROWS_IN_MEMORY = 10
                chartpro995._state.update({
                    "df": chartpro995.pd.DataFrame(columns=["timestamp", "crash", "total_bets", "players", "session_id"]),
                    "file_pos": 0,
                    "last_size": -1,
                    "last_mtime": 0.0,
                    "last_checked_time": 0.0,
                    "_processed_len": 0,
                    "_csv_processed_len": 0,
                    "_session_anchor": 0,
                    "_total_ingested": 0,
                })
                df1 = chartpro995.refresh_data()
                self.assertEqual(len(df1), 10)
                self.assertEqual(chartpro995._state["_total_ingested"], 15)
                chartpro995._state["_processed_len"] = 10
                chartpro995._state["_csv_processed_len"] = 10
                chartpro995._state["last_checked_time"] = 0.0
                with open(jsonl_path, "a", encoding="utf-8") as f:
                    for j in range(15, 18):
                        f.write(json.dumps({"timestamp": f"2026-12-12T00:00:{j:02d}+00:00", "crash_multiplier": 2.5}) + "\n")
                df2 = chartpro995.refresh_data()
                self.assertEqual(len(df2), 10)
                self.assertEqual(chartpro995._state["_total_ingested"], 18)
                self.assertEqual(chartpro995._state["_processed_len"], 7)
                self.assertEqual(len(df2.iloc[chartpro995._state["_processed_len"]:]), 3)
            finally:
                chartpro995.JSONL_PATH = orig_jsonl
                chartpro995.MAX_ROWS_IN_MEMORY = orig_max
                chartpro995._state.update(orig_state)

    def test_telegram_token_sanitization_and_yaml_cleanliness(self):
        self.assertEqual(betting_manager._sanitize_telegram_token('\\"\\"'), "")
        self.assertEqual(betting_manager._sanitize_telegram_token("dummy"), "")
        self.assertEqual(betting_manager._sanitize_telegram_token("123456:bad"), "")
        valid = "123456789:AAH_abcdefghijklmnopqrstuvwxyz123"
        self.assertEqual(betting_manager._sanitize_telegram_token(f' "{valid}" '), valid)
        with open("config_enhanced.yaml", "r", encoding="utf-8") as f:
            raw_yaml = f.read()
        self.assertNotIn('\\"\\"', raw_yaml)


if __name__ == "__main__":
    unittest.main()
