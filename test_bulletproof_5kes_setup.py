import unittest
import math
from chartpro995 import AGMEngine
from analyze_data import DualPanelBacktestEngine, load_yaml_config, fetch_all_historical_data
from betting_manager import BettingManager

class TestBulletproof5KESSetup(unittest.TestCase):
    def setUp(self):
        self.engine = AGMEngine(
            base_unit=5.0,
            base_T=6,
            base_M=11,
            min_stake=1.0,
            profit_target=500.0,
            stop_loss=-2500.0
        )
        self.engine.bare_min_balance = 500.0
        self.engine.base_capital_unit = 2148.0
        self.engine.stake_scaling_enabled = True
        self.engine.max_start_stake_cap = 50.0
        self.engine.max_scaled_stake = 50.0
        self.engine.sec_reserve_rounds = 10
        self.engine.sec_reserve_unit = 50.0
        self.engine.current_balance = 10740.0

    def test_solvency_audit_bulletproof_tier(self):
        """Verify that 10,740 KES with 5 KES stake achieves Bulletproof Tier (17 rounds cold streak survival)."""
        audit = self.engine.compute_capital_survival_audit(10740.0, 5.0)
        self.assertEqual(audit["base_stake"], 5.0)
        self.assertEqual(audit["entry_T"], 6)
        self.assertEqual(audit["configured_M"], 11)
        self.assertGreaterEqual(audit["max_survivable_m"], 11)
        self.assertGreaterEqual(audit["max_survivable_cold_streak"], 17)
        self.assertGreaterEqual(audit["safety_margin_rounds"], 2)
        self.assertIn("BULLETPROOF", audit["solvency_tier"])
        self.assertEqual(audit["risk_level"], "MINIMAL")
        self.assertTrue(audit["is_optimal"])

    def test_solvency_audit_standard_safety_tier(self):
        """Verify that 2,810 KES with 5 KES stake achieves High Safety Tier (15 rounds cold streak survival)."""
        audit = self.engine.compute_capital_survival_audit(2810.0, 5.0)
        self.assertGreaterEqual(audit["max_survivable_m"], 9)
        self.assertGreaterEqual(audit["max_survivable_cold_streak"], 15)
        self.assertGreaterEqual(audit["safety_margin_rounds"], 0)
        self.assertIn("HIGH SAFETY", audit["solvency_tier"])
        self.assertTrue(audit["is_optimal"])

    def test_ratio_stake_scaling_without_risk_escalation(self):
        """Verify that as balance grows, stake scales proportionally while maintaining identical safety ratio."""
        # 1. Base test: 10,740 KES balance -> 5 KES start stake
        start_stake1, eff_m1, _ = self.engine.compute_intelligent_martingale_parameters(balance=10740.0)
        self.assertEqual(start_stake1, 5.0)
        self.assertGreaterEqual(eff_m1, 6)

        # 2. Doubled balance test: 21,480 KES balance -> 10 KES start stake
        start_stake2, eff_m2, _ = self.engine.compute_intelligent_martingale_parameters(balance=21480.0)
        self.assertEqual(start_stake2, 10.0)

        # 3. Verify solvency audit under doubled balance and doubled stake still maintains 17 rounds coverage
        audit_doubled = self.engine.compute_capital_survival_audit(21480.0, start_stake2)
        self.assertGreaterEqual(audit_doubled["max_survivable_cold_streak"], 17)
        self.assertIn("BULLETPROOF", audit_doubled["solvency_tier"])

    def test_capital_survival_report_generation(self):
        """Verify that the Telegram /solvency report formats correctly without crashing."""
        manager = BettingManager()
        manager.dry_run = True
        manager.dry_run_balance = 10740.0
        manager.engine = self.engine
        
        report = manager.get_capital_survival_report_markdown()
        self.assertIn("CAPITAL SOLVENCY & COLD STREAK SURVIVAL AUDIT", report)
        self.assertIn("BULLETPROOF", report)
        self.assertIn("10740.00 KES", report)
        self.assertIn("5.00 KES", report)
        self.assertIn("17 consecutive rounds", report)

    def test_backtest_simulation_5kes_setup(self):
        """Run a backtest simulation on historical rounds with 5 KES starting stake & 10,740 KES bankroll."""
        cfg = load_yaml_config("config_enhanced.yaml")
        cfg["bot"]["start_bet_amount"] = 5.0
        cfg["bot"]["base_capital_unit"] = 2148.0
        cfg["strategy"]["base_stake"] = 5.0
        cfg["strategy"]["T"] = 6
        cfg["strategy"]["M"] = 11
        cfg["control"]["profit_retain_fraction"] = 0.50
        cfg["control"]["auto_roll_forward"] = True
        cfg["chaos"]["soft_double_enabled"] = True
        cfg["chaos"]["soft_double_min_step"] = 4
        cfg["chaos"]["soft_double_multiplier"] = 0.70

        # Load round data
        records_raw, _, _, _, _, _ = fetch_all_historical_data()
        crashes = [r["crash_multiplier"] for r in records_raw if "crash_multiplier" in r]
        
        # Test simulation on crash sample + repeated sequence to verify zero-bust and stability
        test_crashes = crashes * 10 if len(crashes) > 0 else [1.5, 2.2, 1.1, 1.3, 1.9, 1.2, 1.8, 3.5] * 100

        engine = DualPanelBacktestEngine(cfg, test_crashes, initial_bankroll=10740.0)
        res = engine.run()

        self.assertFalse(res["is_busted"], "System must never bust with 10,740 KES starting balance.")
        self.assertLessEqual(res["max_m_depth"], 11, "Max depth should not exceed 11 steps.")
        self.assertGreater(res["final_bankroll"] + res.get("banked_reserves", 0), 10000.0, "Capital preservation is strictly enforced.")

if __name__ == "__main__":
    unittest.main()
