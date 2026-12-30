#!/usr/bin/env python3
"""Lightweight live operations dashboard for the current cockpit state."""

from __future__ import annotations

import os
from datetime import datetime
from typing import Any

import dash
import plotly.graph_objects as go
from dash import Dash, Input, Output, State, dcc, html

from dashboard_focus import mark_active, recommended_poll_interval
from dashboard_server import build_state, read_rounds
from decision_contract import evaluate_dashboard_freshness
from feed_reliability import local_tz_label, utc_naive_to_local
from runtime_paths import PROJECT_ROOT
from security_manager import install_auth, loopback_host

PORT = int(os.environ.get("F35_CHART_LIVE_PORT", "8050"))
HOST = loopback_host(os.environ.get("F35_DASH_HOST", "127.0.0.1"))
REFRESH_MS = max(750, int(os.environ.get("F35_LIVE_DASH_REFRESH_MS", "1200")))
UNFOCUSED_REFRESH_MS = max(REFRESH_MS * 3, 3500)
_last_render_key: tuple[Any, ...] | None = None

COLORS = {
    "cyan": "#22d3ee",
    "green": "#34d399",
    "amber": "#fbbf24",
    "red": "#fb7185",
    "muted": "#94a3b8",
    "panel": "rgba(9, 16, 32, .82)",
    "border": "rgba(100, 116, 139, .35)",
}


def multiplier_value(record: dict[str, Any]) -> float | None:
    """Return a valid positive crash multiplier from a round record."""
    for key in ("crash_multiplier", "multiplier", "crash"):
        try:
            value = float(record.get(key))
        except (TypeError, ValueError):
            continue
        if value > 0:
            return value
    return None


def card(label: str, value: Any, note: str = "", color: str = COLORS["cyan"]):
    return html.Div(
        [
            html.Div(label.upper(), style={"fontSize": "11px", "fontWeight": "700", "letterSpacing": ".08em", "color": COLORS["muted"]}),
            html.Div(value, style={"fontSize": "25px", "fontWeight": "800", "color": color, "marginTop": "8px"}),
            html.Div(note, style={"fontSize": "11px", "color": COLORS["muted"], "marginTop": "6px"}),
        ],
        style={
            "background": COLORS["panel"],
            "border": f"1px solid {COLORS['border']}",
            "borderRadius": "12px",
            "padding": "16px 18px",
            "minWidth": "170px",
            "flex": "1",
            "backdropFilter": "blur(8px)",
        },
    )


app = Dash(
    __name__,
    assets_folder=str(PROJECT_ROOT / "assets"),
    assets_url_path="/assets",
    suppress_callback_exceptions=True,
    update_title=None,
)
app.title = "The Cockpit | Live Operations"
server = app.server
install_auth(server, service_name="live-operations", dashboard_port=int(os.environ.get("F35_DASH_PORT", "5000")))

if callable(getattr(server, "route", None)):
    @server.route("/assets/images/<path:filename>")
    @server.route("/src/assets/images/<path:filename>")
    def _serve_live_image(filename):
        from flask import send_from_directory, abort
        root_dir = os.path.dirname(os.path.abspath(__file__))
        for candidate in (
            os.path.join(root_dir, "src", "assets", "images"),
            os.path.join(root_dir, "public", "assets", "images"),
            os.path.join(root_dir, "dist", "assets", "images"),
        ):
            if os.path.isfile(os.path.join(candidate, filename)):
                return send_from_directory(candidate, filename)
        abort(404)

    @server.route("/assets/aistudio/<path:filename>")
    def _serve_live_aistudio_asset(filename):
        from flask import send_from_directory, abort
        root_dir = os.path.dirname(os.path.abspath(__file__))
        for candidate in (
            os.path.join(root_dir, "public", "assets", "aistudio"),
            os.path.join(root_dir, "dist", "assets", "aistudio"),
        ):
            if os.path.isfile(os.path.join(candidate, filename)):
                return send_from_directory(candidate, filename)
        if "badge" in filename.lower():
            for candidate in (
                os.path.join(root_dir, "src", "assets", "images"),
                os.path.join(root_dir, "public", "assets", "images"),
            ):
                if os.path.isfile(os.path.join(candidate, "f35_aviator_logo_1790611390286.jpg")):
                    return send_from_directory(candidate, "f35_aviator_logo_1790611390286.jpg")
        abort(404)

