#!/usr/bin/env python3
"""
test_dashboard_contract_and_freshness.py — Pure-stdlib regression, integration,
and performance micro-benchmark suite for the F-35 Cockpit Dashboard Audit,
Refinement & Launch Readiness work order.

Runs completely offline with Python 3.11+ stdlib only (no Flask/Dash/Plotly/YAML).
"""

from __future__ import annotations

import json
import os
import statistics
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path
from typing import Any, Dict, List, Optional

import decision_contract as dc

REPO_ROOT = Path(__file__).resolve().parent


class _FakeRequest:
    def __init__(self) -> None:
        self.path = "/"
        self.headers: Dict[str, str] = {}
        self.args: Dict[str, str] = {}
        self.method = "GET"
        self.remote_addr = "127.0.0.1"
        self._json: Dict[str, Any] = {}

    def get_json(self, force: bool = False, silent: bool = False) -> Dict[str, Any]:
        return dict(self._json)


class _FakeResponse:
    def __init__(self, body: Any, status: int = 200, mimetype: str = "text/plain", headers: Optional[Dict[str, str]] = None):
        self.body = body
        self.status = status
        self.mimetype = mimetype
        self.headers = dict(headers or {})


class _FakeFlaskApp:
    def __init__(self, *args, **kwargs):
        self.routes: Dict[str, Any] = {}
        self.after_request_fns: List[Any] = []

    def route(self, rule: str, **kwargs):
        def deco(fn):
            self.routes[rule] = fn
            return fn
        return deco

    def get(self, rule: str, **kwargs):
        return self.route(rule, **kwargs)

    def post(self, rule: str, **kwargs):
        return self.route(rule, **kwargs)

    def after_request(self, fn):
        self.after_request_fns.append(fn)
        return fn

    def before_request(self, fn):
        return fn


