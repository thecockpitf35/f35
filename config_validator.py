# -*- coding: utf-8 -*-
"""
Configuration Precedence, Contradiction, Consumer & Invariant Validator (Issue #14+).
=====================================================================================
Pure Python stdlib (uses PyYAML when installed, otherwise a minimal
indentation-based YAML subset parser for `config_enhanced.yaml`).

Validates:
  - Type & range checks on safety-critical settings (dry_run, auto_bet, bankroll, stakes, T/M, drawdown)
  - T/M cover rule invariants (`M >= max(6, hist_max_cold - T + 1)` vs header `max(6, 15 - T)`)
  - Full T/M coverage & solvency matrix across `strategy.T_range` and NRO dynamic adjustments
  - Contradictions between comments/policy flags and numeric values:
      * `strategy.M` vs `strategy.base_M` vs `M_cover_rule` vs `bot.max_bet_amount`
      * `precision_intelligence.allow_upsize` vs `max_multiplier <= 1.0`
      * `intelligence.precision.size_mult_max` / `whale_size_mult` > 1.0
      * `intelligence.spell.shadow_mode` vs `apply_to_injector` / `apply_t_floor_hint`
      * `bot.start_bet_amount` vs `strategy.base_stake` vs `strategy.base_unit`
      * Duplicated top-level vs section settings (`browser.*`, `profit_target`, `stop_loss`, `data_dir`)
      * `intelligence.fusion.weights` sum and unwired/missing module IDs
      * P0 authority / shadow-isolation / missing-panel sim authorization / Telegram env readiness
  - Optional source-code consumer scan (`--audit-consumers`) listing zero-reference YAML keys
  - Emits BOTH raw YAML summary and effective runtime config after defaults & hard clamps
  - Produces canonical `effective_config_hash` (SHA-256[:16]) with secret redaction

Does NOT mutate `config_enhanced.yaml` silently.
"""
from __future__ import annotations

import argparse
import glob
import hashlib
import json
import math
import os
import re
from dataclasses import asdict, dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Tuple

from intelligence_policy import CANONICAL_EVIDENCE_SCHEMA, CRITICAL_MODULE_IDS

CONFIG_PRECEDENCE_ORDER = [
    "1_code_defaults",
    "2_config_enhanced_yaml",
    "3_persisted_runtime_state",
    "4_env_overrides",
    "5_authoritative_safety_invariants_hard_clamps",
]

