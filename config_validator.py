# -*- coding: utf-8 -*-
"""
Configuration Precedence, Contradiction & Invariant Validator (Issue #14).
==========================================================================
Pure Python stdlib (uses PyYAML when installed, otherwise a minimal
indentation-based YAML subset parser for `config_enhanced.yaml`).

Validates:
  - T/M cover rule invariants (`M >= max(6, hist_max_cold - T + 1)` vs `15 - T`)
  - Contradictions between comments/policy flags and numeric values:
      * `strategy.M` vs `strategy.base_M` vs `M_cover_rule`
      * `precision_intelligence.allow_upsize` vs `max_multiplier <= 1.0`
      * `intelligence.precision.size_mult_max` / `whale_size_mult` > 1.0
      * `intelligence.spell.shadow_mode` vs `apply_to_injector` / `apply_t_floor_hint`
      * `bot.start_bet_amount` vs `strategy.base_unit`
      * `intelligence.fusion.weights` sum and unwired/missing module IDs
      * `secondary_telegram.open_registration` safety check
  - Produces canonical `effective_config_hash` (SHA-256) and structured report.

Does NOT mutate `config_enhanced.yaml` silently.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
from dataclasses import asdict, dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from intelligence_policy import CANONICAL_EVIDENCE_SCHEMA, CRITICAL_MODULE_IDS

CONFIG_PRECEDENCE_ORDER = [
    "1_code_defaults",
    "2_config_enhanced_yaml",
    "3_persisted_runtime_state",
    "4_env_overrides",
    "5_authoritative_safety_invariants_hard_clamps",
]


@dataclass(frozen=True)
class ConfigFinding:
    finding_id: str
    severity: str  # "ERROR" | "WARN" | "INFO"
    path: str
    observed: str
    expected_or_conflict: str
    safe_default: str


@dataclass
class ConfigValidationReport:
    source_path: str
    effective_config_hash: str
    precedence_order: List[str] = field(default_factory=lambda: list(CONFIG_PRECEDENCE_ORDER))
    findings: List[ConfigFinding] = field(default_factory=list)
    effective_tm: Dict[str, Any] = field(default_factory=dict)
    valid: bool = True

    def to_dict(self) -> Dict[str, Any]:
        return {
            "source_path": self.source_path,
            "effective_config_hash": self.effective_config_hash,
            "precedence_order": self.precedence_order,
            "valid": self.valid,
            "error_count": sum(1 for f in self.findings if f.severity == "ERROR"),
            "warn_count": sum(1 for f in self.findings if f.severity == "WARN"),
            "effective_tm": self.effective_tm,
            "findings": [asdict(f) for f in self.findings],
        }


def _strip_yaml_comment(line: str) -> str:
    in_single = False
    in_double = False
    out = []
    for ch in line:
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif ch == "#" and not in_single and not in_double:
            break
        out.append(ch)
    return "".join(out).rstrip()


def _parse_scalar(raw: str) -> Any:
    s = raw.strip()
    if s == "" or s.lower() in ("null", "none", "~"):
        return None
    if s.lower() == "true":
        return True
    if s.lower() == "false":
        return False
    if (s.startswith('"') and s.endswith('"')) or (s.startswith("'") and s.endswith("'")):
        return s[1:-1]
    if s.startswith("[") and s.endswith("]"):
        inner = s[1:-1].strip()
        if not inner:
            return []
        return [_parse_scalar(part) for part in inner.split(",")]
    if re.fullmatch(r"[+-]?\d+", s):
        return int(s)
    if re.fullmatch(r"[+-]?(\d+\.\d*|\.\d+)([eE][+-]?\d+)?", s):
        return float(s)
    return s


def _minimal_yaml_load_safe(text: str) -> Dict[str, Any]:
    """Line-index safe minimal YAML loader (handles repeated blank/list lines cleanly)."""
    root: Dict[str, Any] = {}
    stack: List[Tuple[int, Any]] = [(-1, root)]
    lines = text.splitlines()
    n = len(lines)
    for i, raw_line in enumerate(lines):
        cleaned = _strip_yaml_comment(raw_line)
        if not cleaned.strip():
            continue
        indent = len(cleaned) - len(cleaned.lstrip(" "))
        stripped = cleaned.strip()

        while len(stack) > 1 and indent <= stack[-1][0]:
            stack.pop()
        parent = stack[-1][1]

        if stripped.startswith("- "):
            item_raw = stripped[2:].strip()
            if isinstance(parent, list):
                if ":" in item_raw and not item_raw.startswith(('"', "'")):
                    k, r = item_raw.split(":", 1)
                    d: Dict[str, Any] = {k.strip(): _parse_scalar(r)}
                    parent.append(d)
                    stack.append((indent, d))
                else:
                    parent.append(_parse_scalar(item_raw))
            continue

        if ":" not in stripped or not isinstance(parent, dict):
            continue
        key, rest = stripped.split(":", 1)
        key = key.strip()
        rest = rest.strip()
        if rest == "":
            container: Any = {}
            for j in range(i + 1, n):
                nc = _strip_yaml_comment(lines[j])
                if not nc.strip():
                    continue
                n_indent = len(nc) - len(nc.lstrip(" "))
                if n_indent > indent and nc.strip().startswith("- "):
                    container = []
                break
            parent[key] = container
            stack.append((indent, container))
        else:
            parent[key] = _parse_scalar(rest)
    return root


def load_yaml_config(path: str) -> Dict[str, Any]:
    with open(path, "r", encoding="utf-8") as f:
        text = f.read()
    try:
        import yaml  # type: ignore
        data = yaml.safe_load(text)
        return data if isinstance(data, dict) else {}
    except Exception:
        return _minimal_yaml_load_safe(text)


def compute_config_hash(cfg: Dict[str, Any]) -> str:
    canonical = json.dumps(cfg, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


def validate_config(
    cfg: Dict[str, Any],
    source_path: str = "<dict>",
    *,
    weights_path: Optional[str] = None,
) -> ConfigValidationReport:
    findings: List[ConfigFinding] = []
    strat = cfg.get("strategy") or {}
    bot = cfg.get("bot") or {}
    prec_i = cfg.get("precision_intelligence") or {}
    intel = cfg.get("intelligence") or {}
    spell = intel.get("spell") or {}
    fusion = intel.get("fusion") or {}
    prec = intel.get("precision") or {}
    tail_ren = intel.get("tail_renewal") or {}
    sec_tg = cfg.get("secondary_telegram") or {}
    cra = cfg.get("capital_risk_authority") or {}
    online = intel.get("online_learning") or {}

    # 1. T/M invariants & cover rule check
    T = int(strat.get("T", 5))
    M = int(strat.get("M", 10))
    base_M = strat.get("base_M")
    hist_max_cold = int(strat.get("hist_max_cold", 15))
    cover_rule_str = str(strat.get("M_cover_rule", ""))
    expected_m_plus1 = max(6, hist_max_cold - T + 1)
    expected_m_header = max(6, 15 - T)

    if base_M is not None and int(base_M) != M:
        findings.append(ConfigFinding(
            "CFG-TM-001", "WARN", "strategy.M vs strategy.base_M",
            f"M={M}, base_M={base_M}",
            f"M_cover_rule={cover_rule_str!r} yields {expected_m_plus1} at T={T}; header '15-T' yields {expected_m_header}",
            f"Use authoritative M=max(6, hist_max_cold - T + 1)={expected_m_plus1} until user locks policy",
        ))
    if M < expected_m_plus1:
        findings.append(ConfigFinding(
            "CFG-TM-002", "ERROR", "strategy.M",
            f"M={M} < required full-cover {expected_m_plus1} (hist_max_cold={hist_max_cold}, T={T})",
            f"strategy.M_cover_rule={cover_rule_str!r}",
            f"Require M >= {expected_m_plus1} for full historical cold-streak coverage",
        ))

    # 2. Stake unit mismatch
    start_bet = bot.get("start_bet_amount")
    base_unit = strat.get("base_unit")
    if start_bet is not None and base_unit is not None and float(start_bet) != float(base_unit):
        findings.append(ConfigFinding(
            "CFG-UNIT-001", "WARN", "bot.start_bet_amount vs strategy.base_unit",
            f"start_bet_amount={start_bet}, strategy.base_stake={strat.get('base_stake')}, strategy.base_unit={base_unit}",
            "Ambiguous whether base unit is 1.0 or 11.0 when computing ladder & scaling",
            "Treat bot.start_bet_amount as active start stake and strategy.base_unit as minimum unit divisor",
        ))

    # 3. Dampen-only vs upsize flags
    if prec_i.get("allow_upsize") is True and float(prec_i.get("max_multiplier", 1.0)) <= 1.0:
        findings.append(ConfigFinding(
            "CFG-SIZE-001", "WARN", "precision_intelligence.allow_upsize",
            f"allow_upsize=True with max_multiplier={prec_i.get('max_multiplier')}",
            "Header design lock states 'Precision modules: dampen-only'",
            "Enforce effective max_multiplier=1.0 (dampen-only)",
        ))
    if float(prec.get("size_mult_max", 1.0)) > 1.0 or float(prec.get("whale_size_mult", 1.0)) > 1.0:
        findings.append(ConfigFinding(
            "CFG-SIZE-002", "WARN", "intelligence.precision.size_mult_max / whale_size_mult",
            f"size_mult_max={prec.get('size_mult_max')}, whale_size_mult={prec.get('whale_size_mult')}",
            "Exceeds 1.0 despite dampen-only design lock in YAML header",
            "Clamp intelligence stake multipliers to <= 1.0 until explicitly approved",
        ))

    # 4. Spell shadow mode vs apply flags
    if spell.get("shadow_mode") is True and (spell.get("apply_to_injector") is True or spell.get("apply_t_floor_hint") is True):
        findings.append(ConfigFinding(
            "CFG-SHAD-001", "ERROR", "intelligence.spell",
            f"shadow_mode=True alongside apply_to_injector={spell.get('apply_to_injector')}, apply_t_floor_hint={spell.get('apply_t_floor_hint')}",
            "Shadow-only module must not alter injector or T-floor decisions",
            "IntelligencePolicy enforces shadow_mode > apply_* (spell_live_enabled=False)",
        ))

    # 5. Strict fusion registry, weight, critical-producer, shadow/live & persisted-overlay enforcement
    weights = fusion.get("weights")
    fusion_enabled = fusion.get("enabled", True) is True
    fusion_shadow = fusion.get("shadow_mode", True) is True

    if fusion_enabled:
        if not isinstance(weights, dict) or not weights:
            findings.append(ConfigFinding(
                "CFG-FUS-007", "ERROR", "intelligence.fusion.weights",
                f"weights={weights!r}",
                "Active fusion requires an explicit non-empty map of canonical wired modules",
                "Declare explicit weights for all wired active modules summing to 1.00",
            ))
        else:
            valid_wired_weights: Dict[str, float] = {}
            for raw_mid, raw_w in weights.items():
                mid = str(raw_mid).strip()
                spec = CANONICAL_EVIDENCE_SCHEMA.get(mid)
                if spec is None:
                    findings.append(ConfigFinding(
                        "CFG-FUS-004", "ERROR", f"intelligence.fusion.weights.{mid}",
                        f"Unknown module ID {mid!r} with weight={raw_w!r}",
                        "Every fusion weight key must exist in CANONICAL_EVIDENCE_SCHEMA",
                        f"Remove unknown module {mid!r} or register it with full provenance first",
                    ))
                    continue
                if not spec.wired_in_live_manager:
                    findings.append(ConfigFinding(
                        "CFG-FUS-002", "ERROR", f"intelligence.fusion.weights.{mid}",
                        f"Configured weight={raw_w!r} but module is not wired in live manager",
                        f"Canonical schema lists producer={spec.producer!r} as unwired/DISABLED",
                        f"Remove {mid} from active fusion weights until all wiring/provenance criteria pass",
                    ))
                if isinstance(raw_w, bool) or not isinstance(raw_w, (int, float)) or not math.isfinite(float(raw_w)) or float(raw_w) <= 0.0:
                    findings.append(ConfigFinding(
                        "CFG-FUS-005", "ERROR", f"intelligence.fusion.weights.{mid}",
                        f"Invalid weight={raw_w!r}",
                        "Every configured fusion weight must be a finite strictly positive number (> 0)",
                        f"Set a finite positive weight for {mid} or remove it from weights",
                    ))
                    continue
                if spec.wired_in_live_manager:
                    valid_wired_weights[mid] = float(raw_w)

            raw_numeric_sum = sum(
                float(v) for v in weights.values()
                if not isinstance(v, bool) and isinstance(v, (int, float)) and math.isfinite(float(v))
            )
            if not valid_wired_weights:
                findings.append(ConfigFinding(
                    "CFG-FUS-007", "ERROR", "intelligence.fusion.weights",
                    "0 valid wired positive-weight modules configured",
                    "Empty active fusion set cannot produce eligible decisions",
                    "Configure wired canonical modules summing to 1.00",
                ))
            if raw_numeric_sum <= 1e-9 or abs(raw_numeric_sum - 1.0) > 1e-3:
                findings.append(ConfigFinding(
                    "CFG-FUS-001", "ERROR", "intelligence.fusion.weights",
                    f"sum(weights)={round(raw_numeric_sum, 6)}",
                    "Configured fusion weights must sum exactly to 1.00 (tol=1e-3) with zero silent blending",
                    "Reconcile active wired canonical weights so they sum to 1.00",
                ))

            for crit_id in CRITICAL_MODULE_IDS:
                if crit_id not in valid_wired_weights:
                    findings.append(ConfigFinding(
                        "CFG-FUS-006", "ERROR", f"intelligence.fusion.weights.{crit_id}",
                        f"Critical module {crit_id} missing or invalid in active weights",
                        "Critical producers (A4_HAZARD, A7_OVERLOAD) must be configured with positive weight",
                        f"Add {crit_id} with a finite positive weight to intelligence.fusion.weights",
                    ))

            if tail_ren.get("enabled") is True and "A13_TAIL_RENEWAL" not in weights:
                findings.append(ConfigFinding(
                    "CFG-FUS-003", "ERROR", "intelligence.fusion.weights.A13_TAIL_RENEWAL",
                    "tail_renewal.enabled=True but A13_TAIL_RENEWAL absent from YAML fusion weights",
                    "Silent code-default injection of A13_TAIL_RENEWAL is forbidden",
                    "Explicitly declare A13_TAIL_RENEWAL in intelligence.fusion.weights or disable tail_renewal",
                ))

    # Shadow / live mismatch guards on fusion
    if fusion_shadow and (fusion.get("apply_to_decision") is True or fusion.get("apply_live") is True):
        findings.append(ConfigFinding(
            "CFG-FUS-008", "ERROR", "intelligence.fusion",
            f"shadow_mode=True alongside apply_to_decision={fusion.get('apply_to_decision')}, apply_live={fusion.get('apply_live')}",
            "Shadow-mode fusion must never activate live decision flags",
            "Keep apply_to_decision=False and apply_live=False while shadow_mode=True",
        ))
    mod_overrides = fusion.get("module_modes") or {}
    if isinstance(mod_overrides, dict):
        for raw_mid, raw_mode in mod_overrides.items():
            mid = str(raw_mid).strip()
            spec = CANONICAL_EVIDENCE_SCHEMA.get(mid)
            if str(raw_mode).upper() == "ACTIVE" and (spec is None or not spec.wired_in_live_manager):
                findings.append(ConfigFinding(
                    "CFG-FUS-008", "ERROR", f"intelligence.fusion.module_modes.{mid}",
                    f"module_mode=ACTIVE for unknown/unwired module {mid}",
                    "Unknown or unwired modules cannot be forced ACTIVE",
                    f"Set {mid} to DISABLED",
                ))
    if fusion_shadow and online.get("enabled") is True and online.get("shadow_mode") is not True:
        findings.append(ConfigFinding(
            "CFG-FUS-008", "ERROR", "intelligence.online_learning.shadow_mode",
            "online_learning.shadow_mode=False while fusion.shadow_mode=True",
            "Online learning cannot promote live weights while fusion is in shadow mode",
            "Keep intelligence.online_learning.shadow_mode=True",
        ))

    # Persisted weights overlay validation when present on disk
    eff_wpath = weights_path if weights_path is not None else "analysis_report/fusion_weights.json"
    if eff_wpath and os.path.isfile(eff_wpath):
        try:
            with open(eff_wpath, "r", encoding="utf-8") as wf:
                wdata = json.load(wf)
            from module_fusion import validate_persisted_weights_payload
            ok_ov, ov_errs, _ = validate_persisted_weights_payload(wdata)
            if not ok_ov:
                findings.append(ConfigFinding(
                    "CFG-FUS-009", "ERROR", eff_wpath,
                    "; ".join(ov_errs),
                    "Persisted fusion weights overlay failed schema/checksum/ID/bound validation",
                    "Quarantine or regenerate fusion_weights.json with schema_version=2 and valid checksum",
                ))
        except Exception as exc:
            findings.append(ConfigFinding(
                "CFG-FUS-009", "ERROR", eff_wpath,
                f"parse_error:{exc}",
                "Persisted fusion weights overlay is unreadable/corrupt JSON",
                "Remove or regenerate corrupt fusion_weights.json before release",
            ))

    # 6. Online learning auto-promotion guard
    if online.get("enabled") is True and online.get("shadow_mode") is not True:
        findings.append(ConfigFinding(
            "CFG-CAL-001", "WARN", "intelligence.online_learning.shadow_mode",
            "shadow_mode=False",
            "Online learning should remain shadow-only until OOS promotion criteria pass",
            "Keep shadow_mode=True and auto_promote=False",
        ))

    # 7. CRA active-sequence abort lock
    if cra.get("abort_active_on_high") is True:
        findings.append(ConfigFinding(
            "CFG-CRA-001", "ERROR", "capital_risk_authority.abort_active_on_high",
            "abort_active_on_high=True",
            "Design lock forbids aborting/shrinking M mid-sequence on HIGH risk",
            "Keep abort_active_on_high=False",
        ))

    # 8. Secondary Telegram open registration gate
    if sec_tg.get("open_registration") is True:
        findings.append(ConfigFinding(
            "CFG-SEC-001", "WARN", "secondary_telegram.open_registration",
            "open_registration=True",
            "Must be false with confirmed authorized user ID before enabling any Turbo command",
            "Set open_registration=False before Phase 3 command wiring",
        ))

    error_count = sum(1 for f in findings if f.severity == "ERROR")
    return ConfigValidationReport(
        source_path=source_path,
        effective_config_hash=compute_config_hash(cfg),
        findings=findings,
        effective_tm={
            "T": T,
            "M": M,
            "base_M": base_M,
            "hist_max_cold": hist_max_cold,
            "expected_M_plus1_rule": expected_m_plus1,
            "expected_M_header_rule": expected_m_header,
            "M_cover_rule": cover_rule_str,
        },
        valid=(error_count == 0),
    )


def main() -> int:
    parser = argparse.ArgumentParser(description="Validate config_enhanced.yaml contradictions and invariants")
    parser.add_argument("--config", default="config_enhanced.yaml", help="Path to YAML config file")
    parser.add_argument("--json", action="store_true", help="Emit JSON report")
    parser.add_argument("--strict", action="store_true", help="Exit non-zero if any ERROR findings exist")
    args = parser.parse_args()

    if not os.path.isfile(args.config):
        print(f"Config file not found: {args.config}")
        return 2
    cfg = load_yaml_config(args.config)
    rep = validate_config(cfg, source_path=args.config)
    if args.json:
        print(json.dumps(rep.to_dict(), indent=2))
    else:
        print(f"Config: {rep.source_path} | Hash: {rep.effective_config_hash} | Valid: {rep.valid}")
        print(f"Effective T/M: {rep.effective_tm}")
        for f in rep.findings:
            print(f"  [{f.severity}] {f.finding_id} ({f.path}): {f.observed} -> {f.safe_default}")
    return 1 if (args.strict and not rep.valid) else 0


if __name__ == "__main__":
    raise SystemExit(main())