def _load_dashboard_server_stubbed(tmp_dir: Path):
    """Import dashboard_server pointed at an isolated temporary runtime directory."""
    saved = {
        k: sys.modules.get(k)
        for k in ("flask", "security_manager", "runtime_paths", "dashboard_server", "db_manager")
    }
    status_file = tmp_dir / "betting_status.json"
    signal_file = tmp_dir / "signal_state.json"
    rounds_file = tmp_dir / "round_data" / "all_rounds.jsonl"
    rounds_file.parent.mkdir(parents=True, exist_ok=True)
    rounds_file.write_text("", encoding="utf-8")

    fake_req = _FakeRequest()
    flask_mod = types.ModuleType("flask")
    flask_mod.Flask = _FakeFlaskApp
    flask_mod.Response = _FakeResponse
    flask_mod.request = fake_req
    flask_mod.jsonify = lambda obj: _FakeResponse(obj, 200, "application/json")
    flask_mod.send_from_directory = lambda d, f: _FakeResponse(f"{d}/{f}", 200, "text/html")
    flask_mod.stream_with_context = lambda gen: gen

    sec_mod = types.ModuleType("security_manager")
    sec_events: List[Dict[str, Any]] = []
    sec_mod.ROLE_PERMISSIONS = {"ceo": ["*"], "supervisor": ["read"], "user": ["read"]}
    sec_mod.allowed_roles = lambda *roles: (lambda fn: fn)
    sec_mod.audit_event = lambda user, role, action, details=None: sec_events.append(
        {"user": user, "role": role, "action": action, "details": details or {}}
    )
    sec_mod.audit_records = lambda limit=100: list(sec_events[-limit:])
    sec_mod.current_user = lambda: {"username": "tester", "role": "ceo"}
    sec_mod.deactivate_user = lambda username: True
    sec_mod.install_auth = lambda *a, **kw: None
    sec_mod.list_users = lambda: []
    sec_mod.loopback_host = lambda h: "127.0.0.1"
    sec_mod.provision_user = lambda *a, **kw: {"username": "tester"}
    sec_mod.user_count = lambda: 1

    rp_mod = types.ModuleType("runtime_paths")
    rp_mod.PROJECT_ROOT = tmp_dir
    rp_mod.config_path = lambda: tmp_dir / "config_enhanced.yaml"
    rp_mod.load_local_env = lambda: None
    rp_mod.rounds_path = lambda: rounds_file
    rp_mod.status_path = lambda name, **kw: tmp_dir / name

    # Minimal in-memory db_manager stub for /api/rounds POST isolation test
    db_mod = types.ModuleType("db_manager")

    class _FakeDB:
        def __init__(self) -> None:
            self.ingested: List[Dict[str, Any]] = []

        def get_health_status(self) -> Dict[str, Any]:
            return {"status": "ok", "canonical_rounds": len(self.ingested), "parity_status": "ok"}

        def get_round_count(self) -> int:
            return len(self.ingested)

        def get_rounds(self, limit: int = 50):
            return list(self.ingested[-limit:]) if limit else list(self.ingested)

        def ingest_round(self, rec: Dict[str, Any], assign_round_number: bool = True, **kwargs):
            rn = rec.get("round_number") or (len(self.ingested) + 1)
            out = dict(rec, round_number=rn)
            self.ingested.append(out)
            return {"accepted": True, "round_number": rn, "record": out}

    fake_db = _FakeDB()
    db_mod.RoundDatabaseManager = lambda *a, **kw: fake_db
    db_mod.get_db_manager = lambda *a, **kw: fake_db
    db_mod.get_integrity_status = lambda *a, **kw: {
        "status": "ok",
        "source_of_truth": "sqlite_db_manager",
        "canonical_rounds": len(fake_db.ingested),
        "db_jsonl_in_sync": True,
        "parity_status": "ok",
    }
    db_mod.get_round_count = lambda *a, **kw: len(fake_db.ingested)
    db_mod.get_rounds = lambda limit=50, **kw: fake_db.get_rounds(limit=limit)
    db_mod.ingest_round = lambda rec, **kw: fake_db.ingest_round(rec, **kw)

    sys.modules["flask"] = flask_mod
    sys.modules["security_manager"] = sec_mod
    sys.modules["runtime_paths"] = rp_mod
    sys.modules["db_manager"] = db_mod
    sys.modules.pop("dashboard_server", None)

    old_env = {
        "F35_STATUS_FILE": os.environ.get("F35_STATUS_FILE"),
        "F35_SIGNAL_PATH": os.environ.get("F35_SIGNAL_PATH"),
        "F35_ALLOW_TEST_ROUND_INGEST": os.environ.get("F35_ALLOW_TEST_ROUND_INGEST"),
    }
    os.environ["F35_STATUS_FILE"] = str(status_file)
    os.environ["F35_SIGNAL_PATH"] = str(signal_file)
    os.environ["F35_ALLOW_TEST_ROUND_INGEST"] = "true"

    import importlib
    ds = importlib.import_module("dashboard_server")

    def restore() -> None:
        for k, v in old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        for k, v in saved.items():
            if v is None:
                sys.modules.pop(k, None)
            else:
                sys.modules[k] = v

    return ds, fake_req, fake_db, sec_events, status_file, signal_file, restore