TELEGRAM_ENV_VARS: Dict[str, Tuple[str, ...]] = {
    "primary_token": ("TELEGRAM_BOT_TOKEN",),
    "primary_chat_id": ("TELEGRAM_CHAT_ID",),
    "secondary_token": ("SECONDARY_TELEGRAM_BOT_TOKEN", "TELEGRAM_BOT_TOKEN_2"),
    "secondary_chat_id": ("SECONDARY_TELEGRAM_CHAT_ID", "TELEGRAM_CHAT_ID_2"),
    "broadcast_token": ("F35_BROADCAST_BOT_TOKEN",),
}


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
    tm_matrix: List[Dict[str, Any]] = field(default_factory=list)
    effective_runtime: Dict[str, Any] = field(default_factory=dict)
    raw_summary: Dict[str, Any] = field(default_factory=dict)
    unused_keys: List[str] = field(default_factory=list)
    valid: bool = True

    def to_dict(self) -> Dict[str, Any]:
        return {
            "source_path": self.source_path,
            "effective_config_hash": self.effective_config_hash,
            "precedence_order": self.precedence_order,
            "valid": self.valid,
            "error_count": sum(1 for f in self.findings if f.severity == "ERROR"),
            "warn_count": sum(1 for f in self.findings if f.severity == "WARN"),
            "info_count": sum(1 for f in self.findings if f.severity == "INFO"),
            "effective_tm": self.effective_tm,
            "tm_matrix": self.tm_matrix,
            "raw_summary": self.raw_summary,
            "effective_runtime": self.effective_runtime,
            "unused_keys": self.unused_keys,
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


def _scrub_secrets(obj: Any) -> Any:
    if isinstance(obj, dict):
        return {
            str(k): (
                "<redacted>"
                if any(w in str(k).lower() for w in ("token", "password", "secret", "api_key", "cookie")) and v
                else _scrub_secrets(v)
            )
            for k, v in obj.items()
        }
    if isinstance(obj, (list, tuple)):
        return [_scrub_secrets(x) for x in obj]
    return obj


def compute_config_hash(cfg: Dict[str, Any]) -> str:
    canonical = json.dumps(_scrub_secrets(cfg), sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


def _is_number(val: Any) -> bool:
    return not isinstance(val, bool) and isinstance(val, (int, float)) and math.isfinite(float(val))


def build_tm_solvency_matrix(
    *,
    hist_max_cold: int,
    t_range: Tuple[int, int],
    m_range: Tuple[int, int],
    cra_max_depth: int,
    start_stake: float,
    balance: float,
    max_bet_amount: float,
    base_T: int,
    base_M: int,
    nro_t_min: int = 0,
    nro_t_max: int = 0,
    nro_m_min: int = 0,
    nro_m_max: int = 0,
) -> List[Dict[str, Any]]:
    """Evaluate every T in t_range under both cover rules plus NRO extremes."""
    t_lo, t_hi = int(t_range[0]), int(t_range[1])
    m_lo, m_hi = int(m_range[0]), int(m_range[1])
    depth_cap = min(m_hi, int(cra_max_depth)) if cra_max_depth > 0 else m_hi
    rows: List[Dict[str, Any]] = []

    for t in range(t_lo, t_hi + 1):
        m_plus1 = max(m_lo, hist_max_cold - t + 1)
        m_hdr = max(m_lo, 15 - t)
        cost_plus1 = float(start_stake) * ((2 ** m_plus1) - 1)
        peak_plus1 = float(start_stake) * (2 ** (m_plus1 - 1))
        cost_hdr = float(start_stake) * ((2 ** m_hdr) - 1)
        peak_hdr = float(start_stake) * (2 ** (m_hdr - 1))
        rows.append({
            "T": t,
            "kind": "range_scan",
            "M_plus1_rule": m_plus1,
            "M_header_rule": m_hdr,
            "cost_plus1_kes": round(cost_plus1, 2),
            "peak_step_plus1_kes": round(peak_plus1, 2),
            "cost_header_kes": round(cost_hdr, 2),
            "peak_step_header_kes": round(peak_hdr, 2),
            "within_m_range_plus1": m_plus1 <= m_hi,
            "within_cra_depth_plus1": m_plus1 <= depth_cap,
            "balance_solvent_plus1": cost_plus1 <= float(balance) if balance > 0 else False,
            "max_bet_ok_plus1": peak_plus1 <= float(max_bet_amount) if max_bet_amount > 0 else False,
            "balance_solvent_header": cost_hdr <= float(balance) if balance > 0 else False,
            "max_bet_ok_header": peak_hdr <= float(max_bet_amount) if max_bet_amount > 0 else False,
        })

    # Include NRO extreme corners relative to (base_T, base_M)
    for dt in sorted({nro_t_min, 0, nro_t_max}):
        for dm in sorted({nro_m_min, 0, nro_m_max}):
            if dt == 0 and dm == 0:
                continue
            nt = max(t_lo, min(t_hi, base_T + dt))
            nm = max(m_lo, min(depth_cap, base_M + dm))
            cost = float(start_stake) * ((2 ** nm) - 1)
            peak = float(start_stake) * (2 ** (nm - 1))
            rows.append({
                "T": nt,
                "M": nm,
                "kind": f"nro_delta(dT={dt:+d},dM={dm:+d})",
                "covers_hist_max_cold": (nt + nm) >= (hist_max_cold + 1),
                "covers_header_15": (nt + nm) >= 15,
                "cost_kes": round(cost, 2),
                "peak_step_kes": round(peak, 2),
                "balance_solvent": cost <= float(balance) if balance > 0 else False,
                "max_bet_ok": peak <= float(max_bet_amount) if max_bet_amount > 0 else False,
            })
    return rows


def scan_unused_config_keys(
    cfg: Dict[str, Any],
    *,
    repo_root: str = ".",
    exclude_prefixes: Sequence[str] = ("test_",),
) -> List[str]:
    """Scan non-test Python files in repo_root for leaf YAML keys with zero text references."""
    py_files = [
        p for p in glob.glob(os.path.join(repo_root, "*.py"))
        if not os.path.basename(p).startswith(tuple(exclude_prefixes))
        and os.path.basename(p) not in ("config_validator.py", "analyze_data.py")
    ]
    corpus_parts: List[str] = []
    for p in py_files:
        try:
            with open(p, "r", encoding="utf-8", errors="ignore") as fh:
                corpus_parts.append(fh.read())
        except OSError:
            continue
    combined = "\n".join(corpus_parts)

    unused: List[str] = []

    def _walk(prefix: str, obj: Any) -> None:
        if isinstance(obj, dict):
            for k, v in obj.items():
                path = f"{prefix}.{k}" if prefix else str(k)
                if isinstance(v, dict):
                    _walk(path, v)
                else:
                    if str(k) not in combined:
                        unused.append(path)

    _walk("", cfg)
    return sorted(unused)


def compute_effective_runtime_view(cfg: Dict[str, Any], *, env: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
    """Resolve effective runtime settings after code defaults, YAML, env vars, and hard clamps."""
    env_map = env if env is not None else dict(os.environ)
    bot = cfg.get("bot") if isinstance(cfg.get("bot"), dict) else {}
    strat = cfg.get("strategy") if isinstance(cfg.get("strategy"), dict) else {}
    prec_i = cfg.get("precision_intelligence") if isinstance(cfg.get("precision_intelligence"), dict) else {}
    conf = cfg.get("confidence") if isinstance(cfg.get("confidence"), dict) else {}
    intel = cfg.get("intelligence") if isinstance(cfg.get("intelligence"), dict) else {}
    prec = intel.get("precision") if isinstance(intel.get("precision"), dict) else {}
    spell = intel.get("spell") if isinstance(intel.get("spell"), dict) else {}
    fusion = intel.get("fusion") if isinstance(intel.get("fusion"), dict) else {}
    online = intel.get("online_learning") if isinstance(intel.get("online_learning"), dict) else {}
    cra = cfg.get("capital_risk_authority") if isinstance(cfg.get("capital_risk_authority"), dict) else {}
    p2h = cfg.get("p2_hunter") if isinstance(cfg.get("p2_hunter"), dict) else {}
    ctrl = cfg.get("control") if isinstance(cfg.get("control"), dict) else {}
    tm_cfg = ctrl.get("tail_momentum") if isinstance(ctrl.get("tail_momentum"), dict) else {}
    sec_cfg = cfg.get("secondary_betting") if isinstance(cfg.get("secondary_betting"), dict) else {}

    chaos = cfg.get("chaos") if isinstance(cfg.get("chaos"), dict) else {}
    allow_upsize = (
        bool(conf.get("allow_upsize", False))
        and bool(chaos.get("allow_upsize", False))
        and bool(prec_i.get("allow_upsize", False))
    )
    raw_prec_max = float(prec.get("size_mult_max", 1.0) if _is_number(prec.get("size_mult_max")) else 1.0)
    raw_whale_mult = float(prec.get("whale_size_mult", 1.0) if _is_number(prec.get("whale_size_mult")) else 1.0)
    data_dir = str(env_map.get("F35_DATA_DIR") or cfg.get("data_dir") or bot.get("data_dir") or "round_data")

    tg_sources: Dict[str, str] = {}
    for label, names in TELEGRAM_ENV_VARS.items():
        src = "missing"
        for n in names:
            if (env_map.get(n) or "").strip():
                src = f"env:{n}"
                break
        if src == "missing":
            if label == "primary_token" and ((cfg.get("telegram") or {}).get("bot_token") or "").strip():
                src = "yaml:telegram.bot_token"
            elif label == "primary_chat_id" and str((cfg.get("telegram") or {}).get("chat_id") or "").strip():
                src = "yaml:telegram.chat_id"
            elif label == "secondary_token" and ((cfg.get("secondary_telegram") or {}).get("bot_token") or "").strip():
                src = "yaml:secondary_telegram.bot_token"
            elif label == "secondary_chat_id" and str((cfg.get("secondary_telegram") or {}).get("chat_id") or "").strip():
                src = "yaml:secondary_telegram.chat_id"
            elif label == "broadcast_token" and ((cfg.get("f35_cockpit_broadcast") or {}).get("bot_token") or "").strip():
                src = "yaml:f35_cockpit_broadcast.bot_token"
        tg_sources[label] = src

    missing_panel_auth = False
    if "dry_run_allow_missing_panel_sim" in bot:
        missing_panel_auth = bool(bot.get("dry_run_allow_missing_panel_sim"))
    elif "allow_missing_panel_sim" in sec_cfg:
        missing_panel_auth = bool(sec_cfg.get("allow_missing_panel_sim"))

    start_stake = float(
        bot.get("start_bet_amount")
        if _is_number(bot.get("start_bet_amount"))
        else (strat.get("base_stake") if _is_number(strat.get("base_stake")) else 1.0)
    )
    eff_t = int(strat.get("T", strat.get("base_T", 5))) if _is_number(strat.get("T", strat.get("base_T", 5))) else 5
    eff_m = int(strat.get("M", strat.get("base_M", 11))) if _is_number(strat.get("M", strat.get("base_M", 11))) else 11
    hist_cold = int(strat.get("hist_max_cold", 15)) if _is_number(strat.get("hist_max_cold")) else 15

    return {
        "dry_run": bool(bot.get("dry_run", True)),
        "live_mode_env_unlocked": str(env_map.get("F35_ALLOW_LIVE_MODE", "false")).lower() == "true",
        "auto_bet": bool(bot.get("auto_bet", False)),
        "virtual_balance_isolated": True,
        "allow_missing_secondary_panel_sim": missing_panel_auth,
        "start_bet_amount_effective": start_stake,
        "base_stake_raw": strat.get("base_stake"),
        "base_unit_raw": strat.get("base_unit"),
        "effective_T": eff_t,
        "effective_M": eff_m,
        "hist_max_cold": hist_cold,
        "precision_allow_upsize": allow_upsize,
        "precision_size_mult_max_effective": raw_prec_max if allow_upsize else min(1.0, raw_prec_max),
        "precision_whale_size_mult_effective": raw_whale_mult if allow_upsize else min(1.0, raw_whale_mult),
        "shadow_isolation": {
            "fusion_shadow_only": bool(fusion.get("shadow_mode", True)),
            "spell_shadow_only": bool(spell.get("shadow_mode", True)),
            "online_learning_shadow_only": bool(online.get("shadow_mode", True)),
            "hunter_a_shadow_only": bool(p2h.get("shadow_mode", True)),
            "hunter_b_shadow_only": bool(p2h.get("hunter_b_shadow_mode", True)),
            "tail_momentum_shadow_only": bool(tm_cfg.get("shadow_mode", True)),
            "cra_shadow_mode": bool(cra.get("shadow_mode", False)),
            "cra_abort_active_on_high": bool(cra.get("abort_active_on_high", False)),
        },
        "data_dir": data_dir,
        "p0_state_dir": os.path.join(data_dir, "p0_state"),
        "telegram_credential_sources": tg_sources,
    }


def validate_config(
    cfg: Dict[str, Any],
    source_path: str = "<dict>",
    *,
    weights_path: Optional[str] = None,
    check_consumers: bool = False,
    repo_root: str = ".",
) -> ConfigValidationReport:
    findings: List[ConfigFinding] = []
    strat = cfg.get("strategy") if isinstance(cfg.get("strategy"), dict) else {}
    bot = cfg.get("bot") if isinstance(cfg.get("bot"), dict) else {}
    browser = cfg.get("browser") if isinstance(cfg.get("browser"), dict) else {}
    ctrl = cfg.get("control") if isinstance(cfg.get("control"), dict) else {}
    prec_i = cfg.get("precision_intelligence") if isinstance(cfg.get("precision_intelligence"), dict) else {}
    intel = cfg.get("intelligence") if isinstance(cfg.get("intelligence"), dict) else {}
    spell = intel.get("spell") if isinstance(intel.get("spell"), dict) else {}
    fusion = intel.get("fusion") if isinstance(intel.get("fusion"), dict) else {}
    prec = intel.get("precision") if isinstance(intel.get("precision"), dict) else {}
    tail_ren = intel.get("tail_renewal") if isinstance(intel.get("tail_renewal"), dict) else {}
    sec_tg = cfg.get("secondary_telegram") if isinstance(cfg.get("secondary_telegram"), dict) else {}
    tg = cfg.get("telegram") if isinstance(cfg.get("telegram"), dict) else {}
    cra = cfg.get("capital_risk_authority") if isinstance(cfg.get("capital_risk_authority"), dict) else {}
    online = intel.get("online_learning") if isinstance(intel.get("online_learning"), dict) else {}
    p2h = cfg.get("p2_hunter") if isinstance(cfg.get("p2_hunter"), dict) else {}
    alerts = cfg.get("alerts") if isinstance(cfg.get("alerts"), dict) else {}
    cap_prot = cfg.get("capital_protection") if isinstance(cfg.get("capital_protection"), dict) else {}
    chaos = cfg.get("chaos") if isinstance(cfg.get("chaos"), dict) else {}
    drawdown = cfg.get("drawdown") if isinstance(cfg.get("drawdown"), dict) else {}
    kelly = cfg.get("kelly") if isinstance(cfg.get("kelly"), dict) else {}
    inj = cfg.get("injector") if isinstance(cfg.get("injector"), dict) else {}
    inj_intel = inj.get("intelligence") if isinstance(inj.get("intelligence"), dict) else {}
    backtest = cfg.get("backtest") if isinstance(cfg.get("backtest"), dict) else {}
    cold_mon = cfg.get("cold_monitor") if isinstance(cfg.get("cold_monitor"), dict) else {}
    t_pol = cfg.get("t_regime_policy") if isinstance(cfg.get("t_regime_policy"), dict) else {}

    # 0. Type & range validation on safety-critical keys (only when key is present)
    for sec_name, sec_dict, key_name, expected in (
        ("bot", bot, "dry_run", bool),
        ("bot", bot, "auto_bet", bool),
        ("bot", bot, "integer_stakes_only", bool),
        ("bot", bot, "dry_run_balance", "number"),
        ("bot", bot, "start_bet_amount", "number"),
        ("bot", bot, "min_stake", "number"),
        ("bot", bot, "max_bet_amount", "number"),
        ("strategy", strat, "T", "number"),
        ("strategy", strat, "M", "number"),
        ("strategy", strat, "base_stake", "number"),
        ("strategy", strat, "base_unit", "number"),
        ("capital_risk_authority", cra, "freeze_drawdown", "number"),
    ):
        if key_name in sec_dict and sec_dict[key_name] is not None:
            v = sec_dict[key_name]
            bad = (not isinstance(v, bool)) if expected is bool else (not _is_number(v))
            if bad:
                findings.append(ConfigFinding(
                    "CFG-TYPE-001", "ERROR", f"{sec_name}.{key_name}",
                    f"value={v!r} (type={type(v).__name__})",
                    f"Expected {'bool' if expected is bool else 'finite number'}",
                    f"Set {sec_name}.{key_name} to a valid {'boolean' if expected is bool else 'number'}",
                ))

    if "dry_run_balance" in bot and _is_number(bot["dry_run_balance"]) and float(bot["dry_run_balance"]) < 0:
        findings.append(ConfigFinding("CFG-RANGE-001", "ERROR", "bot.dry_run_balance", str(bot["dry_run_balance"]), "Must be >= 0", "Set a non-negative dry_run_balance"))
    if "min_stake" in bot and _is_number(bot["min_stake"]) and float(bot["min_stake"]) <= 0:
        findings.append(ConfigFinding("CFG-RANGE-001", "ERROR", "bot.min_stake", str(bot["min_stake"]), "Must be > 0", "Set min_stake >= 1.0"))
    if "start_bet_amount" in bot and _is_number(bot["start_bet_amount"]) and float(bot["start_bet_amount"]) <= 0:
        findings.append(ConfigFinding("CFG-RANGE-001", "ERROR", "bot.start_bet_amount", str(bot["start_bet_amount"]), "Must be > 0", "Set start_bet_amount >= min_stake"))
    if "freeze_drawdown" in cra and _is_number(cra["freeze_drawdown"]) and not (0.0 < float(cra["freeze_drawdown"]) <= 1.0):
        findings.append(ConfigFinding("CFG-RANGE-001", "ERROR", "capital_risk_authority.freeze_drawdown", str(cra["freeze_drawdown"]), "Must be in (0, 1]", "Set freeze_drawdown between 0.05 and 1.0"))
    if "p1_to_vault_fraction" in ctrl and _is_number(ctrl["p1_to_vault_fraction"]) and not (0.0 <= float(ctrl["p1_to_vault_fraction"]) <= 1.0):
        findings.append(ConfigFinding("CFG-RANGE-001", "ERROR", "control.p1_to_vault_fraction", str(ctrl["p1_to_vault_fraction"]), "Must be in [0, 1]", "Set p1_to_vault_fraction within [0, 1]"))

    # 1. T/M invariants, cover rule reconciliation & NRO dynamic range solvency matrix
    T = int(strat.get("T", 5)) if _is_number(strat.get("T", 5)) else 5
    M = int(strat.get("M", 10)) if _is_number(strat.get("M", 10)) else 10
    base_M = strat.get("base_M")
    hist_max_cold = int(strat.get("hist_max_cold", 15)) if _is_number(strat.get("hist_max_cold", 15)) else 15
    cover_rule_str = str(strat.get("M_cover_rule", ""))
    expected_m_plus1 = max(6, hist_max_cold - T + 1)
    expected_m_header = max(6, 15 - T)

    if T < 1 or M < 1:
        findings.append(ConfigFinding("CFG-RANGE-001", "ERROR", "strategy.T / strategy.M", f"T={T}, M={M}", "T and M must be >= 1", "Use positive integers for T and M"))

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

    header_has_legacy_15_minus_t = False
    if source_path and source_path not in ("<dict>", "synthetic") and os.path.isfile(source_path):
        try:
            with open(source_path, "r", encoding="utf-8") as _hf:
                _head = "".join(_hf.readline() for _ in range(20))
            if "15-T" in _head.replace(" ", "") and "15-T+1" not in _head.replace(" ", "") and "hist_max_cold-T+1" not in _head.replace(" ", ""):
                header_has_legacy_15_minus_t = True
        except OSError:
            pass
    if cover_rule_str and expected_m_plus1 != expected_m_header and (
        ("+ 1" not in cover_rule_str and "+1" not in cover_rule_str) or header_has_legacy_15_minus_t
    ):
        findings.append(ConfigFinding(
            "CFG-TM-003", "WARN", "header 'M=max(6,15-T)' vs strategy.M_cover_rule",
            f"At T={T}, legacy '15-T' yields M={expected_m_header}, canonical '+1' rule yields M={expected_m_plus1}",
            f"Rules conflict by 1 ladder step (cost doubles: 2^{expected_m_header}-1 vs 2^{expected_m_plus1}-1)",
            "Align YAML header comment and strategy.M_cover_rule to max(6, hist_max_cold - T + 1)",
        ))

    raw_t_rng = strat.get("T_range")
    t_range = (int(raw_t_rng[0]), int(raw_t_rng[1])) if isinstance(raw_t_rng, (list, tuple)) and len(raw_t_rng) == 2 else (T, T)
    raw_m_rng = strat.get("M_range")
    m_range = (int(raw_m_rng[0]), int(raw_m_rng[1])) if isinstance(raw_m_rng, (list, tuple)) and len(raw_m_rng) == 2 else (6, max(12, M))
    cra_max_depth = int(cra.get("max_sequence_depth", m_range[1])) if _is_number(cra.get("max_sequence_depth", m_range[1])) else m_range[1]
    start_bet_f = float(bot.get("start_bet_amount", strat.get("base_stake", 11.0))) if _is_number(bot.get("start_bet_amount", strat.get("base_stake", 11.0))) else 11.0
    bal_f = float(bot.get("dry_run_balance", 0.0)) if _is_number(bot.get("dry_run_balance", 0.0)) else 0.0
    max_bet_f = float(bot.get("max_bet_amount", 0.0)) if _is_number(bot.get("max_bet_amount", 0.0)) else 0.0
    nro_t_min = int(strat.get("nro_t_min", 0)) if _is_number(strat.get("nro_t_min", 0)) else 0
    nro_t_max = int(strat.get("nro_t_max", 0)) if _is_number(strat.get("nro_t_max", 0)) else 0
    nro_m_min = int(strat.get("nro_m_min", 0)) if _is_number(strat.get("nro_m_min", 0)) else 0
    nro_m_max = int(strat.get("nro_m_max", 0)) if _is_number(strat.get("nro_m_max", 0)) else 0

    tm_matrix = build_tm_solvency_matrix(
        hist_max_cold=hist_max_cold,
        t_range=t_range,
        m_range=m_range,
        cra_max_depth=cra_max_depth,
        start_stake=start_bet_f,
        balance=bal_f,
        max_bet_amount=max_bet_f,
        base_T=T,
        base_M=M,
        nro_t_min=nro_t_min,
        nro_t_max=nro_t_max,
        nro_m_min=nro_m_min,
        nro_m_max=nro_m_max,
    )

    if bal_f > 0 and "M" in strat:
        active_cost = start_bet_f * ((2 ** M) - 1)
        active_peak = start_bet_f * (2 ** (M - 1))
        if active_cost > bal_f:
            findings.append(ConfigFinding(
                "CFG-SOLV-001", "WARN", "strategy.M vs bot.dry_run_balance",
                f"T={T}, M={M}, start={start_bet_f} requires {active_cost:,.1f} KES > dry_run_balance={bal_f:,.1f} KES",
                f"Shortfall={active_cost - bal_f:,.1f} KES; note M=10 cost is {start_bet_f * 1023:,.1f} KES",
                "Either raise dry_run_balance, reduce start_bet_amount, or reconcile M=10 (15-T) vs M=11 (15-T+1)",
            ))
        if max_bet_f > 0 and active_peak > max_bet_f:
            findings.append(ConfigFinding(
                "CFG-SOLV-002", "WARN", "strategy.M vs bot.max_bet_amount",
                f"Step-{M} peak stake={active_peak:,.1f} KES > max_bet_amount={max_bet_f:,.1f} KES",
                "bot.max_bet_amount truncates the final recovery step of the configured M ladder",
                f"Align bot.max_bet_amount >= {active_peak:,.1f} KES (peak single step for start={start_bet_f}, M={M})",
            ))
        if inj.get("enabled") is True:
            _inj_start = float(inj.get("start_stake", 2.0)) if _is_number(inj.get("start_stake", 2.0)) else 2.0
            _inj_bets = int(inj.get("max_injection_bets", 4)) if _is_number(inj.get("max_injection_bets", 4)) else 4
            _inj_ref = float(inj.get("reference_total_capital", 2500.0)) if _is_number(inj.get("reference_total_capital", 2500.0)) else 2500.0
            _inj_scale = 1.0
            if inj.get("scale_with_balance") is True and _inj_ref > 0:
                _min_s = float(inj.get("min_scale", 0.5)) if _is_number(inj.get("min_scale", 0.5)) else 0.5
                _max_s = float(inj.get("max_scale", 4.0)) if _is_number(inj.get("max_scale", 4.0)) else 4.0
                _inj_scale = max(_min_s, min(_max_s, bal_f / _inj_ref))
            _inj_reserve = (_inj_start * _inj_scale) * ((2 ** max(1, _inj_bets)) - 1)
            _res_floor = float(cra.get("reserve_floor", bot.get("bare_min_balance", 0.0))) if _is_number(cra.get("reserve_floor", bot.get("bare_min_balance", 0.0))) else 0.0
            if active_cost + _inj_reserve + _res_floor > bal_f:
                findings.append(ConfigFinding(
                    "CFG-SOLV-003", "WARN", "strategy.M + injector reserve vs bot.dry_run_balance",
                    f"P1 ladder ({active_cost:,.1f}) + injector reserve ({_inj_reserve:,.1f}) + reserve_floor ({_res_floor:,.1f}) = {active_cost + _inj_reserve + _res_floor:,.1f} KES > dry_run_balance={bal_f:,.1f} KES",
                    "Injector capital reservation reduces effective bankroll cushion outside standalone P1 solvency",
                    "Lower start_bet_amount, raise dry_run_balance, or cap injector.max_scale/max_injection_bets",
                ))

    insolvent_ts = [r["T"] for r in tm_matrix if r.get("kind") == "range_scan" and not r.get("balance_solvent_plus1") and bal_f > 0]
    if insolvent_ts:
        findings.append(ConfigFinding(
            "CFG-TM-004", "WARN", "strategy.T_range vs M_cover_rule solvency",
            f"Under start={start_bet_f}, balance={bal_f:,.0f}, full-cover M(+1) is insolvent for T={insolvent_ts}",
            f"CRA max_sequence_depth={cra_max_depth}, M_range={list(m_range)}",
            "Block dynamic/NRO drops into insolvent T unless unit shrinks or bankroll covers full M",
        ))

    nro_uncovered = [r["kind"] for r in tm_matrix if str(r.get("kind", "")).startswith("nro_delta") and not r.get("covers_hist_max_cold")]
    if nro_uncovered:
        findings.append(ConfigFinding(
            "CFG-TM-005", "WARN", "strategy.nro_t_min/nro_m_min",
            f"NRO adjustments {nro_uncovered} yield T+M < hist_max_cold+1 ({hist_max_cold + 1})",
            "AuthoritativeTMPolicy clamps/raises T or M to preserve full cover when require_full_cover=true",
            "Keep require_full_cover=true so NRO cannot silently reduce combined cold-streak coverage",
        ))

    # 2. Stake unit mismatch
    start_bet = bot.get("start_bet_amount")
    base_stake = strat.get("base_stake")
    base_unit = strat.get("base_unit")
    if start_bet is not None and base_unit is not None and float(start_bet) != float(base_unit):
        findings.append(ConfigFinding(
            "CFG-UNIT-001", "WARN", "bot.start_bet_amount vs strategy.base_unit",
            f"start_bet_amount={start_bet}, strategy.base_stake={base_stake}, strategy.base_unit={base_unit}",
            "Ambiguous whether base unit is 1.0 or 11.0; live BettingManager reads bot.start_bet_amount (init) and strategy.base_stake (auto-scale), while strategy.base_unit is NOT consumed by runtime sizing",
            "Treat bot.start_bet_amount/strategy.base_stake as active start stake and strategy.base_unit as minimum unit divisor (or align to 11.0)",
        ))
    if start_bet is not None and base_stake is not None and float(start_bet) != float(base_stake):
        findings.append(ConfigFinding(
            "CFG-UNIT-002", "ERROR", "bot.start_bet_amount vs strategy.base_stake",
            f"start_bet_amount={start_bet} != strategy.base_stake={base_stake}",
            "Live init reads bot.start_bet_amount while auto-scale and backtest_a4 read strategy.base_stake",
            "Set bot.start_bet_amount and strategy.base_stake to identical values",
        ))

    if bot.get("auto_scale_stake") is True and _is_number(bot.get("max_start_stake")) and _is_number(start_bet):
        if float(bot["max_start_stake"]) <= float(start_bet) and int(bot.get("auto_scale_max_units", 1) or 1) > 1:
            findings.append(ConfigFinding(
                "CFG-SCALE-001", "WARN", "bot.auto_scale_stake vs bot.max_start_stake",
                f"auto_scale_stake=True, auto_scale_max_units={bot.get('auto_scale_max_units')}, max_start_stake={bot.get('max_start_stake')}, start_bet_amount={start_bet}",
                "Static max_start_stake cap conflicts with multi-unit auto-scaling headroom",
                "Either set auto_scale_stake=False (locked unit) or raise max_start_stake to intended ceiling",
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
            "Exceeds 1.0 despite dampen-only design lock in YAML header; runtime _compute_soft_knobs() clamps to <=1.0 when allow_upsize=false",
            "Set intelligence.precision.size_mult_max=1.0 and whale_size_mult=1.0 in config_enhanced.yaml",
        ))

    # 3b. Duplicated settings consistency checks
    dup_checks = [
        ("bot.daily_profit_target", bot.get("daily_profit_target"), "strategy.profit_target", strat.get("profit_target")),
        ("bot.max_daily_loss", bot.get("max_daily_loss"), "strategy.stop_loss", strat.get("stop_loss")),
        ("headless", cfg.get("headless"), "browser.headless", browser.get("headless")),
        ("game_url", cfg.get("game_url"), "browser.game_url", browser.get("game_url")),
        ("data_dir", cfg.get("data_dir"), "browser.data_dir", browser.get("data_dir")),
        ("data_dir", cfg.get("data_dir"), "bot.data_dir", bot.get("data_dir")),
        ("strategy.min_T", strat.get("min_T"), "strategy.T_range[0]", t_range[0] if isinstance(raw_t_rng, (list, tuple)) and len(raw_t_rng) == 2 else None),
        ("strategy.max_T", strat.get("max_T"), "strategy.T_range[1]", t_range[1] if isinstance(raw_t_rng, (list, tuple)) and len(raw_t_rng) == 2 else None),
        ("injector.trigger_min", inj.get("trigger_min"), "injector.intelligence.trigger_min", inj_intel.get("trigger_min")),
        ("injector.trigger_max", inj.get("trigger_max"), "injector.intelligence.trigger_max", inj_intel.get("trigger_max")),
        ("control.profit_retain_fraction", ctrl.get("profit_retain_fraction"), "control.p1_to_vault_fraction", ctrl.get("p1_to_vault_fraction")),
    ]
    for p1, v1, p2, v2 in dup_checks:
        if v1 is not None and v2 is not None and v1 != v2:
            findings.append(ConfigFinding(
                "CFG-DUP-001", "WARN", f"{p1} vs {p2}",
                f"{p1}={v1!r} != {p2}={v2!r}",
                "Duplicated configuration keys disagree",
                f"Consolidate or synchronize {p1} and {p2}",
            ))

    # 3c. Capital protection, chaos/soft-double, drawdown ordering, reserve floors, T floors, null & Kelly bounds
    _disable_rescale = bool(cap_prot.get("disable_profit_stake_rescaling", bot.get("disable_profit_stake_rescaling", True)))
    if _disable_rescale and (bot.get("auto_scale_stake") is True or bot.get("stake_scaling_enabled") is True):
        findings.append(ConfigFinding(
            "CFG-CAP-001", "WARN", "capital_protection.disable_profit_stake_rescaling",
            f"disable_profit_stake_rescaling=True while auto_scale_stake={bot.get('auto_scale_stake')}, stake_scaling_enabled={bot.get('stake_scaling_enabled')}",
            "Profit-milestone rescaling is suppressed when disable_profit_stake_rescaling=True (default in cockpit_config.py)",
            "Declare capital_protection explicitly and align bot.auto_scale_stake / stake_scaling_enabled with intent",
        ))

    _prio_m16 = bool(cap_prot.get("prioritize_m16_enabled", True))
    _m_target = int(cap_prot.get("m_target_default", 16)) if _is_number(cap_prot.get("m_target_default", 16)) else 16
    if _prio_m16 and _m_target > min(m_range[1], cra_max_depth):
        findings.append(ConfigFinding(
            "CFG-CAP-002", "WARN", "capital_protection.prioritize_m16_enabled",
            f"prioritize_m16_enabled=True (m_target_default={_m_target}) exceeds M_range[1]={m_range[1]} / CRA.max_sequence_depth={cra_max_depth}",
            "Adaptive M=16/17/18 default overrides configured M_range and CRA depth cap unless explicitly disabled",
            "Set capital_protection.prioritize_m16_enabled=false (or raise M_range, CRA.max_sequence_depth, and max_bet_amount)",
        ))

    if chaos.get("soft_double_enabled") is True:
        _req_net_pos = bool(cap_prot.get("require_net_positive_step_recovery", True))
        _clamp_pure = bool(prec_i.get("clamp_mid_ladder_to_pure_double", True))
        if chaos.get("enabled") is False or _req_net_pos or _clamp_pure:
            findings.append(ConfigFinding(
                "CFG-CHAOS-001", "WARN", "chaos.soft_double_enabled",
                f"soft_double_enabled=True with chaos.enabled={chaos.get('enabled')}, require_net_positive_step_recovery={_req_net_pos}, clamp_mid_ladder_to_pure_double={_clamp_pure}",
                "Soft-doubling conflicts with disabled chaos module, pure-double clamp, and net-positive recovery floor",
                "Set chaos.soft_double_enabled=false or disable conflicting recovery/clamp flags explicitly",
            ))

    _dd_thr = float(drawdown["threshold"]) if _is_number(drawdown.get("threshold")) else None
    _cra_elev = float(cra["elevated_drawdown"]) if _is_number(cra.get("elevated_drawdown")) else None
    _cra_high = float(cra["high_drawdown"]) if _is_number(cra.get("high_drawdown")) else None
    _cra_frz = float(cra["freeze_drawdown"]) if _is_number(cra.get("freeze_drawdown")) else None
    _ctrl_dd = float(ctrl["drawdown_threshold"]) if _is_number(ctrl.get("drawdown_threshold")) else None
    _sl_frac = (abs(float(strat["stop_loss"])) / bal_f) if (bal_f > 0 and _is_number(strat.get("stop_loss"))) else None
    _dd_bad = []
    if _cra_elev is not None and _cra_high is not None and _cra_elev > _cra_high:
        _dd_bad.append(f"elevated({_cra_elev}) > high({_cra_high})")
    if _cra_high is not None and _cra_frz is not None and _cra_high > _cra_frz:
        _dd_bad.append(f"high({_cra_high}) > freeze({_cra_frz})")
    if _dd_thr is not None and _cra_elev is not None and _dd_thr > _cra_elev:
        _dd_bad.append(f"drawdown.threshold({_dd_thr}) > elevated({_cra_elev})")
    if _sl_frac is not None and _cra_frz is not None and _sl_frac > _cra_frz + 1e-4:
        _dd_bad.append(f"|stop_loss|/bal({_sl_frac:.3f}) > freeze({_cra_frz})")
    if _ctrl_dd is not None and _cra_frz is not None and _ctrl_dd > _cra_frz + 1e-4:
        _dd_bad.append(f"control.drawdown_threshold({_ctrl_dd}) > freeze({_cra_frz})")
    if _dd_bad:
        findings.append(ConfigFinding(
            "CFG-DD-001", "WARN", "drawdown / CRA / stop_loss ordering",
            "; ".join(_dd_bad),
            "Drawdown thresholds across strategy, control, drawdown, and CRA are out of order",
            "Order: drawdown.threshold <= CRA.elevated <= CRA.high <= |stop_loss|/bal <= CRA.freeze",
        ))

    _bare_min = float(bot["bare_min_balance"]) if _is_number(bot.get("bare_min_balance")) else None
    _cra_res = float(cra["reserve_floor"]) if _is_number(cra.get("reserve_floor")) else None
    _inj_buf = float(inj["safety_buffer"]) if _is_number(inj.get("safety_buffer")) else None
    _res_bad = []
    if _bare_min is not None and _cra_res is not None and _cra_res < _bare_min:
        _res_bad.append(f"CRA.reserve_floor({_cra_res}) < bot.bare_min_balance({_bare_min})")
    if _bare_min is not None and _inj_buf is not None and _inj_buf < _bare_min:
        _res_bad.append(f"injector.safety_buffer({_inj_buf}) < bot.bare_min_balance({_bare_min})")
    if _res_bad:
        findings.append(ConfigFinding(
            "CFG-RES-001", "WARN", "reserve_floor / bare_min_balance / injector.safety_buffer",
            "; ".join(_res_bad),
            "Inconsistent balance reserve floors across subsystems",
            "Align capital_risk_authority.reserve_floor and injector.safety_buffer >= bot.bare_min_balance",
        ))

    _t_floors = {}
    if _is_number(strat.get("min_T")):
        _t_floors["strategy.min_T"] = int(strat["min_T"])
    if isinstance(raw_t_rng, (list, tuple)) and len(raw_t_rng) == 2:
        _t_floors["strategy.T_range[0]"] = int(raw_t_rng[0])
    _bt_t_rng = backtest.get("T_range")
    if isinstance(_bt_t_rng, (list, tuple)) and len(_bt_t_rng) == 2 and _is_number(_bt_t_rng[0]):
        _t_floors["backtest.T_range[0]"] = int(_bt_t_rng[0])
    if _is_number(cold_mon.get("min_safe_t")):
        _t_floors["cold_monitor.min_safe_t"] = int(cold_mon["min_safe_t"])
    if _is_number(t_pol.get("low_T_floor")):
        _t_floors["t_regime_policy.low_T_floor"] = int(t_pol["low_T_floor"])
    if _is_number(t_pol.get("hot_floor")):
        _t_floors["t_regime_policy.hot_floor"] = int(t_pol["hot_floor"])
    if len(set(_t_floors.values())) > 1:
        findings.append(ConfigFinding(
            "CFG-TM-006", "WARN", "T floor consistency",
            ", ".join(f"{k}={v}" for k, v in _t_floors.items()),
            "Conflicting minimum T floors across strategy, regime policy, backtest, and cold_monitor",
            "Align T floor values across all modules to one canonical floor",
        ))

    if "sec_target_max" in ctrl and ctrl["sec_target_max"] is None:
        findings.append(ConfigFinding(
            "CFG-CTRL-001", "WARN", "control.sec_target_max",
            "control.sec_target_max=null (silently falls back to 3.0 in cockpit_config.py)",
            "Implicit null fallback obscures effective Panel-2 multiplier ceiling",
            "Set control.sec_target_max to an explicit numeric ceiling (e.g. 3.0)",
        ))

    for _kk, _lo, _hi, _inc_lo in (
        ("fractional_kelly", 0.0, 0.5, False),
        ("edge_prior", 0.0, 0.5, True),
        ("edge_cap", 0.0, 0.5, False),
        ("baseline_hit_prob", 0.40, 0.55, True),
        ("ladder_coverage", 0.75, 1.0, True),
    ):
        if _kk in kelly and kelly[_kk] is not None and _is_number(kelly[_kk]):
            _kv = float(kelly[_kk])
            _ok = (_kv > _lo if not _inc_lo else _kv >= _lo) and (_kv <= _hi)
            if not _ok:
                findings.append(ConfigFinding(
                    "CFG-KELLY-001", "ERROR", f"kelly.{_kk}",
                    f"value={_kv}",
                    f"Expected {'(' if not _inc_lo else '['}{_lo}, {_hi}]",
                    f"Set kelly.{_kk} within safe bounds",
                ))

    _turbo = cfg.get("turbo")
    if isinstance(_turbo, dict):
        _t_bad = []
        _t_hmr = _turbo.get("hard_max_rounds")
        if _t_hmr is not None and (not _is_number(_t_hmr) or int(_t_hmr) < 1):
            _t_bad.append(f"hard_max_rounds={_t_hmr} (must be >= 1)")
        _t_hmw = _turbo.get("hard_max_wins")
        if _t_hmw is not None and (not _is_number(_t_hmw) or int(_t_hmw) < 1):
            _t_bad.append(f"hard_max_wins={_t_hmw} (must be >= 1)")
        _t_srp = _turbo.get("max_seq_ruin_prob")
        if _t_srp is not None and (not _is_number(_t_srp) or not (0.0 < float(_t_srp) <= 0.25)):
            _t_bad.append(f"max_seq_ruin_prob={_t_srp} (must be in (0, 0.25])")
        _t_wrp = _turbo.get("max_window_ruin_prob")
        if _t_wrp is not None and (not _is_number(_t_wrp) or not (0.0 < float(_t_wrp) <= 0.50)):
            _t_bad.append(f"max_window_ruin_prob={_t_wrp} (must be in (0, 0.50])")
        _t_mbf = _turbo.get("max_balance_frac")
        if _t_mbf is not None and (not _is_number(_t_mbf) or not (0.10 < float(_t_mbf) <= 0.95)):
            _t_bad.append(f"max_balance_frac={_t_mbf} (must be in (0.10, 0.95])")
        _t_dttl = _turbo.get("default_ttl_sec")
        _t_mttl = _turbo.get("max_ttl_sec")
        if _t_dttl is not None and _t_mttl is not None and _is_number(_t_dttl) and _is_number(_t_mttl):
            if not (30.0 <= float(_t_dttl) <= float(_t_mttl)):
                _t_bad.append(f"default_ttl_sec={_t_dttl} / max_ttl_sec={_t_mttl} (require 30 <= default <= max)")
        elif _t_dttl is not None and (not _is_number(_t_dttl) or float(_t_dttl) < 30.0):
            _t_bad.append(f"default_ttl_sec={_t_dttl} (must be >= 30)")
        elif _t_mttl is not None and (not _is_number(_t_mttl) or float(_t_mttl) < 30.0):
            _t_bad.append(f"max_ttl_sec={_t_mttl} (must be >= 30)")
        _t_dcp = _turbo.get("default_close_policy")
        if _t_dcp is not None and str(_t_dcp).upper() not in ("RESTORE", "STOP"):
            _t_bad.append(f"default_close_policy={_t_dcp} (must be RESTORE or STOP)")
        _t_iv = _turbo.get("intelligence_vetoes")
        if isinstance(_t_iv, dict):
            for _pk in ("block_on_cold_prob_c9", "block_on_cold_prob_c12"):
                _pv = _t_iv.get(_pk)
                if _pv is not None and (not _is_number(_pv) or not (0.0 <= float(_pv) <= 1.0)):
                    _t_bad.append(f"intelligence_vetoes.{_pk}={_pv} (must be in [0.0, 1.0])")
            _ss = _t_iv.get("block_on_spell_sigma")
            if _ss is not None and (not _is_number(_ss) or not (0.0 <= float(_ss) <= 10.0)):
                _t_bad.append(f"intelligence_vetoes.block_on_spell_sigma={_ss} (must be in [0.0, 10.0])")
            _hl = _t_iv.get("block_on_hazard_levels")
            if _hl is not None and not isinstance(_hl, (list, tuple)):
                _t_bad.append(f"intelligence_vetoes.block_on_hazard_levels must be a list")
        if _t_bad:
            findings.append(ConfigFinding(
                "CFG-TURBO-001", "ERROR", "turbo.*",
                "; ".join(_t_bad),
                "Invalid Turbo Engine safety bound, ruin cap, or window close configuration",
                "Keep finite window bounds, ruin caps in range, balance fraction <= 0.95, and 30 <= default_ttl_sec <= max_ttl_sec",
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
                if not _is_number(raw_w) or float(raw_w) <= 0.0:
                    findings.append(ConfigFinding(
                        "CFG-FUS-005", "ERROR", f"intelligence.fusion.weights.{mid}",
                        f"Invalid weight={raw_w!r}",
                        "Every configured fusion weight must be a finite strictly positive number (> 0)",
                        f"Set a finite positive weight for {mid} or remove it from weights",
                    ))
                    continue
                if spec.wired_in_live_manager:
                    valid_wired_weights[mid] = float(raw_w)

            raw_numeric_sum = sum(float(v) for v in weights.values() if _is_number(v))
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

    # 8. Secondary Telegram open registration & P0 / shadow / credential coverage info
    if sec_tg.get("open_registration") is True:
        findings.append(ConfigFinding(
            "CFG-SEC-001", "WARN", "secondary_telegram.open_registration",
            "open_registration=True",
            "Must be false with confirmed authorized user ID before enabling any Turbo command",
            "Set open_registration=False before Phase 3 command wiring",
        ))

    if p2h.get("enabled") is True and p2h.get("shadow_mode") is False and p2h.get("hunter_b_shadow_mode") is False:
        findings.append(ConfigFinding(
            "CFG-SHAD-002", "WARN", "p2_hunter",
            "Both Hunter A and Hunter B have shadow_mode=False",
            "Hunter B (20-50x) is designed to stay shadow-only until separately promoted",
            "Keep p2_hunter.hunter_b_shadow_mode=True",
        ))

    if alerts and "tail_risk_breaker_misses" in alerts and "tail_risk_breaker_misses" in strat:
        findings.append(ConfigFinding(
            "CFG-DUP-001", "WARN", "alerts.tail_risk_breaker_misses vs strategy.tail_risk_breaker_misses",
            f"alerts={alerts.get('tail_risk_breaker_misses')}, strategy={strat.get('tail_risk_breaker_misses')}",
            "Duplicated breaker threshold; runtime reads alerts.tail_risk_breaker_misses first",
            "Keep tail_risk_breaker_misses solely under alerts.*",
        ))

    effective_runtime = compute_effective_runtime_view(cfg)
    if tg.get("enabled") is True and effective_runtime["telegram_credential_sources"]["primary_token"] == "missing":
        findings.append(ConfigFinding(
            "CFG-TG-001", "INFO", "telegram.bot_token / TELEGRAM_BOT_TOKEN",
            "telegram.enabled=True with no token in env or YAML",
            "Expected in CI/local dry-run; health monitor will report MISCONFIGURED",
            "Supply TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID via local .env or OS env vars",
        ))

    unused_keys: List[str] = []
    if check_consumers:
        unused_keys = scan_unused_config_keys(cfg, repo_root=repo_root)
        if unused_keys:
            findings.append(ConfigFinding(
                "CFG-UNUSED-001", "INFO", "config_enhanced.yaml",
                f"{len(unused_keys)} leaf key(s) have zero references across non-test .py modules",
                "Candidates for documentation, wiring, or deprecation",
                f"Sample: {', '.join(unused_keys[:8])}",
            ))

    error_count = sum(1 for f in findings if f.severity == "ERROR")
    raw_summary = {
        "top_level_sections": sorted(cfg.keys()),
        "bot_dry_run": bot.get("dry_run"),
        "bot_start_bet_amount": bot.get("start_bet_amount"),
        "strategy_base_stake": strat.get("base_stake"),
        "strategy_base_unit": strat.get("base_unit"),
        "strategy_T": strat.get("T"),
        "strategy_M": strat.get("M"),
        "strategy_base_M": strat.get("base_M"),
        "precision_size_mult_max": prec.get("size_mult_max"),
        "precision_whale_size_mult": prec.get("whale_size_mult"),
        "max_bet_amount": bot.get("max_bet_amount"),
        "dry_run_balance": bot.get("dry_run_balance"),
    }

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
            "T_range": list(t_range),
            "M_range": list(m_range),
            "cra_max_sequence_depth": cra_max_depth,
        },
        tm_matrix=tm_matrix,
        effective_runtime=effective_runtime,
        raw_summary=raw_summary,
        unused_keys=unused_keys,
        valid=(error_count == 0),
    )


def main() -> int:
    parser = argparse.ArgumentParser(description="Validate config_enhanced.yaml contradictions and invariants")
    parser.add_argument("--config", default="config_enhanced.yaml", help="Path to YAML config file")
    parser.add_argument("--json", action="store_true", help="Emit JSON report")
    parser.add_argument("--strict", action="store_true", help="Exit non-zero if any ERROR findings exist")
    parser.add_argument("--audit-consumers", action="store_true", help="Scan non-test .py files for unreferenced config keys")
    args = parser.parse_args()

    if not os.path.isfile(args.config):
        print(f"Config file not found: {args.config}")
        return 2
    cfg = load_yaml_config(args.config)
    rep = validate_config(cfg, source_path=args.config, check_consumers=bool(args.audit_consumers))
    if args.json:
        print(json.dumps(rep.to_dict(), indent=2))
    else:
        print(f"Config: {rep.source_path} | Hash: {rep.effective_config_hash} | Valid: {rep.valid}")
        print(f"Effective T/M: {rep.effective_tm}")
        print(f"Effective Runtime: dry_run={rep.effective_runtime['dry_run']}, start={rep.effective_runtime['start_bet_amount_effective']}, "
              f"size_mult_max_eff={rep.effective_runtime['precision_size_mult_max_effective']}, "
              f"whale_size_mult_eff={rep.effective_runtime['precision_whale_size_mult_effective']}, "
              f"missing_panel_sim_auth={rep.effective_runtime['allow_missing_secondary_panel_sim']}")
        for f in rep.findings:
            print(f"  [{f.severity}] {f.finding_id} ({f.path}): {f.observed} -> {f.safe_default}")
        if args.audit_consumers and rep.unused_keys:
            print(f"Unused keys ({len(rep.unused_keys)}): {', '.join(rep.unused_keys)}")
    return 1 if (args.strict and not rep.valid) else 0


if __name__ == "__main__":
    raise SystemExit(main())
