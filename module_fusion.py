# -*- coding: utf-8 -*-
"""
Module Fusion — scored multi-evidence fusion for Armageddon Supreme.
====================================================================
Phase 2 additive layer. AGM remains sequence owner; CRA remains capital veto.

Each module returns:
  { module_id, score ∈ [-1,1], confidence ∈ [0,1], reason, tags? }

Fusion produces:
  action_score ∈ [-1,1]
  p_hat ≈ sigmoid(action_score)  (soft probability of favorable entry)
  reasons[] for signal_state / Telegram
  module_contributions[] for dashboard

Capital geometry ALWAYS outranks fusion: callers must still run CRA + full ladder check.
"""
from __future__ import annotations

import json
import logging
import math
import os
import tempfile
from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

try:
    from intelligence_policy import (
        CANONICAL_EVIDENCE_SCHEMA,
        IntelligencePolicy,
        ModuleMode,
        decision_fusion_packet,
    )
except Exception:
    CANONICAL_EVIDENCE_SCHEMA = {}
    IntelligencePolicy = None  # type: ignore
    ModuleMode = None  # type: ignore
    decision_fusion_packet = None  # type: ignore

logger = logging.getLogger("ModuleFusion")

DEFAULT_WEIGHTS: Dict[str, float] = {
    # Audit 2026-12-02: Markov capped; hazard/spell/gap raised (research MI≈0 for Markov)
    "A1_SPELL": 0.12,
    "A3_NRO": 0.12,
    "A4_HAZARD": 0.14,
    "A5_TRAJECTORY": 0.10,
    "A6_WHALE": 0.08,
    "A7_OVERLOAD": 0.08,
    "A9_P2_QUALITY": 0.07,
    "A10_EV": 0.09,
    "A11_GAP_OVERDUE": 0.10,
    "A12_MARKOV": 0.10,
    "A13_TAIL_RENEWAL": 0.08,  # soft only — inter-arrival of ≥10/20/50x
}

# Dashboard-calibrated geometric E[gap] anchors (p≈0.5); used when online hist is thin
DEFAULT_THEO_COLD_GAP: Dict[int, float] = {5: 121.8, 6: 239.4, 7: 470.9, 8: 926.0}
DEFAULT_THEO_HOT_GAP: Dict[int, float] = {2: 16.0}

# Empirical cold-to-hot next-streak distribution (dashboard Markov matrix row)
# P(next completed cold length | current cold length at decision)
DEFAULT_MARKOV_P_NEXT1: Dict[int, float] = {
    1: 0.503, 2: 0.486, 3: 0.546, 4: 0.526, 5: 0.518, 6: 0.515, 7: 0.533, 8: 0.481,
}

WEIGHTS_PATH = "analysis_report/fusion_weights.json"


def _sigmoid(x: float) -> float:
    x = max(-20.0, min(20.0, x))
    return 1.0 / (1.0 + math.exp(-x))


@dataclass
class ModuleEvidence:
    module_id: str
    score: float = 0.0
    confidence: float = 0.0
    reason: str = ""
    tags: List[str] = field(default_factory=list)
    extra: Dict[str, Any] = field(default_factory=dict)
    round_no: Optional[int] = None
    observed_at: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        d = {
            "module_id": self.module_id,
            "score": round(float(self.score), 4) if math.isfinite(float(self.score)) else None,
            "confidence": round(float(self.confidence), 4) if math.isfinite(float(self.confidence)) else None,
            "reason": self.reason,
            "tags": list(self.tags),
        }
        if self.round_no is not None:
            d["round_no"] = int(self.round_no)
        if self.observed_at is not None:
            d["observed_at"] = str(self.observed_at)
        if self.extra:
            d["extra"] = self.extra
        return d


@dataclass
class FusionResult:
    action_score: float
    p_hat: float
    reasons: List[str]
    contributions: List[Dict[str, Any]]
    veto: bool
    veto_reason: str
    weights_used: Dict[str, float]
    timestamp: str
    shadow_mode: bool = False
    round_no: Optional[int] = None
    observed_through_round: Optional[int] = None
    target_event: str = "crash>=2.0x"
    calibration_status: str = "uncalibrated_sigmoid_heuristic"
    probability_semantics: str = "uncalibrated_sigmoid_heuristic"
    manifest: Dict[str, List[Dict[str, Any]]] = field(default_factory=dict)
    critical_missing: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return {
            "action_score": round(self.action_score, 4),
            "p_hat": round(self.p_hat, 4),
            "reasons": list(self.reasons),
            "contributions": list(self.contributions),
            "veto": self.veto,
            "veto_reason": self.veto_reason,
            "weights_used": dict(self.weights_used),
            "timestamp": self.timestamp,
            "shadow_mode": bool(self.shadow_mode),
            "enabled": not bool(self.shadow_mode),
            "mode": "SHADOW" if self.shadow_mode else "ACTIVE",
            "probability_semantics": self.probability_semantics,
            "calibration_status": self.calibration_status,
            "round_no": self.round_no,
            "observed_through_round": self.observed_through_round,
            "target_event": self.target_event,
            "calibration_status": self.calibration_status,
            "manifest": dict(self.manifest),
            "critical_missing": bool(self.critical_missing),
        }