class TestDecisionContract(unittest.TestCase):
    def test_snapshot_schema_hash_causality_and_latency(self) -> None:
        now = 1_700_000_100.0
        snap = dc.build_authoritative_decision_snapshot(
            completed_round_number=500,
            target_round_number=0,  # auto-derives 501
            last_crash_multiplier=1.42,
            crash_detected_epoch=now - 0.185,
            dry_run=True,
            auto_bet_enabled=True,
            lifecycle_state="DECISION_READY",
            authorization_stage="FINAL_MANUAL_DIRECTIVE",
            panel1={"action": "BET", "approved_stake": 4.0, "target_multiplier": 2.0, "step": 2, "max_step": 8, "authorized": True},
            panel2={"action": "WAIT", "approved_stake": 0.0, "target_multiplier": 2.5, "shadow_only": True},
            hunter={"action": "ARMED", "state": "ARMED", "tier": "B", "score": 0.81, "shadow": True},
            now_ts=now,
        )
        self.assertEqual(snap["schema_version"], dc.SCHEMA_VERSION)
        self.assertEqual(snap["completed_round_number"], 500)
        self.assertEqual(snap["target_round_number"], 501)
        self.assertTrue(snap["decision_id"].startswith("F35-R501-"))
        self.assertEqual(snap["integrity_hash"], dc.compute_decision_integrity_hash(snap))
        self.assertAlmostEqual(snap["crash_to_publish_ms"], 185.0, delta=0.2)
        self.assertEqual(snap["panel1"]["action"], "BET")
        self.assertEqual(snap["panel1"]["approved_stake"], 4.0)
        self.assertEqual(snap["panel2"]["action"], "WAIT")
        self.assertEqual(snap["panel2"]["approved_stake"], 0.0)
        self.assertTrue(snap["shadow_status"]["fusion_shadow_only"])
        self.assertTrue(snap["shadow_status"]["hunter_shadow_only"])

    def test_fail_safe_blocks_unauthorized_or_evaluating_bet(self) -> None:
        now = 1_700_000_200.0
        # Unauthorized BET -> WAIT
        s1 = dc.build_authoritative_decision_snapshot(
            completed_round_number=10,
            lifecycle_state="DECISION_READY",
            panel1={"action": "BET", "approved_stake": 8.0, "authorized": False},
            panel2={"action": "BET", "approved_stake": 2.0, "authorized": True, "shadow_only": True},
            now_ts=now,
        )
        self.assertEqual(s1["panel1"]["action"], "WAIT")
        self.assertEqual(s1["panel1"]["approved_stake"], 0.0)
        self.assertEqual(s1["panel2"]["action"], "WAIT")
        self.assertEqual(s1["panel2"]["approved_stake"], 0.0)

        # EVALUATING_NEXT_ROUND BET -> WAIT
        s2 = dc.build_authoritative_decision_snapshot(
            completed_round_number=10,
            lifecycle_state="EVALUATING_NEXT_ROUND",
            panel1={"action": "BET", "approved_stake": 8.0, "authorized": True},
            now_ts=now,
        )
        self.assertEqual(s2["panel1"]["action"], "WAIT")
        self.assertEqual(s2["panel1"]["approved_stake"], 0.0)

    def test_consistency_validator_catches_tamper_expiry_and_contradictions(self) -> None:
        now = 1_700_000_300.0
        valid = dc.build_authoritative_decision_snapshot(
            completed_round_number=100,
            target_round_number=101,
            dry_run=True,
            lifecycle_state="DECISION_READY",
            panel1={"action": "BET", "approved_stake": 2.0, "authorized": True},
            now_ts=now,
        )
        status_ok = {"dry_run": True, "last_signal": "BET", "decision": {"decision_id": valid["decision_id"], "created_at_utc": valid["created_at_utc"]}}
        r_ok = dc.validate_decision_consistency(valid, status_data=status_ok, now_ts=now + 2.0)
        self.assertTrue(r_ok["consistent"])
        self.assertFalse(r_ok["expired"])

        # Tampered stake invalidates hash
        tampered = json.loads(json.dumps(valid))
        tampered["panel1"]["approved_stake"] = 999.0
        r_tamper = dc.validate_decision_consistency(tampered, now_ts=now + 1.0)
        self.assertFalse(r_tamper["consistent"])
        self.assertIn("decision_integrity_hash_mismatch", r_tamper["issues"])

        # Bad causality
        bad_round = dc.build_authoritative_decision_snapshot(
            completed_round_number=100, target_round_number=100, now_ts=now
        )
        r_round = dc.validate_decision_consistency(bad_round, now_ts=now + 1.0)
        self.assertTrue(any("invalid_round_causality" in x for x in r_round["issues"]))

        # Expired TTL
        r_exp = dc.validate_decision_consistency(valid, now_ts=now + 25.0)
        self.assertTrue(r_exp["expired"])
        self.assertFalse(r_exp["consistent"])

        # Cross-file contradiction: status WAIT vs decision BET & dry_run mismatch
        status_bad = {
            "dry_run": False,
            "last_signal": "WAIT",
            "decision": {"decision_id": "OTHER-ID", "created_at_utc": dc.utc_now_iso()},
        }
        r_bad = dc.validate_decision_consistency(valid, status_data=status_bad, now_ts=now + 1.0)
        self.assertFalse(r_bad["consistent"])
        self.assertIn("execution_mode_mismatch_between_decision_and_status", r_bad["issues"])
        self.assertIn("contradictory_p1_directive:status=WAIT|decision=BET", r_bad["issues"])
        self.assertTrue(any("decision_id_mismatch" in x for x in r_bad["issues"]))


