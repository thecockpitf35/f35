#!/usr/bin/env python3
"""
telegram_governor_handlers.py
=============================
Renderers and dispatcher for the Adaptive Governor's Telegram interface.

All renderers return plain text with Markdown formatting suitable for
Telegram. The dispatcher routes commands to the governor's methods and
returns the response text.

Usage in the bot's Telegram handler:
    from telegram_governor_handlers import handle_governor_command
    response = handle_governor_command(cmd, args, gov)
    if response:
        send_telegram_message(response)
"""

from datetime import datetime


# ============================================================================
# HELPERS
# ============================================================================
def _fmt_hours(h):
    if h is None:
        return "n/a"
    if h < 1:
        return f"{h*60:.0f}m"
    if h < 24:
        return f"{h:.1f}h"
    return f"{h/24:.2f}d"


def _fmt_rounds(r):
    if r is None:
        return "n/a"
    return f"{int(r):,}"


def _posture_emoji(posture):
    return {
        "BASELINE": "⚪",
        "DEFENSIVE": "🔴",
        "AGGRESSIVE": "🟢",
        "BOTH": "🟣",
    }.get(posture, "⚪")


# ============================================================================
# FULL STATUS
# ============================================================================
def render_full_status(snap, session_risk):
    m = snap["metrics"]
    f = snap["forecast"]
    ot = snap["observed_vs_theoretical"]
    csg = snap["csg"]
    hsg = snap["hsg"]
    sr = session_risk

    lines = []
    lines.append("*ADAPTIVE GOVERNOR STATUS*")
    lines.append("")
    pe = _posture_emoji(snap["posture"])
    lines.append(f"{pe} *Posture:* `{snap['posture']}`")
    mode_line = f"📍 *Mode:* `{snap['mode']}`"
    if snap["mode"] != "LIVE":
        mode_line += (f"  ({snap['warm_start_observed']}/"
                      f"{snap['warm_start_required']})")
    lines.append(mode_line)
    lines.append(f"🔢 *Round:* {snap['round_count']:,}")

    # Gates
    lines.append("")
    lines.append("*GATES:*")
    csg_status = "🔴 FIRED" if csg["fired"] else "⚪ silent"
    lines.append(f"  CSG: {csg_status}")
    if csg["fired"]:
        lines.append(f"       {csg['reason']}")
    hsg_status = "🟢 FIRED" if hsg["fired"] else "⚪ silent"
    lines.append(f"  HSG: {hsg_status}")
    if hsg["fired"]:
        lines.append(f"       {hsg['reason']}")

    # Cold forecast
    lines.append("")
    lines.append(f"*COLD FORECAST* (p_cold rolling = {m['p_cold_rolling']:.4f}, "
                 f"z = {ot['z_p_cold']:+.2f})")
    lines.append(f"  {ot['interpretation']}")
    for k in (8, 10, 13, 15):
        r = f.get(f"cold_{k}_rounds")
        h = f.get(f"cold_{k}_hours")
        if r is not None and h is not None:
            warn = "  ⚠️" if (k >= 13 and h < 66) else ""
            lines.append(f"  Class {k:>2}+: ~{_fmt_rounds(r)} rounds  "
                         f"(~{_fmt_hours(h)}){warn}")
    t13 = f.get("cold_13_hours")
    if t13 is not None:
        if t13 < 66:
            lines.append(f"  ⚠️ DEFENSE TRIGGER ARMED: {t13:.1f}h < 66h")
        else:
            lines.append(f"  Defense trigger: {t13:.1f}h vs 66h threshold")

    # Hot forecast
    lines.append("")
    lines.append(f"*HOT FORECAST* (q_2x = {m['q_2x_rolling']:.4f}, "
                 f"z = {ot['z_q_2x']:+.2f})")
    r = f.get("hot2x_5_rounds")
    h = f.get("hot2x_5_hours")
    if r is not None and h is not None:
        lines.append(f"  5x consec 2x+: ~{_fmt_rounds(r)} rounds  "
                     f"(~{_fmt_hours(h)})")
    r = f.get("hot5x_3_rounds")
    h = f.get("hot5x_3_hours")
    if r is not None and h is not None:
        lines.append(f"  3x consec 5x+: ~{_fmt_rounds(r)} rounds  "
                     f"(~{_fmt_hours(h)})")
    r = f.get("hot10x_2_rounds")
    h = f.get("hot10x_2_hours")
    if r is not None and h is not None:
        lines.append(f"  2x consec 10x+: ~{_fmt_rounds(r)} rounds  "
                     f"(~{_fmt_hours(h)})")

    # Risk scores
    lines.append("")
    lines.append(f"*RISK SCORES:*")
    lines.append(f"  Cold risk: `{m['cold_risk_score']:+.3f}` (threshold 1.500)")
    lines.append(f"  Hot risk:  `{m['hot_risk_score']:+.3f}` (threshold 1.500)")

    # Session risk
    lines.append("")
    lines.append(f"*SESSION RISK:*")
    lines.append(f"  Cumulative loss: `{sr['session_cumulative_loss']:+,.2f}` KES")
    lines.append(f"  Buffer used: `{sr['buffer_used_fraction']*100:.1f}%`")
    lines.append(f"  Buffer remaining: `{sr['buffer_remaining_kes']:,.2f}` KES")
    if sr["critical"]:
        lines.append(f"  ⚠️ *CRITICAL — approaching stop-loss*")
    elif sr["at_risk"]:
        lines.append(f"  ⚠️ Elevated risk")

    # Bankroll
    lines.append("")
    lines.append(f"*BANKROLL:* `{snap['bankroll']:,.2f}` KES")
    lines.append(f"*M_safe:* baseline={snap['m_safe_baseline']}, "
                 f"defensive={snap['m_safe_defensive']}")
    lines.append(f"*Active rate:* {snap['active_rate_per_hour']:.2f} rounds/hour")

    # Recent transitions
    if snap.get("recent_transitions"):
        lines.append("")
        lines.append(f"*RECENT TRANSITIONS:*")
        for t in snap["recent_transitions"][-3:]:
            if t.get("event") == "armed":
                lines.append(f"  R{t['round']:,}: ARMED")
            elif t.get("posture"):
                lines.append(f"  R{t['round']:,}: → {t['posture']}")

    return "\n".join(lines)