app.layout = html.Div(
    [
        dcc.Interval(id="live-refresh", interval=REFRESH_MS, n_intervals=0),
        dcc.Store(id="live-visibility-store", data={"visible": True, "focused": True, "seq": 0}),
        html.Div(id="live-visibility-sink", style={"display": "none"}),
        html.Header(
            [
                html.Div(
                    [
                        html.Img(
                            src="/assets/images/f35_aviator_logo_1790611390286.jpg",
                            alt="The Cockpit badge",
                            style={"height": "50px", "width": "50px", "objectFit": "cover", "borderRadius": "50%", "border": f"2px solid {COLORS['cyan']}"},
                        ),
                        html.Div(
                            [
                                html.H1("THE COCKPIT · LIVE OPERATIONS", style={"fontSize": "23px", "margin": "0", "letterSpacing": ".04em"}),
                                html.Div("Fast status, current signal, and recent round feed", style={"color": COLORS["muted"], "fontSize": "12px", "marginTop": "5px"}),
                            ],
                        ),
                    ],
                    style={"display": "flex", "alignItems": "center", "gap": "14px"},
                ),
                html.Div(id="feed-status", style={"fontSize": "12px", "fontWeight": "700", "color": COLORS["muted"]}),
            ],
            style={"display": "flex", "alignItems": "center", "justifyContent": "space-between", "gap": "20px", "flexWrap": "wrap", "padding": "22px 0"},
        ),
        html.Div(id="signal-card", style={"marginBottom": "14px"}),
        html.Div(id="ledger-card", style={"display": "flex", "gap": "12px", "flexWrap": "wrap", "marginBottom": "18px"}),
        html.Div(
            [
                html.Section(
                    [
                        html.H2("Recent rounds", style={"fontSize": "17px", "margin": "0 0 10px"}),
                        dcc.Graph(id="recent-graph", config={"displayModeBar": False}, style={"height": "390px"}),
                    ],
                    style={"background": COLORS["panel"], "border": f"1px solid {COLORS['border']}", "borderRadius": "12px", "padding": "14px", "flex": "2", "minWidth": "360px"},
                ),
                html.Section(
                    [
                        html.H2("Latest records", style={"fontSize": "17px", "margin": "0 0 10px"}),
                        html.Div(id="recent-table", style={"overflowX": "auto"}),
                    ],
                    style={"background": COLORS["panel"], "border": f"1px solid {COLORS['border']}", "borderRadius": "12px", "padding": "14px", "flex": "1", "minWidth": "300px"},
                ),
            ],
            style={"display": "flex", "gap": "14px", "flexWrap": "wrap"},
        ),
        html.Footer(
            "Read-only live view · A stale or missing signal is shown as WAIT. Banked reserve is included in total equity.",
            style={"color": COLORS["muted"], "fontSize": "11px", "padding": "18px 2px"},
        ),
    ],
    style={
        "minHeight": "100vh",
        "padding": "0 3vw 30px",
        "color": "#e2e8f0",
        "fontFamily": "Inter, Segoe UI, sans-serif",
        "backgroundColor": "#020617",
        "backgroundImage": "radial-gradient(circle at 50% 25%, rgba(14, 116, 144, 0.16), rgba(2, 6, 23, 0.96) 62%, rgba(2, 6, 23, 1) 100%)",
        "backgroundSize": "cover",
        "backgroundPosition": "center",
        "backgroundAttachment": "fixed",
    },
)