class ModuleFusion:
    def __init__(self, config: Optional[Dict[str, Any]] = None):
        cfg = config or {}
        self.enabled = bool(cfg.get("enabled", True))
        self.shadow_mode = bool(cfg.get("shadow_mode", False))
        self.min_confidence = float(cfg.get("min_confidence", 0.15))
        self.veto_score = float(cfg.get("veto_score", -0.55))
        self.entry_score = float(cfg.get("entry_score", 0.12))
        self.weights: Dict[str, float] = dict(DEFAULT_WEIGHTS)
        # overlay from config
        w_cfg = cfg.get("weights") or {}
        if isinstance(w_cfg, dict):
            for k, v in w_cfg.items():
                try:
                    self.weights[str(k)] = float(v)
                except Exception:
                    pass
        self._load_weights_file()
        self._normalize_weights()
        self.last_result: Optional[FusionResult] = None
        logger.info(
            f"[ModuleFusion] enabled={self.enabled} shadow={self.shadow_mode} "
            f"weights={ {k: round(v,3) for k,v in self.weights.items()} }"
        )

    def _load_weights_file(self) -> None:
        try:
            if os.path.isfile(WEIGHTS_PATH):
                with open(WEIGHTS_PATH, "r", encoding="utf-8") as f:
                    data = json.load(f)
                w = data.get("weights") if isinstance(data, dict) else None
                if isinstance(w, dict):
                    for k, v in w.items():
                        self.weights[str(k)] = float(v)
            # Audit: hard-cap Markov (and any single module) so online drift cannot dominate
            _cap = 0.14
            for k in list(self.weights.keys()):
                if float(self.weights.get(k, 0) or 0) > _cap:
                    self.weights[k] = _cap
            if float(self.weights.get("A12_MARKOV", 0) or 0) > 0.12:
                self.weights["A12_MARKOV"] = 0.12
        except Exception as e:
            logger.debug(f"[ModuleFusion] weight file skip: {e}")

    def save_weights(self) -> None:
        try:
            parent = os.path.dirname(os.path.abspath(WEIGHTS_PATH)) or "."
            os.makedirs(parent, exist_ok=True)
            payload = {
                "weights": self.weights,
                "updated_at": datetime.now(timezone.utc).isoformat(),
            }
            fd, tmp_path = tempfile.mkstemp(dir=parent, prefix=".tmp_fw_", suffix=".json")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    json.dump(payload, f, indent=2)
                    f.flush()
                    os.fsync(f.fileno())
                os.replace(tmp_path, WEIGHTS_PATH)
            except Exception:
                if os.path.exists(tmp_path):
                    os.remove(tmp_path)
                raise
        except Exception as e:
            logger.debug(f"[ModuleFusion] save weights fail: {e}")

    def _normalize_weights(self) -> None:
        s = sum(max(0.0, float(v)) for v in self.weights.values())
        if s <= 1e-9:
            self.weights = dict(DEFAULT_WEIGHTS)
            s = sum(self.weights.values())
        self.weights = {k: max(0.0, float(v)) / s for k, v in self.weights.items()}

    def set_weight(self, module_id: str, value: float, clamp: Tuple = (0.02, 0.40)) -> None:
        lo, hi = clamp if isinstance(clamp, tuple) else (0.02, 0.40)
        self.weights[module_id] = max(lo, min(hi, float(value)))
        self._normalize_weights()

    def fuse(
        self,
        evidences: List[Any],
        *,
        round_no: Optional[int] = None,
        max_staleness_rounds: int = 1,
        policy: Optional[Any] = None,
        require_critical: bool = False,
        require_fresh_metadata: bool = False,
    ) -> FusionResult:
        """
        evidences: list of ModuleEvidence or dicts with module_id/score/confidence/reason
        Returns FusionResult with explicit manifest (accepted/missing/stale/rejected/shadow_only/disabled).
        Non-finite, malformed, future, stale, or (when require_fresh_metadata=True) undated evidence is REJECTED.
        """
        reasons: List[str] = []
        contribs: List[Dict[str, Any]] = []
        weighted_sum = 0.0
        weight_total = 0.0
        veto = False
        veto_reason = ""
        manifest: Dict[str, List[Dict[str, Any]]] = {
            "accepted": [],
            "missing": [],
            "stale": [],
            "rejected": [],
            "shadow_only": [],
            "disabled": [],
        }
        seen_ids = set()

        if not self.enabled:
            res = FusionResult(
                action_score=0.0,
                p_hat=0.5,
                reasons=["[FUSION] disabled"],
                contributions=[],
                veto=False,
                veto_reason="",
                weights_used=dict(self.weights),
                timestamp=datetime.now(timezone.utc).isoformat(),
                shadow_mode=bool(self.shadow_mode),
                round_no=round_no,
                observed_through_round=round_no,
                manifest=manifest,
            )
            self.last_result = res
            return res

        for raw in evidences or []:
            try:
                if isinstance(raw, ModuleEvidence):
                    ev = raw
                elif isinstance(raw, dict):
                    mid = str(raw.get("module_id") or raw.get("id") or "").strip()
                    if not mid:
                        manifest["rejected"].append({"module_id": "UNK", "reason": "missing_module_id"})
                        continue
                    raw_score = raw.get("score")
                    raw_conf = raw.get("confidence")
                    if raw_score is None or raw_conf is None or isinstance(raw_score, bool) or isinstance(raw_conf, bool):
                        manifest["rejected"].append({"module_id": mid, "reason": "missing_score_or_confidence"})
                        continue
                    rno = raw.get("round_no")
                    ev = ModuleEvidence(
                        module_id=mid,
                        score=float(raw_score),
                        confidence=float(raw_conf),
                        reason=str(raw.get("reason") or ""),
                        tags=list(raw.get("tags") or []),
                        round_no=(None if rno is None else int(rno)),
                        observed_at=raw.get("observed_at"),
                        extra={k: v for k, v in raw.items() if k not in (
                            "module_id", "id", "score", "confidence", "reason", "tags", "round_no", "observed_at"
                        )},
                    )
                else:
                    manifest["rejected"].append({"module_id": "UNK", "reason": "invalid_evidence_type"})
                    continue
            except (TypeError, ValueError) as exc:
                mid_err = getattr(raw, "module_id", None) or (raw.get("module_id") if isinstance(raw, dict) else "UNK")
                manifest["rejected"].append({"module_id": str(mid_err or "UNK"), "reason": f"parse_error:{exc}"})
                continue

            mid = str(ev.module_id or "").strip()
            if not mid:
                manifest["rejected"].append({"module_id": "UNK", "reason": "empty_module_id"})
                continue

            # Guard against NaN/Inf BEFORE clamping (min(1.0, nan) silently yields 1.0 in Python!)
            try:
                raw_s = float(ev.score)
                raw_c = float(ev.confidence)
            except (TypeError, ValueError):
                manifest["rejected"].append({"module_id": mid, "reason": "non_numeric_score_or_conf"})
                continue
            if not math.isfinite(raw_s) or not math.isfinite(raw_c):
                manifest["rejected"].append({"module_id": mid, "reason": "non_finite_score_or_conf"})
                continue
            if raw_c < 0.0 or raw_c > 1.0:
                manifest["rejected"].append({"module_id": mid, "reason": f"confidence_out_of_range:{raw_c}"})
                continue

            # Freshness check: reject missing watermark when required, future, or stale
            spec = CANONICAL_EVIDENCE_SCHEMA.get(mid)
            staleness_lim = spec.max_staleness_rounds if spec is not None else max_staleness_rounds
            if require_fresh_metadata and ev.round_no is None:
                manifest["rejected"].append({
                    "module_id": mid,
                    "round_no": None,
                    "reason": "missing_observation_watermark",
                })
                continue
            if round_no is not None and ev.round_no is not None:
                age = int(round_no) - int(ev.round_no)
                if age < 0:
                    manifest["rejected"].append({
                        "module_id": mid,
                        "round_no": int(ev.round_no),
                        "reason": f"future_evidence_lookahead(ev={ev.round_no}>cur={round_no})",
                    })
                    continue
                if age > max(0, int(staleness_lim)):
                    manifest["stale"].append({
                        "module_id": mid,
                        "round_no": int(ev.round_no),
                        "reason": f"stale_age={age}>{staleness_lim}",
                    })
                    continue

            seen_ids.add(mid)

            # Explicit disabled / unwired module check
            if spec is not None and not spec.wired_in_live_manager:
                manifest["disabled"].append({"module_id": mid, "round_no": ev.round_no, "reason": "unwired_or_disabled"})
                continue

            # Check per-module mode if policy provided
            if policy is not None and hasattr(policy, "mode_for"):
                mode = policy.mode_for(mid)
                mode_val = mode.value if hasattr(mode, "value") else str(mode).upper()
                if mode_val == "DISABLED":
                    manifest["disabled"].append({"module_id": mid, "round_no": ev.round_no, "reason": "policy_disabled"})
                    continue
                if mode_val == "SHADOW" and not self.shadow_mode:
                    manifest["shadow_only"].append({
                        "module_id": mid,
                        "round_no": ev.round_no,
                        "score": round(max(-1.0, min(1.0, raw_s)), 4),
                        "confidence": round(raw_c, 4),
                        "reason": "policy_shadow_excluded",
                    })
                    continue

            score = max(-1.0, min(1.0, raw_s))
            conf = max(0.0, min(1.0, raw_c))
            if conf < self.min_confidence and abs(score) < 0.05:
                manifest["accepted"].append({
                    "module_id": mid,
                    "round_no": ev.round_no,
                    "reason": "below_min_confidence_neutral",
                })
                continue

            w = float(self.weights.get(mid, 0.08))
            effective_w = w * max(conf, 0.05)
            weighted_sum += score * effective_w
            weight_total += effective_w

            c = {
                "module_id": mid,
                "score": round(score, 4),
                "confidence": round(conf, 4),
                "weight": round(w, 4),
                "effective_weight": round(effective_w, 4),
                "contribution": round(score * effective_w, 4),
                "reason": ev.reason,
                "tags": list(ev.tags),
                "round_no": ev.round_no,
            }
            contribs.append(c)
            manifest["accepted"].append({
                "module_id": mid,
                "round_no": ev.round_no,
                "score": round(score, 4),
                "confidence": round(conf, 4),
                "reason": "accepted",
            })
            if ev.reason:
                reasons.append(ev.reason)

            # Hard veto from hazard / overload style modules
            if mid in ("A4_HAZARD", "A7_OVERLOAD") and score <= -0.75 and conf >= 0.4:
                veto = True
                veto_reason = ev.reason or f"{mid} hard veto"

        # Record missing / unwired configured modules explicitly in manifest
        critical_missing = False
        all_configured = set(self.weights.keys()) | set(CANONICAL_EVIDENCE_SCHEMA.keys())
        for mid in sorted(all_configured):
            if mid in seen_ids:
                continue
            spec = CANONICAL_EVIDENCE_SCHEMA.get(mid)
            if spec is not None and not spec.wired_in_live_manager:
                manifest["disabled"].append({"module_id": mid, "reason": "no_live_producer"})
            elif mid in self.weights:
                manifest["missing"].append({
                    "module_id": mid,
                    "critical": bool(spec.critical) if spec else False,
                    "reason": "not_supplied",
                })
                if spec is not None and spec.critical:
                    critical_missing = True

        action_score = (weighted_sum / weight_total) if weight_total > 1e-9 else 0.0
        action_score = max(-1.0, min(1.0, action_score))
        p_hat = _sigmoid(action_score * 2.2)  # Uncalibrated heuristic stretch — NOT proven P(>=2x)

        if require_critical and critical_missing:
            veto = True
            if not veto_reason:
                missing_crit = [m["module_id"] for m in manifest["missing"] if m.get("critical")]
                veto_reason = f"missing_critical_evidence:{','.join(missing_crit)}"

        if action_score <= self.veto_score:
            veto = True
            if not veto_reason:
                veto_reason = f"fused action_score={action_score:.3f} <= veto_threshold={self.veto_score}"

        if not reasons:
            reasons.append("[FUSION] neutral / insufficient evidence")

        res = FusionResult(
            action_score=action_score,
            p_hat=p_hat,
            reasons=reasons[:24],
            contributions=contribs,
            veto=veto,
            veto_reason=veto_reason,
            weights_used=dict(self.weights),
            timestamp=datetime.now(timezone.utc).isoformat(),
            shadow_mode=bool(self.shadow_mode),
            round_no=round_no,
            observed_through_round=round_no,
            target_event="crash>=2.0x",
            calibration_status="uncalibrated_sigmoid_heuristic",
            probability_semantics="uncalibrated_sigmoid_heuristic",
            manifest=manifest,
            critical_missing=critical_missing,
        )
        self.last_result = res
        if self.shadow_mode:
            logger.info(
                f"[ModuleFusion:shadow] score={action_score:.3f} p_hat={p_hat:.3f} "
                f"veto={veto} accepted={len(manifest['accepted'])} "
                f"missing={len(manifest['missing'])} stale={len(manifest['stale'])} "
                f"rejected={len(manifest['rejected'])}"
            )
        return res

    def to_decision_packet(self, policy: Optional[Any] = None, *, expected_round: Optional[int] = None) -> Dict[str, Any]:
        """Admit last_result through the explicit activation policy boundary."""
        raw = self.last_result.to_dict() if self.last_result is not None else None
        if policy is None and IntelligencePolicy is not None:
            policy = IntelligencePolicy(fusion_live_enabled=bool(self.enabled and not self.shadow_mode))
        if decision_fusion_packet is not None and policy is not None:
            return decision_fusion_packet(raw, policy, expected_round=expected_round)
        if not self.enabled or self.shadow_mode or raw is None:
            return {"enabled": False, "action_score": 0.0, "veto": False, "p_hat": None, "contributions": [], "reason": "fusion_shadow_only"}
        return raw

    # ---- helpers to build evidence from existing system objects ----

    @staticmethod
    def _extract_watermark(pkt: Dict[str, Any]) -> Optional[int]:
        for key in ("round_no", "observed_through_round", "observed_round", "last_round"):
            val = pkt.get(key)
            if val is not None and not isinstance(val, bool):
                try:
                    return int(val)
                except (TypeError, ValueError):
                    return None
        return None

    @staticmethod
    def evidence_from_spell(spell_packet: Dict[str, Any]) -> ModuleEvidence:
        stats = spell_packet.get("stats") if isinstance(spell_packet.get("stats"), dict) else {}
        wm = ModuleFusion._extract_watermark(spell_packet)
        if wm is None and stats:
            wm = ModuleFusion._extract_watermark(stats)
        return ModuleEvidence(
            module_id="A1_SPELL",
            score=float(spell_packet.get("score", 0.0) or 0.0),
            confidence=float(spell_packet.get("confidence", 0.0) or 0.0),
            reason=str(spell_packet.get("reason") or "[A1] spell"),
            tags=list(spell_packet.get("tags") or []),
            round_no=wm,
            extra={k: spell_packet.get(k) for k in (
                "would_inject", "would_lower_t", "suggested_t_floor", "inject_urgency", "stats"
            ) if k in spell_packet},
        )

    @staticmethod
    def evidence_from_hazard(hazard: Dict[str, Any]) -> ModuleEvidence:
        level = str(hazard.get("hazard_level", "NORMAL")).upper()
        score = 0.0
        if level in ("CRITICAL",):
            score = -0.95
        elif level in ("HIGH",):
            score = -0.7
        elif level in ("ELEVATED",):
            score = -0.35
        cov = float(hazard.get("capital_coverage_ratio", 999) or 999)
        if cov < 1.2:
            score = min(score, -0.6)
        return ModuleEvidence(
            module_id="A4_HAZARD",
            score=score,
            confidence=0.7 if level != "NORMAL" else 0.3,
            reason=f"[A4] hazard={level} cov={cov:.2f}",
            tags=[level],
            round_no=ModuleFusion._extract_watermark(hazard),
        )

    @staticmethod
    def evidence_from_trajectory(traj: Dict[str, Any]) -> ModuleEvidence:
        state = str(traj.get("state", "NORMAL")).upper()
        risk = float(traj.get("risk_score", 0.0) or 0.0)
        score = -min(1.0, risk)
        if state in ("CRITICAL", "EXTREME"):
            score = min(score, -0.8)
        return ModuleEvidence(
            module_id="A5_TRAJECTORY",
            score=score,
            confidence=0.55,
            reason=f"[A5] trajectory={state} risk={risk:.2f}",
            tags=[state],
            round_no=ModuleFusion._extract_watermark(traj),
        )

    @staticmethod
    def evidence_from_whale(whale_count: int = 0, whale_delta: int = 0) -> ModuleEvidence:
        # Soft confirm only — never strong alone
        score = 0.0
        if whale_count >= 2:
            score = 0.25
        elif whale_count >= 1:
            score = 0.12
        if whale_delta > 0:
            score = min(0.35, score + 0.1)
        return ModuleEvidence(
            module_id="A6_WHALE",
            score=score,
            confidence=0.35 if whale_count else 0.15,
            reason=f"[A6] whales={whale_count} Δ={whale_delta}",
            tags=["WHALE"] if whale_count else ["NO_WHALE"],
        )

    @staticmethod
    def evidence_from_overload(overload: Dict[str, Any]) -> ModuleEvidence:
        score = 0.0
        thr = float(overload.get("threshold", 0.85) or 0.85)
        val = float(overload.get("score", overload.get("overload", 0.0)) or 0.0)
        cluster = bool(overload.get("cluster", False))
        if val >= thr or cluster:
            score = -0.8
        elif val >= thr * 0.75:
            score = -0.4
        return ModuleEvidence(
            module_id="A7_OVERLOAD",
            score=score,
            confidence=0.6 if abs(score) > 0.3 else 0.25,
            reason=f"[A7] overload={val:.2f} thr={thr:.2f} cluster={cluster}",
            tags=["CLUSTER"] if cluster else [],
            round_no=ModuleFusion._extract_watermark(overload),
        )

    @staticmethod
    def evidence_from_nro(nro: Dict[str, Any]) -> ModuleEvidence:
        # NRO may expose mae, class, p_ge_2x
        p = float(nro.get("p_ge_2x", nro.get("prob_ge_2x", 0.5)) or 0.5)
        mae = float(nro.get("mae", 0.05) or 0.05)
        score = max(-1.0, min(1.0, (p - 0.5) * 2.0))
        conf = max(0.15, min(0.85, 1.0 - mae * 8.0))
        return ModuleEvidence(
            module_id="A3_NRO",
            score=score,
            confidence=conf,
            reason=f"[A3] NRO p_ge_2x={p:.3f} mae={mae:.4f}",
            tags=[str(nro.get("class", "NRO"))],
            round_no=ModuleFusion._extract_watermark(nro),
        )

    @staticmethod
    def evidence_from_gap_overdue(
        live_expected: Dict[str, Any],
        *,
        overdue_soft: float = 1.5,
        overdue_strong: float = 2.5,
    ) -> ModuleEvidence:
        """
        Soft Live/Expected flags for cold classes 5–8 and hot class 2.
        Positive score when a class is overdue (ratio high) — soft ± on p_hat only.
        Never a hard T override (memoryless spike proof).
        """
        cold = live_expected.get("cold") if isinstance(live_expected.get("cold"), dict) else {}
        hot = live_expected.get("hot") if isinstance(live_expected.get("hot"), dict) else {}
        max_ratio = 0.0
        best_tag = ""
        for k, meta in (cold or {}).items():
            try:
                r = float((meta or {}).get("live_expected_ratio", 0.0) or 0.0)
            except Exception:
                r = 0.0
            if r > max_ratio:
                max_ratio = r
                best_tag = f"C{k}"
        hot2_r = 0.0
        try:
            hot2_r = float((hot.get(2) or hot.get("2") or {}).get("live_expected_ratio", 0.0) or 0.0)
        except Exception:
            hot2_r = 0.0
        if hot2_r > max_ratio:
            max_ratio = hot2_r
            best_tag = "H2"

        score = 0.0
        conf = 0.25
        if max_ratio >= overdue_strong:
            score = min(0.55, 0.25 + 0.15 * (max_ratio - overdue_strong))
            conf = 0.55
        elif max_ratio >= overdue_soft:
            score = 0.18
            conf = 0.40
        elif 0 < max_ratio < 0.5:
            # recently seen class — mild caution only
            score = -0.08
            conf = 0.25

        return ModuleEvidence(
            module_id="A11_GAP_OVERDUE",
            score=score,
            confidence=conf,
            reason=f"[A11] gap L/E max={max_ratio:.2f}x tag={best_tag or 'none'}",
            tags=[best_tag] if best_tag else ["GAP_NEUTRAL"],
            extra={"live_expected": live_expected, "max_ratio": max_ratio},
        )

    @staticmethod
    def evidence_from_markov(
        current_cold: int,
        p_next1: float,
        *,
        threshold: float = 0.52,
    ) -> ModuleEvidence:
        """
        Soft Markov prior: after short cold, P(next streak length=1) ~55%.
        Maps only to size_mult soft hint — never skips full M cover.
        """
        p = max(0.0, min(1.0, float(p_next1 or 0.5)))
        c = int(current_cold or 0)
        score = 0.0
        conf = 0.30
        if c >= 2:
            # favorable near-break geometry
            if p >= threshold:
                score = min(0.40, (p - 0.5) * 2.0)
                conf = 0.50
            else:
                score = -0.10
                conf = 0.35
        return ModuleEvidence(
            module_id="A12_MARKOV",
            score=score,
            confidence=conf,
            reason=f"[A12] markov cold={c} P(next=1)={p:.3f}",
            tags=[f"COLD{c}"],
            extra={"p_next1": p, "current_cold": c, "size_hint": 1.0 if p >= threshold else 0.85},
        )



    @staticmethod
    def evidence_from_tail_renewal(packet: Dict[str, Any], z_soft: float = 1.0, z_strong: float = 1.75) -> "ModuleEvidence":
        """Soft score from high-mult inter-arrival z-scores. Never hard-veto."""
        try:
            zmax = float(packet.get("z_max", 0.0) or 0.0)
            due = bool(packet.get("due", False))
            theta = packet.get("due_theta")
            gap = packet.get("due_gap")
        except Exception:
            zmax, due, theta, gap = 0.0, False, None, None
        score = 0.0
        conf = 0.25
        reason = "tail_renewal neutral"
        if zmax >= z_strong:
            score = min(0.85, 0.35 + 0.25 * (zmax - z_strong))
            conf = min(0.85, 0.45 + 0.15 * (zmax - z_strong))
            reason = f"tail_due θ={theta} z={zmax:.2f} gap={gap}"
        elif zmax >= z_soft:
            score = 0.20
            conf = 0.40
            reason = f"tail_soft θ={theta} z={zmax:.2f} gap={gap}"
        elif zmax <= -1.0:
            score = -0.15
            conf = 0.35
            reason = f"tail_early z={zmax:.2f}"
        return ModuleEvidence(
            module_id="A13_TAIL_RENEWAL",
            score=float(score),
            confidence=float(conf),
            reason=reason,
            tags=["tail", "renewal", "soft"],
            extra={"z_max": zmax, "due": due, "theta": theta, "gap": gap},
        )