class TestFreshnessPolicy(unittest.TestCase):
    def _fresh_decision(self, now: float, p1_act: str = "BET", p2_act: str = "WAIT", lc: str = "DECISION_READY"):
        return dc.build_authoritative_decision_snapshot(
            completed_round_number=40,
            target_round_number=41,
            lifecycle_state=lc,
            panel1={"action": p1_act, "approved_stake": 2.0 if p1_act == "BET" else 0.0, "authorized": p1_act == "BET"},
            panel2={"action": p2_act, "approved_stake": 1.0 if p2_act == "BET" else 0.0, "authorized": p2_act == "BET"},
            now_ts=now,
        )

    def test_all_six_health_states_and_fail_safe(self) -> None:
        now = time.time()
        dec = self._fresh_decision(now, p1_act="BET", p2_act="BET")
        st_live = {"dry_run": True, "last_signal": "BET", "decision": dec, "fusion": {"operating_mode": "SHADOW"}, "hunter": {"shadow": True}}

        # LIVE + actionable (advisory shadow sources must NOT block)
        fr_live = dc.evaluate_dashboard_freshness(
            data_source="live",
            status_age_seconds=1.0,
            signal_age_seconds=1.0,
            signal_stale_flag=False,
            status_stale_flag=False,
            data_integrity={"status": "ok"},
            decision=dec,
            status_data=st_live,
            raw_p1_action="BET",
            raw_p2_action="BET",
            round_feed_age_seconds=5.0,
            now_ts=now + 1.0,
        )
        self.assertEqual(fr_live["health_state"], "LIVE")
        self.assertTrue(fr_live["actionable"])
        self.assertEqual(fr_live["effective_p1_action"], "BET")
        self.assertEqual(fr_live["effective_p2_action"], "BET")
        self.assertFalse(fr_live["advisory_sources"]["fusion"]["mandatory"])
        self.assertTrue(fr_live["advisory_sources"]["fusion"]["shadow_only"])

        # CONNECTING
        fr_conn = dc.evaluate_dashboard_freshness(
            data_source="building", status_age_seconds=None, signal_age_seconds=None,
            signal_stale_flag=True, status_stale_flag=True, build_in_progress=True,
            raw_p1_action="BET", now_ts=now,
        )
        self.assertEqual(fr_conn["health_state"], "CONNECTING")
        self.assertFalse(fr_conn["actionable"])
        self.assertEqual(fr_conn["effective_p1_action"], "WAIT")

        # OFFLINE
        fr_off = dc.evaluate_dashboard_freshness(
            data_source="no_status_file", status_age_seconds=None, signal_age_seconds=None,
            signal_stale_flag=True, status_stale_flag=True, raw_p1_action="BET", now_ts=now,
        )
        self.assertEqual(fr_off["health_state"], "OFFLINE")
        self.assertFalse(fr_off["actionable"])
        self.assertEqual(fr_off["effective_p1_action"], "WAIT")

        # STALE (signal age > 20s)
        fr_stale = dc.evaluate_dashboard_freshness(
            data_source="live", status_age_seconds=2.0, signal_age_seconds=24.0,
            signal_stale_flag=True, status_stale_flag=False, data_integrity={"status": "ok"},
            decision=dec, status_data=st_live, raw_p1_action="BET", now_ts=now + 2.0,
        )
        self.assertEqual(fr_stale["health_state"], "STALE")
        self.assertFalse(fr_stale["actionable"])
        self.assertEqual(fr_stale["effective_p1_action"], "WAIT")

        # DEGRADED (integrity degraded)
        fr_deg = dc.evaluate_dashboard_freshness(
            data_source="live", status_age_seconds=1.0, signal_age_seconds=1.0,
            signal_stale_flag=False, status_stale_flag=False, data_integrity={"status": "degraded"},
            decision=dec, status_data=st_live, raw_p1_action="BET", now_ts=now + 1.0,
        )
        self.assertEqual(fr_deg["health_state"], "DEGRADED")
        self.assertFalse(fr_deg["actionable"])
        self.assertEqual(fr_deg["effective_p1_action"], "WAIT")

        # RECOVERING
        fr_rec = dc.evaluate_dashboard_freshness(
            data_source="live", status_age_seconds=1.0, signal_age_seconds=1.0,
            signal_stale_flag=False, status_stale_flag=False, recovering=True,
            data_integrity={"status": "ok"}, decision=dec, status_data=st_live,
            raw_p1_action="BET", now_ts=now + 1.0,
        )
        self.assertEqual(fr_rec["health_state"], "RECOVERING")
        self.assertFalse(fr_rec["actionable"])
        self.assertEqual(fr_rec["effective_p1_action"], "WAIT")

        # Settlement guard frozen blocks actionability even when fresh
        st_frozen = dict(st_live, settlement_guard={"frozen": True})
        fr_frozen = dc.evaluate_dashboard_freshness(
            data_source="live", status_age_seconds=1.0, signal_age_seconds=1.0,
            signal_stale_flag=False, status_stale_flag=False, data_integrity={"status": "ok"},
            decision=dec, status_data=st_frozen, raw_p1_action="BET", now_ts=now + 1.0,
        )
        self.assertFalse(fr_frozen["actionable"])
        self.assertEqual(fr_frozen["effective_p1_action"], "WAIT")
        self.assertTrue(any("Settlement guard" in r for r in fr_frozen["blocking_reasons"]))

    def test_agm_preview_banner_never_directive(self) -> None:
        fresh = dc.format_agm_preview_banner("BET", 10.0, stale=False)
        self.assertIn("NOT A WAGER DIRECTIVE", fresh["label"])
        self.assertEqual(fresh["preview_signal"], "BET")
        stale = dc.format_agm_preview_banner("BET", 10.0, stale=True)
        self.assertEqual(stale["preview_signal"], "WAIT (STALE)")
        self.assertEqual(stale["preview_stake"], 0.0)