app.clientside_callback(
    f"""
    function(n) {{
        var hidden = Boolean(document.hidden);
        var focused = !hidden && document.hasFocus();
        if (!window.__f35LiveVisBound) {{
            window.__f35LiveVisBound = true;
            window.__f35LiveVisSeq = 0;
            var notify = function() {{
                window.__f35LiveVisSeq = (window.__f35LiveVisSeq || 0) + 1;
                var h = Boolean(document.hidden);
                var f = !h && document.hasFocus();
                try {{
                    var btn = document.getElementById('live-visibility-sink');
                    if (btn) btn.click();
                }} catch (e) {{}}
                return [h, h ? {UNFOCUSED_REFRESH_MS} : (f ? {REFRESH_MS} : {UNFOCUSED_REFRESH_MS})];
            }};
            document.addEventListener('visibilitychange', notify);
            window.addEventListener('focus', notify);
            window.addEventListener('blur', notify);
        }}
        var seq = window.__f35LiveVisSeq || 0;
        var nextInterval = hidden ? {UNFOCUSED_REFRESH_MS} : (focused ? {REFRESH_MS} : {UNFOCUSED_REFRESH_MS});
        var prev = window.__f35LiveLastVis || null;
        var visChanged = !prev || prev.visible !== !hidden || prev.focused !== focused || prev.seq !== seq;
        var ctrlChanged = !prev || prev.hidden !== hidden || prev.interval !== nextInterval;
        window.__f35LiveLastVis = {{visible: !hidden, focused: focused, seq: seq, hidden: hidden, interval: nextInterval}};
        var noUp = window.dash_clientside.no_update;
        return [
            ctrlChanged ? hidden : noUp,
            ctrlChanged ? nextInterval : noUp,
            visChanged ? {{visible: !hidden, focused: focused, seq: seq}} : noUp,
        ];
    }}
    """,
    Output("live-refresh", "disabled"),
    Output("live-refresh", "interval"),
    Output("live-visibility-store", "data"),
    Input("live-refresh", "n_intervals"),
    Input("live-visibility-sink", "n_clicks"),
)