# ============================================================================
# POSTURE
# ============================================================================
def render_posture(snap):
    csg = snap["csg"]
    hsg = snap["hsg"]
    lines = [
        f"*POSTURE:* `{snap['posture']}`",
        "",
        f"*CSG:* {'🔴 FIRED' if csg['fired'] else '⚪ silent'}",
    ]
    if csg["fired"]:
        lines.append(f"  {csg['reason']}")
    lines.extend([
        f"  Fires: {csg['fire_count']}  Releases: {csg['release_count']}",
        f"  Forced: {csg['forced_release_count']}  Manual: {csg['manual_release_count']}",
        f"  Flapping cycles: {csg['recent_fire_release_cycles']}",
        f"  Fire sigma: {csg['fire_sigma_effective']:.2f}",
        f"  Cold threshold: {csg['cold_risk_threshold_effective']:.2f}",
        "",
        f"*HSG:* {'🟢 FIRED' if hsg['fired'] else '⚪ silent'}",
    ])
    if hsg["fired"]:
        lines.append(f"  {hsg['reason']}")
    lines.extend([
        f"  Fires: {hsg['fire_count']}  Releases: {hsg['release_count']}",
        f"  Forced: {hsg['forced_release_count']}  Manual: {hsg['manual_release_count']}",
        f"  Hot threshold: {hsg['hot_risk_threshold_effective']:.2f}",
    ])
    return "\n".join(lines)


