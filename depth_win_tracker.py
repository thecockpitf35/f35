#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
=============================================================================
 DepthWinTracker – Persistence & Empirical Learning of Martingale Depth Wins
=============================================================================
Tracks completed martingale sequence outcomes (win/loss per step depth)
together with pre-state environmental indicators (ETI, SMA5, Regime Action).
Provides Bayesian/frequency-conditioned confidence estimates and stake multipliers.
"""

import os
import json
import logging
import threading
import time
from datetime import datetime
from collections import defaultdict
from typing import Optional, Dict, List, Any

logger = logging.getLogger("DepthWinTracker")
_file_lock = threading.Lock()


class DepthWinTracker:
    """
    Tracks win/loss outcomes per martingale depth, along with pre-state features
    and initiated sequence trigger context (entry_T, entry_streak, trigger_reason).
    Provides hierarchical Bayesian/frequency-conditioned confidence estimates and stake multipliers.
    """
    def __init__(self, storage_path: str = "depth_win_history.json"):
        self.storage_path = storage_path
        self.history: List[Dict[str, Any]] = []

        # Feature Discretization Buckets
        self.eti_buckets = [(-float('inf'), -30.0), (-30.0, -10.0), (-10.0, 10.0), (10.0, 30.0), (30.0, float('inf'))]
        self.sma5_buckets = [(0.0, 1.5), (1.5, 2.0), (2.0, 3.0), (3.0, float('inf'))]
        self.action_buckets = ['STANDARD', 'EXPLOIT_MILD', 'EXPLOIT_AGGRESSIVE', 'DEFEND']
        self.trigger_buckets = ['T_reached', 'exploitation_shift', 'recovery', 'bypass', 'standard']

        # Model: nested dict depth -> bucket_key -> [wins, total]
        self.model: Dict[int, Dict[str, List[int]]] = defaultdict(lambda: defaultdict(lambda: [0, 0]))
        self.global_win_rates: Dict[int, float] = {}
        self._load()

    def _load(self):
        """Load history and rebuild model from JSON file."""
        if not os.path.exists(self.storage_path):
            logger.info("ℹ️ No depth win history found. Initializing fresh tracker.")
            return
        try:
            with _file_lock:
                with open(self.storage_path, 'r', encoding='utf-8') as f:
                    data = json.load(f)
            self.history = data.get('history', [])
            self._rebuild_model()
            logger.info(f"✅ Loaded {len(self.history)} depth win records from {self.storage_path}")
        except Exception as e:
            logger.error(f"❌ Failed to load depth win history: {e}")

    def save(self):
        """Public method to force immediate persistence to JSON."""
        self._save()

    def _save(self):
        """Persist history to JSON file safely with atomicity."""
        temp_path = f"{self.storage_path}.{os.getpid()}_{time.time_ns()}.tmp"
        try:
            with _file_lock:
                with open(temp_path, 'w', encoding='utf-8') as f:
                    json.dump({'history': self.history[-5000:]}, f, indent=2)
                replaced = False
                for attempt in range(10):
                    try:
                        os.replace(temp_path, self.storage_path)
                        replaced = True
                        break
                    except (PermissionError, OSError):
                        time.sleep(0.04 * (1.5 ** attempt))
                if not replaced:
                    with open(self.storage_path, 'w', encoding='utf-8') as f:
                        json.dump({'history': self.history[-5000:]}, f, indent=2)
                    if os.path.exists(temp_path):
                        try:
                            os.remove(temp_path)
                        except Exception:
                            pass
        except Exception as e:
            logger.error(f"❌ Failed to save depth win history: {e}")
        finally:
            if os.path.exists(temp_path):
                try:
                    os.remove(temp_path)
                except Exception:
                    pass

    def _format_t_bucket(self, t_val: Optional[int]) -> str:
        if t_val is None:
            return "t_any"
        t_int = int(t_val)
        if t_int <= 4:
            return "t_le4"
        elif t_int == 5:
            return "t_5"
        elif t_int == 6:
            return "t_6"
        elif t_int == 7:
            return "t_7"
        else:
            return "t_ge8"

    def _format_trigger_bucket(self, trigger_reason: Optional[str]) -> str:
        if not trigger_reason:
            return "trig_std"
        trig_clean = str(trigger_reason).lower()
        if "exploit" in trig_clean or "shift" in trig_clean:
            return "trig_exploit"
        elif "recov" in trig_clean:
            return "trig_recovery"
        elif "bypass" in trig_clean:
            return "trig_bypass"
        elif "reach" in trig_clean or "t_" in trig_clean or "streak" in trig_clean:
            return "trig_treached"
        return "trig_std"

    def _bucket_key(self, eti: float, sma5: float, action: str,
                    entry_t: Optional[int] = None, trigger_reason: Optional[str] = None) -> str:
        """Discretise continuous and categorical features into a composite bucket key string."""
        eti_bucket = "eti_"
        for lo, hi in self.eti_buckets:
            if lo < eti <= hi:
                eti_bucket += f"{lo}_{hi}"
                break
        if eti_bucket == "eti_":
            eti_bucket += "0_0"

        sma_bucket = "sma_"
        for lo, hi in self.sma5_buckets:
            if lo < sma5 <= hi:
                sma_bucket += f"{lo}_{hi}"
                break
        if sma_bucket == "sma_":
            sma_bucket += "1.5_2.0"

        act_clean = action if action in self.action_buckets else 'STANDARD'
        action_bucket = f"act_{act_clean}"
        
        t_bucket = self._format_t_bucket(entry_t)
        trig_bucket = self._format_trigger_bucket(trigger_reason)

        return f"{eti_bucket}|{sma_bucket}|{action_bucket}|{t_bucket}|{trig_bucket}"

    def _rebuild_model(self):
        """Rebuild the conditional probability model from history."""
        self.model.clear()
        for record in self.history:
            depth = int(record.get('depth', 1))
            won = bool(record.get('won', False))
            eti = float(record.get('eti', 0.0))
            sma5 = float(record.get('sma5', 1.5))
            action = str(record.get('action', 'STANDARD'))
            entry_t = record.get('entry_T')
            trigger_reason = record.get('trigger_reason')
            
            # Full composite key
            key_full = self._bucket_key(eti, sma5, action, entry_t, trigger_reason)
            self.model[depth][key_full][0] += 1 if won else 0
            self.model[depth][key_full][1] += 1

            # Base fallback key (without T/trigger)
            key_base = self._bucket_key(eti, sma5, action, None, None)
            if key_base != key_full:
                self.model[depth][key_base][0] += 1 if won else 0
                self.model[depth][key_base][1] += 1

        # Compute global win rates per depth
        self.global_win_rates.clear()
        for depth, buckets in self.model.items():
            total_wins = sum(w for k, (w, _) in buckets.items() if k.endswith("t_any|trig_std"))
            total_bets = sum(c for k, (_, c) in buckets.items() if k.endswith("t_any|trig_std"))
            if total_bets == 0:
                total_wins = sum(w for w, _ in buckets.values())
                total_bets = sum(c for _, c in buckets.values())
            self.global_win_rates[depth] = (total_wins / total_bets) if total_bets > 0 else 0.50

    def recalibrate(self):
        """Forces a full model recalculation from history and persists state."""
        self._rebuild_model()
        self._save()
        logger.info(f"🧠 [DepthWinTracker] Recalibrated model over {len(self.history)} historical records.")

    def record_outcome(self, depth: int, won: bool, eti: float, sma5: float, action: str,
                       entry_T: Optional[int] = None, entry_streak: Optional[int] = None,
                       trigger_reason: Optional[str] = None, entry_disparity: float = 0.0):
        """Record a completed martingale depth outcome with pre-state features and initiation context."""
        record = {
            'depth': int(depth),
            'won': bool(won),
            'eti': round(float(eti), 2),
            'sma5': round(float(sma5), 2),
            'action': str(action),
            'entry_T': int(entry_T) if entry_T is not None else None,
            'entry_streak': int(entry_streak) if entry_streak is not None else None,
            'trigger_reason': str(trigger_reason) if trigger_reason is not None else "standard",
            'entry_disparity': round(float(entry_disparity), 3),
            'timestamp': datetime.utcnow().isoformat()
        }
        self.history.append(record)

        key_full = self._bucket_key(eti, sma5, action, entry_T, trigger_reason)
        self.model[depth][key_full][0] += 1 if won else 0
        self.model[depth][key_full][1] += 1

        key_base = self._bucket_key(eti, sma5, action, None, None)
        if key_base != key_full:
            self.model[depth][key_base][0] += 1 if won else 0
            self.model[depth][key_base][1] += 1

        # Update global win rate
        base_records = [r for r in self.history if int(r.get('depth', 1)) == depth]
        if base_records:
            w_cnt = sum(1 for r in base_records if r.get('won', False))
            self.global_win_rates[depth] = w_cnt / float(len(base_records))

        # Auto-save every 5 records
        if len(self.history) % 5 == 0:
            self._save()

    def get_confidence(self, depth: int, eti: float, sma5: float, action: str,
                       entry_T: Optional[int] = None, trigger_reason: Optional[str] = None) -> float:
        """
        Estimate win probability for a given depth and current state.
        Uses hierarchical back-off:
        1. Query full composite key (eti + sma5 + action + entry_T + trigger_reason) if total >= 3
        2. Query base environmental key (eti + sma5 + action) if total >= 3
        3. Fall back to global win rate for that depth.
        """
        depth_key = max(1, depth)
        
        # 1. Full composite key
        if entry_T is not None or trigger_reason is not None:
            key_full = self._bucket_key(eti, sma5, action, entry_T, trigger_reason)
            wins_f, total_f = self.model[depth_key].get(key_full, [0, 0])
            if total_f >= 3:
                return float((wins_f + 0.5) / (total_f + 1.0))

        # 2. Base environmental key
        key_base = self._bucket_key(eti, sma5, action, None, None)
        wins_b, total_b = self.model[depth_key].get(key_base, [0, 0])
        if total_b >= 3:
            return float((wins_b + 0.5) / (total_b + 1.0))

        # 3. Fallback: global depth win rate
        return float(self.global_win_rates.get(depth_key, 0.50))

    def get_step_win_probability(self, depth: int, eti: float = 0.0, sma5: float = 1.5, action: str = 'STANDARD',
                                 entry_T: Optional[int] = None, trigger_reason: Optional[str] = None) -> float:
        """Alias for get_confidence to provide intuitive probability queries."""
        return self.get_confidence(depth, eti, sma5, action, entry_T=entry_T, trigger_reason=trigger_reason)

    def get_stake_multiplier(self, depth: int, eti: float, sma5: float, action: str,
                             cfg: Optional[Dict[str, Any]] = None,
                             entry_T: Optional[int] = None,
                             trigger_reason: Optional[str] = None) -> float:
        """
        Return a dynamic stake multiplier based on empirical confidence.
        Allows configuring thresholds via config.yaml.
        """
        cfg = cfg or {}
        mult_cfg = cfg.get("stake_multipliers", {})
        thresh_high = float(mult_cfg.get("threshold_high", 0.65))
        thresh_med = float(mult_cfg.get("threshold_medium", 0.55))
        thresh_low = float(mult_cfg.get("threshold_low", 0.45))
        mult_high = float(mult_cfg.get("high", 1.50))
        mult_med = float(mult_cfg.get("medium", 1.20))
        mult_low = float(mult_cfg.get("low", 0.80))

        conf = self.get_confidence(depth, eti, sma5, action, entry_T=entry_T, trigger_reason=trigger_reason)
        if conf >= thresh_high:
            return mult_high
        elif conf >= thresh_med:
            return mult_med
        elif conf < thresh_low:
            return mult_low
        else:
            return 1.0

    def get_summary(self) -> Dict[str, Any]:
        """Provides a statistical summary of the tracker for telemetry and dashboards."""
        total_records = len(self.history)
        total_wins = sum(1 for r in self.history if r.get('won', False))
        overall_wr = (total_wins / total_records) if total_records > 0 else 0.0

        # Breakdown by trigger reason
        trigger_counts = defaultdict(lambda: [0, 0])
        for r in self.history:
            trig = r.get("trigger_reason", "standard")
            w = 1 if r.get("won", False) else 0
            trigger_counts[trig][0] += w
            trigger_counts[trig][1] += 1

        trigger_summary = {
            k: {
                "bets": tot,
                "wins": wins,
                "win_rate": round(wins / tot, 3) if tot > 0 else 0.0
            }
            for k, (wins, tot) in trigger_counts.items()
        }

        return {
            "total_records": total_records,
            "total_wins": total_wins,
            "overall_win_rate": round(overall_wr, 3),
            "active_depths": len(self.global_win_rates),
            "trigger_summary": trigger_summary,
            "global_win_rates": {f"depth_{k}": round(v, 3) for k, v in sorted(self.global_win_rates.items())}
        }