@app.callback(
    Output("feed-status", "children"),
    Output("signal-card", "children"),
    Output("ledger-card", "children"),
    Output("recent-graph", "figure"),
    Output("recent-table", "children"),
    Input("live-refresh", "n_intervals"),
    Input("live-visibility-store", "data"),
)
def refresh_live_view(_n: int, vis_state: dict[str, Any] | None = None):
    global _last_render_key
    vis = vis_state if isinstance(vis_state, dict) else {}
    is_visible = bool(vis.get("visible", True))
    is_focused = bool(vis.get("focused", is_visible))
    mark_active("live", visible=is_visible, focused=is_focused)
    if not is_visible and _n and _n > 0:
        return (dash.no_update,) * 5
    try:
        state = build_state()
        account = state.get("account") or {}
        game = state.get("game") or {}
        betting_status = state.get("betting_status") or {}
        strategy = betting_status.get("strategy") or {}
        decision = state.get("decision") if isinstance(state.get("decision"), dict) else {}
        freshness = state.get("freshness") if isinstance(state.get("freshness"), dict) else evaluate_dashboard_freshness(
            data_source=str(state.get("data_source") or "unknown"),
            status_age_seconds=state.get("status_age_seconds"),
            signal_age_seconds=state.get("signal_age_seconds"),
            signal_stale_flag=bool(state.get("signal_stale", True)),
            status_stale_flag=bool(state.get("status_stale", True)),
            cache_stale=bool(state.get("cache_stale", False)),
            data_integrity=state.get("data_integrity") if isinstance(state.get("data_integrity"), dict) else {},
            decision=decision or None,
            status_data=betting_status,
            raw_p1_action=str(account.get("p1_action") or game.get("last_signal") or "WAIT"),
            raw_p2_action=str(account.get("p2_action") or "WAIT"),
        )
        health_state = str(freshness.get("health_state") or "OFFLINE")
        lifecycle_state = str(freshness.get("lifecycle_state") or "WAIT_BLOCKED")
        is_actionable = bool(freshness.get("actionable", False))
        dec_p1 = decision.get("panel1") if isinstance(decision.get("panel1"), dict) else {}
        dec_p2 = decision.get("panel2") if isinstance(decision.get("panel2"), dict) else {}
        action = str(freshness.get("effective_p1_action") or "WAIT").upper() if is_actionable else "WAIT"
        p2_action = str(freshness.get("effective_p2_action") or "WAIT").upper() if is_actionable else "WAIT"
        display_action = action if is_actionable else f"WAIT · {health_state}"
        action_color = COLORS["green"] if (is_actionable and action == "BET") else (COLORS["amber"] if health_state == "LIVE" else COLORS["red"])
        signal_age = state.get("signal_age_seconds")
        age_text = f"{float(signal_age):.1f}s old" if signal_age is not None else "age unavailable"
        age_bucket = int(float(signal_age) // 5) if signal_age is not None else -1
        blocking = list(freshness.get("blocking_reasons") or [])
        signal_reason = (
            str(decision.get("final_reason") or account.get("last_reason") or "Authoritative directive ready.")
            if is_actionable
            else ("; ".join(blocking[:2]) or f"Feed is {health_state} ({age_text}); BET directive suppressed.")
        )
        signal_stake = float(dec_p1.get("approved_stake") or account.get("p1_stake") or 0.0) if (is_actionable and action == "BET") else 0.0
        signal_target = float(dec_p1.get("target_multiplier") or account.get("p1_target") or 2.0)
        dec_id = str(decision.get("decision_id") or "—")
        comp_round = state.get("completed_round_number") or (state.get("last_round") or {}).get("round_number") or "—"
        targ_round = state.get("target_round_number") or decision.get("target_round_number") or "—"

        equity = float(account.get("total_equity", account.get("balance", 0.0)) or 0.0)
        banked = float(account.get("reserved_profits_banked", 0.0) or 0.0)
        wagerable = float(account.get("wagerable", max(0.0, equity - banked)) or 0.0)
        profit = float(strategy.get("profit", account.get("daily_profit", 0.0)) or 0.0)
        mode = "VIRTUAL" if account.get("dry_run", True) else "LIVE"
        last_round = state.get("last_round") or {}
        age = state.get("status_age_seconds")
        status_age_text = f"{float(age):.1f}s" if age is not None else "unknown"
        warning = state.get("accounting_warning")
        status_text = f"{health_state} · {lifecycle_state} · status {status_age_text} · refreshed {datetime.now().strftime('%H:%M:%S')}"
        if warning:
            status_text += f" · ACCOUNTING CHECK: {warning}"

        # Skip rebuilding heavy Plotly figure + table DOM when nothing changed.
        render_key = (
            display_action,
            p2_action,
            health_state,
            lifecycle_state,
            dec_id,
            comp_round,
            targ_round,
            round(signal_stake, 2),
            round(signal_target, 2),
            signal_reason,
            age_bucket if not is_actionable else 0,
            round(equity, 2),
            round(banked, 2),
            round(wagerable, 2),
            round(profit, 2),
            mode,
            last_round.get("round_number"),
            last_round.get("crash_multiplier"),
            state.get("total_rounds"),
            state.get("data_source"),
            warning,
        )
        try:
            trig_id = dash.callback_context.triggered_id
        except Exception:
            trig_id = None
        if _n and _n > 0 and trig_id != "live-visibility-store" and _last_render_key == render_key:
            return status_text, dash.no_update, dash.no_update, dash.no_update, dash.no_update
        _last_render_key = render_key

        signal_panel = html.Div(
            [
                html.Div(
                    f"AUTHORITATIVE DECISION · ID {dec_id} · COMPLETED #{comp_round} → TARGET #{targ_round}",
                    style={"fontSize": "11px", "letterSpacing": ".08em", "fontWeight": "700", "color": COLORS["muted"]},
                ),
                html.Div(
                    [
                        html.Span(f"P1: {display_action}", style={"fontSize": "28px", "fontWeight": "900", "color": action_color}),
                        html.Span(
                            f"  ·  stake {signal_stake:.2f} KES @ {signal_target:.2f}x" if (is_actionable and action == "BET") else f"  ·  {age_text}",
                            style={"fontSize": "14px", "color": "#cbd5e1"},
                        ),
                        html.Span(
                            f"  |  P2: {p2_action}" + (f" ({float(dec_p2.get('approved_stake') or 0):.2f} KES)" if (is_actionable and p2_action == "BET") else ""),
                            style={"fontSize": "13px", "color": "#c084fc", "fontWeight": "700"},
                        ),
                    ],
                    style={"marginTop": "7px"},
                ),
                html.Div(signal_reason, style={"fontSize": "12px", "color": COLORS["muted"], "marginTop": "7px"}),
            ],
            style={"background": COLORS["panel"], "border": f"1px solid {COLORS['border']}", "borderRadius": "12px", "padding": "16px 18px"},
        )

        ledger_cards = [
            card(f"{mode} total equity", f"{equity:,.2f} KES", "Includes the banked reserve below", COLORS["green"]),
            card("Banked reserve · subset", f"{banked:,.2f} KES", "Ring-fenced inside total equity", COLORS["amber"]),
            card("Available to wager", f"{wagerable:,.2f} KES", "Total equity minus banked reserve", COLORS["cyan"]),
            card("Session P/L", f"{profit:+,.2f} KES", "Engine session result", COLORS["green"] if profit >= 0 else COLORS["red"]),
        ]

        rounds = read_rounds(120)
        multipliers = []
        round_labels = []
        for idx, record in enumerate(rounds):
            value = multiplier_value(record)
            if value is None:
                continue
            multipliers.append(value)
            round_labels.append(record.get("round_number") or idx + 1)
        figure = go.Figure()
        if multipliers:
            bar_colors = [COLORS["green"] if value >= 2.0 else COLORS["red"] for value in multipliers]
            figure.add_bar(x=round_labels, y=multipliers, marker_color=bar_colors, hovertemplate="Round %{x}<br>%{y:.2f}x<extra></extra>")
        figure.add_hline(y=2.0, line_dash="dash", line_color=COLORS["amber"], annotation_text="2.00x")
        figure.update_layout(
            template="plotly_dark",
            paper_bgcolor="rgba(0,0,0,0)",
            plot_bgcolor="rgba(2,6,23,.7)",
            margin={"l": 38, "r": 20, "t": 12, "b": 45},
            xaxis_title="Round",
            yaxis_title="Crash multiplier",
            showlegend=False,
            uirevision="live-round-feed",
        )

        tz_lbl = local_tz_label()
        latest = []
        for record in reversed(rounds[-12:]):
            value = multiplier_value(record)
            if value is None:
                continue
            raw_ts = record.get("round_end_time") or record.get("timestamp") or ""
            local_dt = utc_naive_to_local(raw_ts) if raw_ts else None
            ts_display = local_dt.strftime("%Y-%m-%d %H:%M:%S") if local_dt is not None else (str(raw_ts) or "—")
            latest.append(html.Tr([
                html.Td(str(record.get("round_number", "—")), style={"padding": "7px 8px", "borderBottom": f"1px solid {COLORS['border']}"}),
                html.Td(f"{value:.2f}x", style={"padding": "7px 8px", "borderBottom": f"1px solid {COLORS['border']}", "color": COLORS["green"] if value >= 2 else COLORS["red"]}),
                html.Td(ts_display, style={"padding": "7px 8px", "borderBottom": f"1px solid {COLORS['border']}", "fontSize": "10px"}),
            ]))
        table = html.Table(
            [html.Thead(html.Tr([html.Th("Round", style={"textAlign": "left"}), html.Th("Result", style={"textAlign": "left"}), html.Th(f"Time ({tz_lbl})", style={"textAlign": "left"})])), html.Tbody(latest)],
            style={"borderCollapse": "collapse", "width": "100%"},
        )
        return status_text, signal_panel, ledger_cards, figure, table
    except Exception as exc:
        empty = go.Figure()
        return f"Telemetry read failed: {exc}", html.Div("WAIT · telemetry unavailable", style={"color": COLORS["red"]}), [], empty, html.Div("No records available.", style={"color": COLORS["muted"]})


if __name__ == "__main__":
    print(f"Live cockpit dashboard: http://{HOST}:{PORT} (refresh {REFRESH_MS} ms)")
    app.run(debug=False, host=HOST, port=PORT, threaded=True, use_reloader=False)