# ============================================================================
# RISK SCORES
# ============================================================================
def render_risk(snap):
    m = snap["metrics"]
    ot = snap["observed_vs_theoretical"]
    lines = [
        f"*RISK SCORES*",
        "",
        f"Cold risk: `{m['cold_risk_score']:+.3f}` / 1.500",
        f"Hot risk:  `{m['hot_risk_score']:+.3f}` / 1.500",
        "",
        f"p_cold: {m['p_cold_rolling']:.4f}  z={ot['z_p_cold']:+.2f}",
        f"q_2x:   {m['q_2x_rolling']:.4f}  z={ot['z_q_2x']:+.2f}",
        f"q_5x:   {m['q_5x_rolling']:.4f}  z={ot['z_q_5x']:+.2f}",
        "",
        f"Log-MA Meso:  {m.get('log_ma_meso', 0.0):.4f} (z={m.get('z_log_crash_ma_meso', 0.0):+.2f})",
        f"Log-RSI:      {m.get('log_rsi', 50.0):.2f}",
        f"Loss Accel:   {m.get('session_loss_accel', 0.0):.3f}",
    ]
    traj = snap.get("composite_trajectory")
    if traj:
        lines.extend([
            "",
            f"*TRAJECTORY (Δ over {traj['rounds_diff']} rounds):*",
            f"  Cold: `{traj['cold_past']:+.3f}` → `{traj['cold_current']:+.3f}` (Δ `{traj['cold_delta']:+.3f}`)",
            f"  Hot:  `{traj['hot_past']:+.3f}` → `{traj['hot_current']:+.3f}` (Δ `{traj['hot_delta']:+.3f}`)",
        ])
    return "\n".join(lines)


# ============================================================================
# METRICS
# ============================================================================
def render_metrics(snap):
    m = snap["metrics"]
    lines = ["*RAW METRICS*", ""]
    for k in sorted(m.keys()):
        v = m[k]
        if isinstance(v, float):
            lines.append(f"`{k}`: {v:.4f}")
        else:
            lines.append(f"`{k}`: {v}")
    return "\n".join(lines)


# ============================================================================
# FULL FORECAST
# ============================================================================
def render_forecast(snap):
    f = snap["forecast"]
    m = snap["metrics"]
    sr_hint = (f"rolling p_cold = {m['p_cold_rolling']:.4f}  "
               f"active rate = {snap['active_rate_per_hour']:.1f}/hr")
    lines = [
        f"📈 *FULL EVENT FORECAST*",
        f"Round: {snap['round_count']:,}",
        f"{sr_hint}",
        "",
        "*COLD SIDE — time to next event:*",
    ]
    for k in (7, 8, 9, 10, 11, 12, 13, 14, 15):
        r = f.get(f"cold_{k}_rounds")
        h = f.get(f"cold_{k}_hours")
        if r is not None and h is not None:
            warn = "  ⚠️" if k == 13 else ""
            lines.append(f"  Class {k:>2}+: ~{_fmt_rounds(r):>8} rounds  "
                         f"(~{_fmt_hours(h):>7}){warn}")
    lines.append("")
    lines.append("*HOT SIDE — threshold 2x:*",)
    for k in (3, 5, 7, 10):
        r = f.get(f"hot2x_{k}_rounds")
        h = f.get(f"hot2x_{k}_hours")
        if r is not None and h is not None:
            lines.append(f"  {k:>2} consecutive: ~{_fmt_rounds(r):>8} rounds  "
                         f"(~{_fmt_hours(h)})")
    lines.append("")
    lines.append("*HOT SIDE — threshold 5x:*")
    for k in (2, 3, 5):
        r = f.get(f"hot5x_{k}_rounds")
        h = f.get(f"hot5x_{k}_hours")
        if r is not None and h is not None:
            lines.append(f"  {k:>2} consecutive: ~{_fmt_rounds(r):>8} rounds  "
                         f"(~{_fmt_hours(h)})")
    lines.append("")
    lines.append("*HOT SIDE — threshold 10x:*")
    for k in (2, 3):
        r = f.get(f"hot10x_{k}_rounds")
        h = f.get(f"hot10x_{k}_hours")
        if r is not None and h is not None:
            lines.append(f"  {k:>2} consecutive: ~{_fmt_rounds(r):>8} rounds  "
                         f"(~{_fmt_hours(h)})")
    return "\n".join(lines)


