# -*- coding: utf-8 -*-
"""
Verification & Regression Test Suite for Freeze Diagnosis and Config Preservation.
Tests:
1. Format-Preserving YAML Configuration Engine (Preserves comments, ordering, banner dividers)
2. In-Memory Config Modification round-trip to disk via BettingManager
3. Scraper DOM MutationObserver and DOM Watchdog salvage logic
4. Database connection resilience
"""

import os
import sys
import json
import time
import unittest
import tempfile
from collections import deque
from datetime import datetime

import config_manager
from betting_manager import BettingManager, safe_atomic_write
import db_manager


class TestFreezeAndConfigFixes(unittest.TestCase):

    def setUp(self):
        self.test_yaml_content = """# =============================================================================
#  ARMAGEDDON SUPREME TEST CONFIG
# =============================================================================

# ─── Scraper Settings ────────────────────────────────────────────────────────
data_dir: "test_data"
game_url: "https://ke.sportpesa.com/en/casino/aviator"
headless: true

# ─── Bot Capital Management ──────────────────────────────────────────────────
bot:
  auto_bet: true                      # Live wagering switch
  dry_run: false                      # Simulation mode flag
  min_stake: 1.0                      # Strict platform minimum floor
  daily_profit_target: 300.0          # Session take-profit target in KES

# ─── Primary Strategy ────────────────────────────────────────────────────────
strategy:
  T: 6                                # Cold streak threshold
  M: 8                                # Max Martingale depth
  profit_target: 500.0

# ─── Dual Panel Control ──────────────────────────────────────────────────────
control:
  panel1_enabled: true                # Master switch for Panel #1
  panel2_enabled: true                # Master switch for Panel #2
  sec_consecutive_hits_required: 1    # Secondary trigger hits
"""

    def test_config_preserves_comments_and_layout(self):
        """Verify that updating YAML values preserves comments, banners, and layout."""
        updates = {
            "bot": {"min_stake": 2.5, "dry_run": True, "daily_profit_target": 750.0},
            "strategy": {"T": 7, "M": 10},
            "control": {"panel1_enabled": False}
        }
        updated_yaml = config_manager.preserve_update_yaml(self.test_yaml_content, updates)
        
        # Verify updated values
        self.assertIn("min_stake: 2.5", updated_yaml)
        self.assertIn("dry_run: true", updated_yaml)
        self.assertIn("daily_profit_target: 750.0", updated_yaml)
        self.assertIn("T: 7", updated_yaml)
        self.assertIn("M: 10", updated_yaml)
        self.assertIn("panel1_enabled: false", updated_yaml)
        
        # Verify preserved comments and banners
        self.assertIn("# =============================================================================", updated_yaml)
        self.assertIn("#  ARMAGEDDON SUPREME TEST CONFIG", updated_yaml)
        self.assertIn("# ─── Scraper Settings ────────────────────────────────────────────────────────", updated_yaml)
        self.assertIn("# Strict platform minimum floor", updated_yaml)
        self.assertIn("# Session take-profit target in KES", updated_yaml)
        self.assertIn("# Cold streak threshold", updated_yaml)

    def test_betting_manager_save_config_preservation(self):
        """Verify that BettingManager.save_config_file does not strip comments or alter file layout."""
        with tempfile.NamedTemporaryFile("w", delete=False, suffix=".yaml", encoding="utf-8") as tf:
            tf.write(self.test_yaml_content)
            temp_cfg_path = tf.name

        try:
            bm = BettingManager(config={
                "bot": {"min_stake": 3.0, "dry_run": True, "daily_profit_target": 450.0},
                "strategy": {"T": 5, "M": 9, "profit_target": 100.0, "stop_loss": -200.0},
                "control": {"panel1_enabled": True, "panel2_enabled": False}
            })
            bm.config_file_path = temp_cfg_path
            bm.save_config_file()

            with open(temp_cfg_path, "r", encoding="utf-8") as f:
                saved_content = f.read()

            # Confirm comments are intact
            self.assertIn("#  ARMAGEDDON SUPREME TEST CONFIG", saved_content)
            self.assertIn("# Strict platform minimum floor", saved_content)
            self.assertIn("# Master switch for Panel #1", saved_content)
            self.assertIn("min_stake: 3.0", saved_content)
            self.assertIn("panel2_enabled: false", saved_content)
        finally:
            if os.path.exists(temp_cfg_path):
                os.remove(temp_cfg_path)

    def test_scraper_dom_observer_script_validity(self):
        """Verify the JavaScript MutationObserver string syntax and structure."""
        from scraper_rebuilt import JS_INJECT_MUTATION_OBSERVER
        self.assertIn("MutationObserver", JS_INJECT_MUTATION_OBSERVER)
        self.assertIn("window._crashObserverTarget", JS_INJECT_MUTATION_OBSERVER)
        self.assertIn("isConnected", JS_INJECT_MUTATION_OBSERVER)
        self.assertIn("subtree: true", JS_INJECT_MUTATION_OBSERVER)
        self.assertIn("childList: true", JS_INJECT_MUTATION_OBSERVER)
        self.assertIn("onDomCrashValueDetected", JS_INJECT_MUTATION_OBSERVER)

    def test_db_connection_resilience(self):
        """Verify that get_db_connection initializes and executes cleanly."""
        conn = db_manager.get_db_connection()
        self.assertIsNotNone(conn)
        cursor = conn.cursor()
        cursor.execute("SELECT 1;")
        res = cursor.fetchone()
        self.assertEqual(res[0], 1)


if __name__ == "__main__":
    unittest.main()
