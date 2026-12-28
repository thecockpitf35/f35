import copy
import json
import os
import tempfile
import unittest
from unittest import mock

import chartpro995 as c
import neural_optimizer as n


class SniperTests(unittest.TestCase):
    def test_sniper_loads_and_follows_configured_shadow_mode(self):
        with tempfile.TemporaryDirectory() as td, mock.patch.dict(
            os.environ, {"F35_PATTERNS_FILE": os.path.join(td, "patterns.json")}
        ):
            engine = c.AGMEngine(initial_balance=10000.0)
            self.assertIsNotNone(engine.dual_panel_sniper)
            self.assertEqual(
                engine.dual_panel_sniper.cfg.p2_shadow_mode,
                bool(c._CONFIG_MGR.live.p2_sniper_shadow_mode),
            )

    def test_sniper_receives_total_bets_not_total_win(self):
        with tempfile.TemporaryDirectory() as td, mock.patch.dict(
            os.environ, {"F35_PATTERNS_FILE": os.path.join(td, "patterns.json")}
        ):
            engine = c.AGMEngine(initial_balance=10000.0)
            engine._is_backtesting = True
            seen = []
            orig = engine.dual_panel_sniper.step_round

            def _spy(crash_multiplier, ts_epoch=None, total_bets=None, player_count=None):
                seen.append((total_bets, player_count))
                return orig(
                    crash_multiplier,
                    ts_epoch=ts_epoch,
                    total_bets=total_bets,
                    player_count=player_count,
                )

            with mock.patch.object(engine.dual_panel_sniper, "step_round", side_effect=_spy):
                engine.observe(1.5, 1, player_count=120, total_win=99999.0, total_bets=37)
                engine.observe(2.2, 2, player_count=115, total_win=88888.0, total_bets=None)
            self.assertEqual(seen, [(37, 120), (None, 115)])

    def test_long_cold_and_hot_streaks_do_not_crash(self):
        with tempfile.TemporaryDirectory() as td, mock.patch.dict(
            os.environ, {"F35_PATTERNS_FILE": os.path.join(td, "patterns.json")}
        ):
            engine = c.AGMEngine(initial_balance=10000.0)
            engine._is_backtesting = True
            # Cold streak of 35 followed by win, hot streak of 35 followed by loss (repeats for gap append)
            seq = ([1.2] * 35 + [2.5]) * 2 + ([2.5] * 35 + [1.2]) * 2
            engine.warm_start(seq)
            self.assertIn(35, engine.class_gaps)
            self.assertIn(35, engine.hot_class_gaps)
            rno = len(seq) + 1
            for val in seq:
                engine.observe(val, rno)
                rno += 1
            self.assertGreaterEqual(len(engine.class_gaps[35]), 1)
            self.assertGreaterEqual(len(engine.hot_class_gaps[35]), 1)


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

    def test_checkpoint_persists_skill_history_and_fails_closed(self):
        opt = n.RealTimeNeuralOptimizer(base_T=5)
        opt._lock_schema([0.0] * 32)
        opt._ensure_network_initialized(32)
        self._fill(opt, 200, 1, [0.1, 0.05])
        for _ in range(200):
            opt.mae_history.append(0.3)
            opt.baseline_mae_history.append(0.4)
            opt.echo_pairs.append((2.0, 0.1, 0.12))
        opt.issued_predictions[999] = 0.42
        before = opt.get_skill_diagnostics()
        self.assertTrue(before["skill_gate_verified"])

        with tempfile.TemporaryDirectory() as td:
            ckpt = os.path.join(td, "nro.json")
            self.assertTrue(opt.save_checkpoint(ckpt))

            restored = n.RealTimeNeuralOptimizer(base_T=5)
            self.assertTrue(restored.load_checkpoint(ckpt))
            self.assertEqual(restored.get_skill_diagnostics(), before)
            self.assertEqual(restored.issued_predictions.get(999), 0.42)

            # Older checkpoint without skill_history loads weights but keeps gate closed
            payload = json.loads(open(ckpt, "r", encoding="utf-8").read())
            legacy = copy.deepcopy(payload)
            legacy.pop("skill_history", None)
            legacy["checkpoint_checksum"] = opt._checkpoint_checksum(legacy)
            legacy_path = os.path.join(td, "legacy.json")
            with open(legacy_path, "w", encoding="utf-8") as f:
                json.dump(legacy, f)
            fresh = n.RealTimeNeuralOptimizer(base_T=5)
            self.assertTrue(fresh.load_checkpoint(legacy_path))
            self.assertFalse(fresh.get_skill_diagnostics()["skill_gate_verified"])

            # Target mode mismatch refuses load
            bad_mode = copy.deepcopy(payload)
            bad_mode["skill_history"]["target_mode"] = "wrong_mode"
            bad_mode["checkpoint_checksum"] = opt._checkpoint_checksum(bad_mode)
            bad_mode_path = os.path.join(td, "bad_mode.json")
            with open(bad_mode_path, "w", encoding="utf-8") as f:
                json.dump(bad_mode, f)
            fresh2 = n.RealTimeNeuralOptimizer(base_T=5)
            self.assertFalse(fresh2.load_checkpoint(bad_mode_path))
            self.assertIsNone(fresh2.net)

    def test_closed_gate_returns_zero_disparity(self):
        with tempfile.TemporaryDirectory() as td, mock.patch.dict(
            os.environ, {"F35_PATTERNS_FILE": os.path.join(td, "patterns.json")}
        ):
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