# ============================================================================
# NEXT COLD / HOT
# ============================================================================
def render_next_cold(snap):
    f = snap["forecast"]
    m = snap["metrics"]
    lines = [
        f"*NEXT COLD EVENT FORECAST*",
        f"p_cold rolling: `{m['p_cold_rolling']:.4f}`",
        "",
    ]
    for k in (7, 8, 9, 10, 11, 12, 13, 14, 15):
        r = f.get(f"cold_{k}_rounds")
        h = f.get(f"cold_{k}_hours")
        if r is not None and h is not None:
            lines.append(f"Class {k:>2}+: ~{_fmt_rounds(r):>8} rounds  "
                         f"(~{_fmt_hours(h):>7})")
    lines.append("")
    lines.append("Defense trigger: 66h to class-13")
    t13 = f.get("cold_13_hours")
    if t13 is not None:
        state = "🔴 BELOW — defense armed" if t13 < 66 else "⚪ above threshold"
        lines.append(f"Current: {t13:.1f}h — {state}")
    return "\n".join(lines)


def render_next_hot(snap):
    f = snap["forecast"]
    m = snap["metrics"]
    lines = [
        f"*NEXT HOT EVENT FORECAST*",
        f"q_2x: `{m['q_2x_rolling']:.4f}`  q_5x: `{m['q_5x_rolling']:.4f}`",
        "",
        "*Threshold 2x:*",
    ]
    for k in (3, 5, 7, 10):
        r = f.get(f"hot2x_{k}_rounds")
        h = f.get(f"hot2x_{k}_hours")
        if r is not None and h is not None:
            lines.append(f"  {k:>2} consecutive: ~{_fmt_rounds(r):>8} rounds  "
                         f"(~{_fmt_hours(h)})")
    lines.append("")
    lines.append("*Threshold 5x:*")
    for k in (2, 3, 5):
        r = f.get(f"hot5x_{k}_rounds")
        h = f.get(f"hot5x_{k}_hours")
        if r is not None and h is not None:
            lines.append(f"  {k:>2} consecutive: ~{_fmt_rounds(r):>8} rounds  "
                         f"(~{_fmt_hours(h)})")
    lines.append("")
    lines.append("*Threshold 10x:*")
    for k in (2, 3):
        r = f.get(f"hot10x_{k}_rounds")
        h = f.get(f"hot10x_{k}_hours")
        if r is not None and h is not None:
            lines.append(f"  {k:>2} consecutive: ~{_fmt_rounds(r):>8} rounds  "
                         f"(~{_fmt_hours(h)})")
    return "\n".join(lines)


# ============================================================================
# WARM START
# ============================================================================
def render_warm(snap):
    lines = [
        f"*WARM-START STATE*",
        f"Mode: `{snap['mode']}`",
        f"Observed: {snap['warm_start_observed']}",
        f"Required: {snap['warm_start_required']}",
        f"Armed: {snap['armed']}",
    ]
    if snap["mode"] != "LIVE":
        rem = snap["warm_start_required"] - snap["warm_start_observed"]
        rate = max(snap["active_rate_per_hour"], 1)
        lines.append(f"Remaining: {rem} rounds (~{rem/rate:.2f}h)")
    return "\n".join(lines)


# ============================================================================
# SESSION
# ============================================================================
def render_session(sr):
    return "\n".join([
        f"*SESSION RISK*",
        f"Cumulative loss: `{sr['session_cumulative_loss']:+,.2f}` KES",
        f"Stop-loss threshold: `{sr['stop_loss_threshold']:,.2f}` KES",
        f"Buffer used: `{sr['buffer_used_fraction']*100:.2f}%`",
        f"Buffer remaining: `{sr['buffer_remaining_kes']:,.2f}` KES",
        f"At risk: {sr['at_risk']}",
        f"Critical: {sr['critical']}",
    ])


# ============================================================================
# HISTORY / TRANSITIONS
# ============================================================================
def render_transitions(snap):
    lines = ["*RECENT TRANSITIONS*", ""]
    transitions = snap.get("recent_transitions", [])
    if not transitions:
        lines.append("(none)")
        return "\n".join(lines)
    for t in transitions:
        if t.get("event") == "armed":
            lines.append(f"R{t['round']:,}: ARMED")
        elif t.get("posture"):
            lines.append(f"R{t['round']:,}: → {t['posture']}")
    return "\n".join(lines)


