import os
import tempfile
import types
import unittest

import chartpro995
from betting_manager import BettingManager
from turbo_engine import TurboEngine, parse_turbo_args


class TurboLadderTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.te = TurboEngine({}, state_path=os.path.join(tmp.name, "turbo.json"))
        self.bm = types.SimpleNamespace(engine=chartpro995.AGMEngine(), turbo_engine=self.te)
        for name in ("_open_turbo_sequence", "_drop_engine_sequence", "_release_turbo_sequence"):
            setattr(self.bm, name, types.MethodType(getattr(BettingManager, name), self.bm))

    def _arm(self, *extra):
        req, err = parse_turbo_args(["rounds=20", "stake=5", *extra])
        self.assertIsNone(err)
        ok, veto, _ = self.te.activate(req, balance=50000)
        self.assertTrue(ok, veto.reasons)

    def _next(self):
        eng = self.bm.engine
        return self.te.evaluate_signal(
            "WAIT", 0.0, "", current_streak=9, balance=50000,
            active_seq=eng.active_bet_sequence and eng.martingale_step > 0,
            martingale_step=eng.martingale_step,
        )

    def _lose(self, round_no):
        sig, stake, _, owns, _ = self._next()
        if sig != "BET":
            return None
        self.assertTrue(owns)
        self.bm._open_turbo_sequence(stake)
        self.bm.engine.settle(False, stake, round_no)
        self.te.record_bet_settlement(
            won=False, actual_stake=stake, pnl_delta=-stake,
            primary_seq_active=self.bm.engine.active_bet_sequence,
        )
        return stake

    def test_ladder_advances_after_losses_and_resets_on_win(self):
        self._arm()
        self.assertEqual([self._lose(i) for i in (1, 2, 3)], [5.0, 10.0, 20.0])
        _, stake, _, _, _ = self._next()
        self.assertEqual(stake, 40.0)
        self.bm.engine.settle(True, stake, 4)
        self.assertFalse(self.bm.engine.active_bet_sequence)
        self.assertEqual(self._next()[1], 5.0)

    def test_stop_loss_is_not_overshot(self):
        self._arm("sl=50")
        placed = [s for s in (self._lose(i) for i in range(1, 8)) if s]
        self.assertEqual(placed, [5.0, 10.0, 20.0])
        self.assertLessEqual(sum(placed), 50)
        self.assertIsNone(self.te.active_window)

    def test_abort_releases_the_ladder(self):
        self._arm()
        self._lose(1)
        self.te.abort("test")
        self.assertTrue(self.bm._release_turbo_sequence())
        self.assertFalse(self.bm.engine.active_bet_sequence)


if __name__ == "__main__":
    unittest.main()