class TestOperatorAcknowledgements(unittest.TestCase):
    def test_independent_p1_p2_and_rejections(self) -> None:
        now = time.time()
        dec = dc.build_authoritative_decision_snapshot(
            completed_round_number=200,
            target_round_number=201,
            lifecycle_state="DECISION_READY",
            panel1={"action": "BET", "approved_stake": 4.0, "target_multiplier": 2.0, "authorized": True},
            panel2={"action": "BET", "approved_stake": 2.0, "target_multiplier": 2.5, "authorized": True},
            now_ts=now,
        )
        fr_ok = {"actionable": True, "health_state": "LIVE", "blocking_reasons": []}
        fr_stale = {"actionable": False, "health_state": "STALE", "blocking_reasons": ["Signal stale"]}

        ok1, rec1, code1 = dc.validate_and_build_ack_record(
            {"decision_id": dec["decision_id"], "target_round": 201, "panel": 1, "approved_stake": 4.0, "actual_stake": 3.5, "target_multiplier": 2.0},
            current_decision=dec, freshness=fr_ok, operator="op1", now_ts=now,
        )
        self.assertTrue(ok1)
        self.assertEqual(code1, 200)
        self.assertEqual(rec1["panel"], 1)
        self.assertEqual(rec1["actual_stake"], 3.5)
        self.assertEqual(rec1["verification_status"], "operator_reported")

        ok2, rec2, code2 = dc.validate_and_build_ack_record(
            {"decision_id": dec["decision_id"], "target_round": 201, "panel": 2, "approved_stake": 2.0, "target_multiplier": 2.5},
            current_decision=dec, freshness=fr_ok, operator="op2", now_ts=now,
        )
        self.assertTrue(ok2)
        self.assertEqual(code2, 200)
        self.assertEqual(rec2["panel"], 2)
        self.assertIsNone(rec2["actual_stake"])
        self.assertNotEqual(rec1["ack_id"], rec2["ack_id"])

        # Reject non-actionable
        ok_s, _, code_s = dc.validate_and_build_ack_record(
            {"decision_id": dec["decision_id"], "target_round": 201, "panel": 1},
            current_decision=dec, freshness=fr_stale, now_ts=now,
        )
        self.assertFalse(ok_s)
        self.assertEqual(code_s, 409)

        # Reject wrong decision_id
        ok_d, _, code_d = dc.validate_and_build_ack_record(
            {"decision_id": "WRONG", "target_round": 201, "panel": 1},
            current_decision=dec, freshness=fr_ok, now_ts=now,
        )
        self.assertFalse(ok_d)
        self.assertEqual(code_d, 409)

        # Reject wrong target_round
        ok_r, _, code_r = dc.validate_and_build_ack_record(
            {"decision_id": dec["decision_id"], "target_round": 999, "panel": 1},
            current_decision=dec, freshness=fr_ok, now_ts=now,
        )
        self.assertFalse(ok_r)
        self.assertEqual(code_r, 409)

        # Reject invalid panel & negative actual_stake
        ok_p, _, code_p = dc.validate_and_build_ack_record(
            {"decision_id": dec["decision_id"], "target_round": 201, "panel": 3},
            current_decision=dec, freshness=fr_ok, now_ts=now,
        )
        self.assertFalse(ok_p)
        self.assertEqual(code_p, 400)

        ok_neg, _, code_neg = dc.validate_and_build_ack_record(
            {"decision_id": dec["decision_id"], "target_round": 201, "panel": 1, "actual_stake": -5},
            current_decision=dec, freshness=fr_ok, now_ts=now,
        )
        self.assertFalse(ok_neg)
        self.assertEqual(code_neg, 400)


