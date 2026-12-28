import unittest
from unittest import mock

import chartpro995 as c
import neural_optimizer as n


class SniperTests(unittest.TestCase):
    def test_sniper_loads_and_follows_configured_shadow_mode(self):
        engine = c.AGMEngine(initial_balance=10000.0)
        self.assertIsNotNone(engine.dual_panel_sniper)
        self.assertEqual(engine.dual_panel_sniper.cfg.p2_shadow_mode,
                         bool(c._CONFIG_MGR.live.p2_sniper_shadow_mode))


class SkillGateTests(unittest.TestCase):
    def _fill(self, opt, streaks, rows_per_streak, diffs):
        for k in range(streaks):
            for _ in range(rows_per_streak):
                opt.mse_history.append(1.0 - diffs[k % len(diffs)])
                opt.baseline_mse_history.append(1.0)
                opt.gate_scores.append((k, diffs[k % len(diffs)]))

    def test_few_streaks_cannot_open_gate(self):
        opt = n.RealTimeNeuralOptimizer(base_T=5)
        self._fill(opt, 10, 30, [0.1])
        self.assertFalse(opt.get_skill_diagnostics()["skill_gate_verified"])

    def test_noisy_lift_cannot_open_gate(self):
        opt = n.RealTimeNeuralOptimizer(base_T=5)
        self._fill(opt, 200, 1, [1.0, -0.94])
        self.assertFalse(opt.get_skill_diagnostics()["skill_gate_verified"])

    def test_consistent_lift_opens_gate(self):
        opt = n.RealTimeNeuralOptimizer(base_T=5)
        self._fill(opt, 200, 1, [0.1, 0.05])
        self.assertTrue(opt.get_skill_diagnostics()["skill_gate_verified"])

    def test_closed_gate_returns_zero_disparity(self):
        engine = c.AGMEngine(initial_balance=10000.0)
        engine._is_backtesting = True
        opt = engine.neural_optimizer
        opt._append_jsonl = lambda *a, **k: None
        for i in range(1, 80):
            engine.observe(2.5 if i % 3 == 0 else 1.2, i)
        opt._inference_cache = {}
        with mock.patch.object(opt.net, "predict", return_value=3.0):
            self.assertEqual(opt.get_optimal_adjustment(engine), (0, 0, 0.0))
        self.assertEqual(opt.last_decision_snapshot["predicted_disparity"], 3.0)


if __name__ == "__main__":
    unittest.main()