class GapMarkovTracker:
    """
    Online cold/hot run tracker for Live/Expected ratios and Markov soft prior.
    Additive; does not alter AGM T/M.
    """

    def __init__(self, config: Optional[Dict[str, Any]] = None):
        cfg = config or {}
        self.enabled = bool(cfg.get("enabled", True))
        self.threshold = float(cfg.get("cold_threshold", 2.0) or 2.0)
        self.cold_classes = [int(x) for x in (cfg.get("cold_classes") or [5, 6, 7, 8])]
        self.hot_classes = [int(x) for x in (cfg.get("hot_classes") or [2])]
        self.overdue_soft = float(cfg.get("overdue_soft", 1.5) or 1.5)
        self.overdue_strong = float(cfg.get("overdue_strong", 2.5) or 2.5)
        self.markov_p_thr = float(cfg.get("markov_p_next1_threshold", 0.52) or 0.52)
        self.theo_cold = dict(DEFAULT_THEO_COLD_GAP)
        for k, v in (cfg.get("theoretical_cold_gap") or {}).items():
            try:
                self.theo_cold[int(k)] = float(v)
            except Exception:
                pass
        self.theo_hot = dict(DEFAULT_THEO_HOT_GAP)
        for k, v in (cfg.get("theoretical_hot_gap") or {}).items():
            try:
                self.theo_hot[int(k)] = float(v)
            except Exception:
                pass
        self.n = 0
        self.current_cold = 0
        self.current_hot = 0
        self.cold_counts: Dict[int, int] = {}
        self.hot_counts: Dict[int, int] = {}
        self.last_seen_cold: Dict[int, int] = {}
        self.last_seen_hot: Dict[int, int] = {}
        self._transition_to_1: Dict[int, int] = {}  # cold_len -> times next was length 1
        self._transition_n: Dict[int, int] = {}
        self._prev_break_len: Optional[int] = None

    def update(self, crash: float, round_no: int = 0) -> None:
        if not self.enabled:
            return
        self.n += 1
        idx = int(round_no) if round_no else self.n
        try:
            cval = float(crash)
        except Exception:
            return
        if cval < self.threshold:
            if self.current_hot > 0:
                Lh = self.current_hot
                self.hot_counts[Lh] = self.hot_counts.get(Lh, 0) + 1
                self.last_seen_hot[Lh] = idx
                self.current_hot = 0
            self.current_cold += 1
        else:
            if self.current_cold > 0:
                Lc = self.current_cold
                self.cold_counts[Lc] = self.cold_counts.get(Lc, 0) + 1
                self.last_seen_cold[Lc] = idx
                # Markov: previous break → this break length relation is coarse;
                # track whether THIS completed cold length was 1 after a prior break
                if self._prev_break_len is not None:
                    prev = int(self._prev_break_len)
                    self._transition_n[prev] = self._transition_n.get(prev, 0) + 1
                    if Lc == 1:
                        self._transition_to_1[prev] = self._transition_to_1.get(prev, 0) + 1
                self._prev_break_len = Lc
                self.current_cold = 0
            self.current_hot += 1

    def live_expected_packet(self) -> Dict[str, Any]:
        cold: Dict[int, Dict[str, float]] = {}
        for k in self.cold_classes:
            theo = float(self.theo_cold.get(k, 2 ** (k + 2)))
            last = int(self.last_seen_cold.get(k, 0) or 0)
            live_gap = max(0, self.n - last) if last > 0 else 0
            ratio = (live_gap / theo) if theo > 1e-9 and last > 0 else 0.0
            cold[k] = {
                "live_gap": float(live_gap),
                "theoretical_gap": theo,
                "live_expected_ratio": round(ratio, 4),
                "count": int(self.cold_counts.get(k, 0)),
            }
        hot: Dict[int, Dict[str, float]] = {}
        for k in self.hot_classes:
            theo = float(self.theo_hot.get(k, 16.0))
            last = int(self.last_seen_hot.get(k, 0) or 0)
            live_gap = max(0, self.n - last) if last > 0 else 0
            ratio = (live_gap / theo) if theo > 1e-9 and last > 0 else 0.0
            hot[k] = {
                "live_gap": float(live_gap),
                "theoretical_gap": theo,
                "live_expected_ratio": round(ratio, 4),
                "count": int(self.hot_counts.get(k, 0)),
            }
        return {"cold": cold, "hot": hot, "n": self.n, "current_cold": self.current_cold}

    def p_next1(self, cold_len: Optional[int] = None) -> float:
        c = int(cold_len if cold_len is not None else self.current_cold)
        # Prefer online estimate when enough samples
        n = int(self._transition_n.get(c, 0) or 0)
        if n >= 12:
            return float(self._transition_to_1.get(c, 0)) / float(n)
        return float(DEFAULT_MARKOV_P_NEXT1.get(c, 0.50))

    def as_evidences(self) -> List[ModuleEvidence]:
        if not self.enabled:
            return []
        pkt = self.live_expected_packet()
        evs = [
            ModuleFusion.evidence_from_gap_overdue(
                pkt,
                overdue_soft=self.overdue_soft,
                overdue_strong=self.overdue_strong,
            ),
            ModuleFusion.evidence_from_markov(
                self.current_cold,
                self.p_next1(),
                threshold=self.markov_p_thr,
            ),
        ]
        return evs

    def size_mult_hint(self) -> float:
        p = self.p_next1()
        if self.current_cold >= 2 and p >= self.markov_p_thr:
            return 1.0
        if self.current_cold >= 2:
            return 0.85
        return 1.0