class TestDashboardServerIntegration(unittest.TestCase):
    def test_stale_signal_never_overrides_wait_and_ack_and_ingest_isolation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            ds, fake_req, _fake_db, sec_events, status_file, signal_file, restore = _load_dashboard_server_stubbed(tmp)
            try:
                # 1. Threshold alignment
                self.assertEqual(ds.SIGNAL_FRESH_SECONDS, 20.0)
                self.assertEqual(ds.SIGNAL_STALE_SECONDS, 20.0)

                now = time.time()
                # 2. Stale BET in signal_state.json must NOT override WAIT in betting_status.json
                wait_dec = dc.build_authoritative_decision_snapshot(
                    completed_round_number=10, target_round_number=11, dry_run=True,
                    lifecycle_state="WAIT_BLOCKED", panel1={"action": "WAIT"}, final_reason="Safety hold", now_ts=now,
                )
                status_file.write_text(json.dumps({
                    "dry_run": True, "auto_bet_enabled": True, "last_signal": "WAIT", "last_stake": 0.0,
                    "last_reason": "Safety hold", "last_updated": dc.utc_now_iso(), "decision": wait_dec,
                    "strategy": {"current_T": 7, "current_M": 8, "current_streak": 2},
                }), encoding="utf-8")
                signal_file.write_text(json.dumps({
                    "action": "BET", "panel": 1, "stake": 64.0, "timestamp": "2020-01-01T00:00:00+00:00",
                }), encoding="utf-8")
                os.utime(signal_file, (now - 120, now - 120))

                state_wait = ds._build_state_uncached(str(status_file), str(signal_file))
                self.assertEqual(state_wait["account"]["last_signal"], "WAIT")
                self.assertFalse(state_wait["freshness"]["actionable"])
                self.assertEqual(state_wait["freshness"]["effective_p1_action"], "WAIT")

                # 3. Live actionable decision + /healthz + independent /api/ack + /api/acks
                app = ds.create_app()
                live_dec = dc.build_authoritative_decision_snapshot(
                    completed_round_number=11, target_round_number=12, dry_run=True,
                    lifecycle_state="DECISION_READY", authorization_stage="FINAL_MANUAL_DIRECTIVE",
                    panel1={"action": "BET", "approved_stake": 2.0, "target_multiplier": 2.0, "authorized": True},
                    panel2={"action": "BET", "approved_stake": 1.0, "target_multiplier": 2.2, "authorized": True},
                    now_ts=time.time(),
                )
                status_file.write_text(json.dumps({
                    "dry_run": True, "auto_bet_enabled": True, "last_signal": "BET", "last_stake": 2.0,
                    "last_updated": dc.utc_now_iso(), "decision": live_dec,
                    "strategy": {"current_T": 7, "current_M": 8, "current_streak": 7},
                }), encoding="utf-8")
                signal_file.write_text(json.dumps({
                    "action": "BET", "panel": 1, "stake": 2.0, "timestamp": dc.utc_now_iso(),
                    "panel1": {"action": "BET", "stake": 2.0, "target": 2.0},
                    "panel2": {"action": "BET", "stake": 1.0, "target": 2.2},
                    "decision": live_dec,
                }), encoding="utf-8")
                with ds._STATE_CACHE_LOCK:
                    ds._STATE_CACHE_BASE = None
                    ds._STATE_CACHE_KEY = None

                hz = app.routes["/healthz"]().body
                self.assertEqual(hz["health_state"], "LIVE")
                self.assertTrue(hz["actionable"])

                # Valid P1 ack
                fake_req._json = {
                    "decision_id": live_dec["decision_id"], "target_round": 12,
                    "panel": 1, "approved_stake": 2.0, "actual_stake": 2.0, "target_multiplier": 2.0,
                }
                resp_p1, code_p1 = app.routes["/api/ack"]()
                self.assertEqual(code_p1, 200)
                self.assertEqual(resp_p1.body["verification_status"], "operator_reported")

                # Reject stale decision_id ack
                fake_req._json = {"decision_id": "OLD-ID", "target_round": 12, "panel": 2}
                resp_bad, code_bad = app.routes["/api/ack"]()
                self.assertEqual(code_bad, 409)
                self.assertEqual(resp_bad.body["status"], "rejected")

                # List acks
                acks_body = app.routes["/api/acks"]().body
                self.assertEqual(acks_body["total"], 1)
                self.assertEqual(acks_body["acks"][0]["panel"], 1)
                self.assertTrue(any(e["action"] == "operator_ack_reported" for e in sec_events))

                # 4. /api/rounds POST test ingest must NOT overwrite live signal_state.json
                before_sig = signal_file.read_text(encoding="utf-8")
                fake_req.method = "POST"
                fake_req._json = {"crash_multiplier": 3.5}
                post_res = app.routes["/api/rounds"]()
                self.assertTrue(post_res.body["simulated"])
                self.assertEqual(signal_file.read_text(encoding="utf-8"), before_sig)
                test_sig = tmp / "test_signal_state.json"
                self.assertTrue(test_sig.is_file())
                self.assertEqual(json.loads(test_sig.read_text(encoding="utf-8"))["source"], "manual_test_ingest")
            finally:
                restore()