# ============================================================================
# DISPATCHER
# ============================================================================
def handle_governor_command(cmd, args, gov):
    """
    cmd: string like "/status" or "/gov"
    args: list of strings after the command
    gov: AdaptiveGovernor instance
    Returns: response text, or None if not a governor command.
    """
    if gov is None:
        return None

    # Help
    if cmd in ("/gov", "/status") and args == ["help"]:
        return _help_text()

    # Status family
    if cmd in ("/status", "/gov") and not args:
        snap = gov.snapshot()
        sr = gov.session_risk_state()
        return render_full_status(snap, sr)
    if cmd == "/posture":
        return render_posture(gov.snapshot())
    if cmd == "/risk":
        return render_risk(gov.snapshot())
    if cmd == "/metrics":
        return render_metrics(gov.snapshot())
    if cmd == "/forecast":
        return render_forecast(gov.snapshot())
    if cmd == "/next_cold":
        return render_next_cold(gov.snapshot())
    if cmd == "/next_hot":
        return render_next_hot(gov.snapshot())
    if cmd == "/warm":
        return render_warm(gov.snapshot())
    if cmd == "/session":
        return render_session(gov.session_risk_state())
    if cmd == "/transitions":
        return render_transitions(gov.snapshot())

    # Control
    if cmd == "/gateway" and args == ["reset"]:
        return gov.cmd_gateway_reset()
    if cmd == "/csg" and args == ["release"]:
        return gov.cmd_csg_release()
    if cmd == "/hsg" and args == ["release"]:
        return gov.cmd_hsg_release()
    if cmd == "/csg" and args == ["on"]:
        return gov.cmd_csg_enable(True)
    if cmd == "/csg" and args == ["off"]:
        return gov.cmd_csg_enable(False)
    if cmd == "/hsg" and args == ["on"]:
        return gov.cmd_hsg_enable(True)
    if cmd == "/hsg" and args == ["off"]:
        return gov.cmd_hsg_enable(False)

    # /gov subcommands
    if cmd == "/gov" and args:
        sub = args[0]
        if sub == "on":
            gov.enabled = True
            return "Governor enabled"
        if sub == "off":
            gov.enabled = False
            gov.csg.manual_release()
            gov.hsg.manual_release()
            return "Governor disabled; both gates released"
        if sub == "set" and len(args) == 3:
            return gov.cmd_set_threshold(args[1], args[2])
        if sub == "persist":
            return gov.cmd_persist()
        if sub == "reset_cal":
            return gov.cmd_reset_calibration()
        if sub == "warmstart":
            rounds = int(args[1]) if len(args) > 1 else None
            return gov.cmd_force_warm_start(rounds)

    return None


def _help_text():
    return (
        "*ADAPTIVE GOVERNOR COMMANDS*\n"
        "\n"
        "*Status:*\n"
        "`/gov` or `/status` — full status\n"
        "`/posture` — posture and gate details\n"
        "`/risk` — risk scores\n"
        "`/metrics` — raw rolling metrics\n"
        "`/forecast` — full cold/hot forecast\n"
        "`/next_cold` — cold event forecast\n"
        "`/next_hot` — hot event forecast\n"
        "`/warm` — warm-start state\n"
        "`/session` — session risk state\n"
        "`/transitions` — recent posture changes\n"
        "\n"
        "*Control:*\n"
        "`/gateway reset` — release both gates\n"
        "`/csg release` — release CSG\n"
        "`/hsg release` — release HSG\n"
        "`/csg on|off` — enable/disable CSG\n"
        "`/hsg on|off` — enable/disable HSG\n"
        "`/gov on|off` — master enable/disable\n"
        "`/gov set <param> <value>` — set threshold\n"
        "`/gov persist` — save state\n"
        "`/gov reset_cal` — reset calibration\n"
        "`/gov warmstart [rounds]` — force WARM_START\n"
        "\n"
        "*Settable parameters:*\n"
        "  defense_trigger_hours\n"
        "  cold_risk_threshold\n"
        "  hot_target_hours\n"
        "  hot_risk_threshold\n"
        "  csg_fire_sigma\n"
        "  hsg_fire_sigma"
    )