class TailRenewalTracker:
    """
    Inter-arrival tracker for extreme multipliers (renewal / 'harmonic' layer).
    Additive only — does not alter AGM T/M. Feeds fusion + P2-Hunter soft arm.
    """

    def __init__(self, config: Optional[Dict[str, Any]] = None):
        cfg = config or {}
        self.enabled = bool(cfg.get("enabled", True))
        self.thetas = [float(x) for x in (cfg.get("thetas") or [10.0, 20.0, 50.0])]
        self.z_soft = float(cfg.get("z_soft", 1.0) or 1.0)
        self.z_strong = float(cfg.get("z_strong", 1.75) or 1.75)
        self.min_samples = int(cfg.get("min_samples", 8) or 8)
        self.prior_mu = {10.0: 10.3, 20.0: 35.0, 50.0: 100.0}  # rough E[gap] anchors
        for k, v in (cfg.get("prior_mu") or {}).items():
            try:
                self.prior_mu[float(k)] = float(v)
            except Exception:
                pass
        self.n = 0
        self.last_idx: Dict[float, Optional[int]] = {t: None for t in self.thetas}
        self.gaps: Dict[float, List[float]] = {t: [] for t in self.thetas}
        self._last_packet: Dict[str, Any] = {}

    def update(self, crash: float, round_no: int = 0) -> Dict[str, Any]:
        if not self.enabled:
            return {}
        self.n += 1
        idx = int(round_no) if round_no else self.n
        try:
            cval = float(crash)
        except Exception:
            return self._last_packet
        for th in self.thetas:
            if cval >= th:
                prev = self.last_idx.get(th)
                if prev is not None and idx > prev:
                    gap = float(idx - prev)
                    hist = self.gaps.setdefault(th, [])
                    hist.append(gap)
                    if len(hist) > 500:
                        del hist[: len(hist) - 500]
                self.last_idx[th] = idx
        self._last_packet = self.packet(round_no=idx)
        return self._last_packet

    def _stats(self, th: float) -> Tuple[float, float, int]:
        hist = self.gaps.get(th) or []
        n = len(hist)
        if n >= self.min_samples:
            mu = sum(hist) / n
            var = sum((x - mu) ** 2 for x in hist) / max(1, n - 1)
            sig = math.sqrt(max(var, 1e-6))
            return mu, max(sig, 1.0), n
        mu = float(self.prior_mu.get(th, 20.0))
        return mu, max(mu * 0.5, 3.0), n

    def packet(self, round_no: int = 0) -> Dict[str, Any]:
        idx = int(round_no) if round_no else self.n
        zs = {}
        gaps = {}
        for th in self.thetas:
            prev = self.last_idx.get(th)
            gap = float(idx - prev) if prev is not None else None
            mu, sig, n = self._stats(th)
            if gap is None:
                z = 0.0
            else:
                z = (gap - mu) / sig
            zs[str(th)] = round(z, 3)
            gaps[str(th)] = None if gap is None else int(gap)
        z_max = max(zs.values()) if zs else 0.0
        due_theta = None
        due_gap = None
        for th in self.thetas:
            if zs.get(str(th), 0.0) >= self.z_soft:
                if due_theta is None or zs[str(th)] > zs.get(str(due_theta), -999):
                    due_theta = th
                    due_gap = gaps.get(str(th))
        pkt = {
            "z_max": float(z_max),
            "z_by_theta": zs,
            "gap_by_theta": gaps,
            "due": bool(z_max >= self.z_soft),
            "due_theta": due_theta,
            "due_gap": due_gap,
            "n": self.n,
            "z_soft": self.z_soft,
            "z_strong": self.z_strong,
        }
        self._last_packet = pkt
        return pkt

    def as_evidences(self) -> List[ModuleEvidence]:
        if not self.enabled:
            return []
        pkt = self._last_packet or self.packet()
        return [ModuleFusion.evidence_from_tail_renewal(pkt, self.z_soft, self.z_strong)]

    def hunter_due(self, z_min: Optional[float] = None) -> bool:
        z_min = float(z_min if z_min is not None else self.z_soft)
        pkt = self._last_packet or self.packet()
        return float(pkt.get("z_max", 0.0) or 0.0) >= z_min

