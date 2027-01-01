import unittest
from unittest.mock import patch

import chartpro995
from betting_manager import BettingManager
from turbo_engine import parse_turbo_args


class GuardianWiringTests(unittest.TestCase):
    def test_live_engine_feeds_guardian(self):
        engine = chartpro995.AGMEngine()
        engine.feed_guardian = True
        with patch.object(chartpro995._GUARDIAN, "observe") as observe:
            engine.observe(1.5, 1)
        observe.assert_called_once()

    def test_research_engines_do_not_feed_guardian(self):
        engine = chartpro995.AGMEngine()
        with patch.object(chartpro995._GUARDIAN, "observe") as observe:
            engine.observe(1.5, 1)
        observe.assert_not_called()

    def test_stand_down_blocks_new_entry(self):
        with patch.object(chartpro995._GUARDIAN, "get_status", return_value={"posture": "STAND-DOWN"}):
            self.assertTrue(BettingManager._guardian_blocks_new_entry(None))
        with patch.object(chartpro995._GUARDIAN, "get_status", return_value={"posture": "NORMAL"}):
            self.assertFalse(BettingManager._guardian_blocks_new_entry(None))

    def test_unreadable_guardian_fails_closed(self):
        with patch.object(chartpro995._GUARDIAN, "get_status", side_effect=RuntimeError("x")):
            self.assertTrue(BettingManager._guardian_blocks_new_entry(None))

    def test_guardian_override_must_be_explicit(self):
        default, _ = parse_turbo_args(["rounds=5", "stake=5"])
        override, _ = parse_turbo_args(["rounds=5", "stake=5", "guardian=override"])
        bad, err = parse_turbo_args(["rounds=5", "stake=5", "guardian=off"])
        self.assertFalse(default.guardian_override)
        self.assertTrue(override.guardian_override)
        self.assertIsNone(bad)
        self.assertIn("guardian", err)


if __name__ == "__main__":
    unittest.main()