class TestSourceContractsAndPerf(unittest.TestCase):
    def test_backend_and_frontend_contracts(self) -> None:
        bm_src = (REPO_ROOT / "betting_manager.py").read_text(encoding="utf-8")
        self.assertIn("build_authoritative_decision_snapshot", bm_src)
        self.assertIn('lifecycle_state="EVALUATING_NEXT_ROUND"', bm_src)
        self.assertIn("_last_crash_detected_epoch", bm_src)

        cp_src = (REPO_ROOT / "chartpro995.py").read_text(encoding="utf-8")
        self.assertIn("Analytical Preview (Not a Wager Directive)", cp_src)
        self.assertIn("WAIT (STALE)", cp_src)
        self.assertIn("NOT A DIRECTIVE", cp_src)

        lt_src = (REPO_ROOT / "live_telemetry_dash.py").read_text(encoding="utf-8")
        self.assertIn("AUTHORITATIVE DECISION", lt_src)

        f35_src = (REPO_ROOT / "src" / "F35CockpitDashboard.tsx").read_text(encoding="utf-8")
        self.assertIn("p1Ack", f35_src)
        self.assertIn("p2Ack", f35_src)
        self.assertNotIn("LOGGED TO LEDGER", f35_src)
        self.assertNotIn("&gt;15s", f35_src)
        self.assertIn("Decision Evidence & Safety Audit", f35_src)
        self.assertIn("showTestControls", f35_src)

        app_src = (REPO_ROOT / "src" / "App.tsx").read_text(encoding="utf-8")
        self.assertIn("activeTab !== 'f35'", app_src)
        self.assertIn("fr.actionable", app_src)
        self.assertIn("showSimBar", app_src)
        self.assertIn("[LOCAL SIMULATOR — NOT SENT TO BOT]", app_src)
        # Verify handleToggleDryRun specifically never flips dryRun on error
        start = app_src.index("const handleToggleDryRun")
        toggle_body = app_src[start:app_src.index("const handleIngestCrash", start)]
        self.assertNotIn("dryRun: !prev.dryRun", toggle_body)
        self.assertIn("setModeError(", toggle_body)

    def test_contract_latency_micro_benchmark(self) -> None:
        now = time.time()
        timings_ms: List[float] = []
        for i in range(500):
            t0 = time.perf_counter()
            dec = dc.build_authoritative_decision_snapshot(
                completed_round_number=1000 + i,
                target_round_number=1001 + i,
                last_crash_multiplier=1.85,
                crash_detected_epoch=now - 0.1,
                lifecycle_state="DECISION_READY",
                panel1={"action": "BET", "approved_stake": 2.0, "authorized": True},
                now_ts=now,
            )
            dc.evaluate_dashboard_freshness(
                data_source="live",
                status_age_seconds=0.5,
                signal_age_seconds=0.5,
                signal_stale_flag=False,
                status_stale_flag=False,
                data_integrity={"status": "ok"},
                decision=dec,
                status_data={"dry_run": True, "last_signal": "BET", "decision": dec},
                raw_p1_action="BET",
                now_ts=now + 0.01,
            )
            timings_ms.append((time.perf_counter() - t0) * 1000.0)
        timings_ms.sort()
        p95_ms = timings_ms[int(len(timings_ms) * 0.95)]
        mean_ms = statistics.mean(timings_ms)
        self.assertLess(p95_ms, 5.0, f"Contract + freshness p95 too slow: {p95_ms:.3f}ms (mean {mean_ms:.3f}ms)")


if __name__ == "__main__":
    unittest.main()
