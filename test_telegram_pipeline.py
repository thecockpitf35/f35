#!/usr/bin/env python3
"""Pure-stdlib unit tests for telegram_pipeline.py (command reconciliation, lanes, Turbo fast-lane, outbound dispatcher)."""

import asyncio
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from telegram_pipeline import (
    BatchReconciler,
    CommandJournalState,
    CommandLane,
    OutboundPriority,
    TelegramCommandJournal,
    TelegramCommandPipeline,
    TelegramOutboundDispatcher,
    _bot_key_hash,
    classify_command,
)

TOK = "123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZ1234567"
CHAT = "111222333"


def _mk_cmd(pl, update_id, text, msg_date, chat_id=CHAT, token=TOK):
    return pl.build_incoming(
        update_id=update_id,
        cmd_text=text,
        chat_id=chat_id,
        from_id=chat_id,
        first_name="Admin",
        token=token,
        is_secondary=False,
        message_date=msg_date,
    )


class TestCommandClassification(unittest.TestCase):
    def test_lanes_and_ttls(self):
        p_stop = classify_command("/stop")
        self.assertEqual(p_stop.lane, CommandLane.CRITICAL_SAFETY)
        self.assertTrue(p_stop.is_global_halt)
        self.assertEqual(p_stop.ttl_seconds, 900.0)
        self.assertEqual(p_stop.outbound_priority, OutboundPriority.EXPRESS)

        p_turbo_on = classify_command("/turbo_on")
        self.assertEqual(p_turbo_on.lane, CommandLane.TURBO_PRIORITY)
        self.assertTrue(p_turbo_on.risk_increasing)
        self.assertEqual(p_turbo_on.ttl_seconds, 20.0)
        self.assertEqual(p_turbo_on.outbound_priority, OutboundPriority.EXPRESS)

        p_turbo_off = classify_command("/turbo off")
        self.assertEqual(p_turbo_off.lane, CommandLane.CRITICAL_SAFETY)
        self.assertTrue(p_turbo_off.is_turbo_abort)
        self.assertEqual(p_turbo_off.outbound_priority, OutboundPriority.EXPRESS)

        p_turbo_status = classify_command("/turbo_status")
        self.assertEqual(p_turbo_status.lane, CommandLane.TURBO_PRIORITY)
        self.assertFalse(p_turbo_status.risk_increasing)
        self.assertEqual(p_turbo_status.coalesce_key, "turbo_status")

        p_live = classify_command("/dryrun off")
        self.assertEqual(p_live.lane, CommandLane.CONTROL)
        self.assertTrue(p_live.risk_increasing)
        self.assertEqual(p_live.ttl_seconds, 30.0)

        p_dry = classify_command("/dryrun on")
        self.assertEqual(p_dry.lane, CommandLane.CRITICAL_SAFETY)
        self.assertTrue(p_dry.safety_halt)

        p_toggle = classify_command("/toggle")
        self.assertTrue(p_toggle.is_relative_toggle)
        self.assertTrue(p_toggle.risk_increasing)

        p_status = classify_command("/status")
        self.assertEqual(p_status.lane, CommandLane.READ_ONLY)
        self.assertEqual(p_status.ttl_seconds, 120.0)


class TestBatchReconciler(unittest.TestCase):
    def setUp(self):
        self.pl = TelegramCommandPipeline(
            execute_fn=lambda ic: asyncio.sleep(0),
            notify_fn=lambda *a: asyncio.sleep(0),
        )

    def test_dedup_update_ids(self):
        now = time.time()
        c1 = _mk_cmd(self.pl, 100, "/status", now)
        c2 = _mk_cmd(self.pl, 100, "/status", now)
        res = self.pl.reconciler.reconcile([c1, c2], now=now)
        self.assertEqual(len(res.to_execute), 1)
        self.assertEqual(res.duplicate_count, 1)

    def test_per_class_ttl_expiry(self):
        now = time.time()
        cmds = [
            _mk_cmd(self.pl, 1, "/turbo_on", now - 25),   # expired (>20s)
            _mk_cmd(self.pl, 2, "/dryrun off", now - 35), # expired (>30s)
            _mk_cmd(self.pl, 3, "/stop", now - 120),      # valid (<900s)
            _mk_cmd(self.pl, 4, "/stop", now - 1000),     # expired (>900s)
        ]
        res = self.pl.reconciler.reconcile(cmds, now=now)
        self.assertEqual([c.update_id for c in res.to_execute], [3])
        self.assertEqual(len([d for d in res.dropped if d.reason == "expired"]), 3)

    def test_global_safety_halt_vetoes_later_risk_commands_in_burst(self):
        now = time.time()
        cmds = [
            _mk_cmd(self.pl, 1, "/stop", now - 5),
            _mk_cmd(self.pl, 2, "/run", now - 2),
            _mk_cmd(self.pl, 3, "/dryrun off", now - 1),
            _mk_cmd(self.pl, 4, "/turbo_on", now - 1),
            _mk_cmd(self.pl, 5, "/status", now - 1),
        ]
        res = self.pl.reconciler.reconcile(cmds, now=now)
        exec_cmds = [c.command for c in res.to_execute]
        self.assertEqual(exec_cmds, ["/stop", "/status"])
        vetoed = {d.cmd_text for d in res.dropped if d.reason == "vetoed_by_safety"}
        self.assertEqual(vetoed, {"/run", "/dryrun off", "/turbo_on"})
        digests = res.build_digest_by_chat()
        self.assertEqual(len(digests), 1)
        _, prio = next(iter(digests.values()))
        self.assertEqual(prio, OutboundPriority.EXPRESS)

    def test_global_halt_not_weakened_by_scrape_only(self):
        now = time.time()
        cmds = [
            _mk_cmd(self.pl, 1, "/stop", now - 5),
            _mk_cmd(self.pl, 2, "/scrape_only", now - 1),
        ]
        res = self.pl.reconciler.reconcile(cmds, now=now)
        self.assertEqual([c.command for c in res.to_execute], ["/stop"])
        self.assertTrue(any(d.cmd_text == "/scrape_only" and d.reason == "vetoed_by_safety" for d in res.dropped))

    def test_dryrun_on_vetoes_dryrun_off_and_turbo_on(self):
        now = time.time()
        cmds = [
            _mk_cmd(self.pl, 1, "/dryrun off", now - 3),
            _mk_cmd(self.pl, 2, "/turbo_on", now - 2),
            _mk_cmd(self.pl, 3, "/dryrun on", now - 1),
        ]
        res = self.pl.reconciler.reconcile(cmds, now=now)
        self.assertEqual([c.cmd_text for c in res.to_execute], ["/dryrun on"])
        vetoed = {d.cmd_text for d in res.dropped if d.reason == "vetoed_by_safety"}
        self.assertEqual(vetoed, {"/dryrun off", "/turbo_on"})

    def test_supersede_param_and_block_ambiguous_toggle_and_reset(self):
        now = time.time()
        cmds = [
            _mk_cmd(self.pl, 1, "/set_stake 10", now - 4),
            _mk_cmd(self.pl, 2, "/set_stake 20", now - 2),
            _mk_cmd(self.pl, 3, "/toggle", now - 2),
            _mk_cmd(self.pl, 4, "/master_reset", now - 1),
        ]
        res = self.pl.reconciler.reconcile(cmds, now=now)
        self.assertEqual([c.cmd_text for c in res.to_execute], ["/set_stake 20"])
        reasons = {d.cmd_text: d.reason for d in res.dropped}
        self.assertEqual(reasons["/set_stake 10"], "superseded")
        self.assertEqual(reasons["/toggle"], "ambiguous_toggle")
        self.assertEqual(reasons["/master_reset"], "requires_fresh_single")

    def test_coalesce_duplicate_read_only(self):
        now = time.time()
        cmds = [_mk_cmd(self.pl, i, "/status", now - (4 - i)) for i in range(1, 5)]
        res = self.pl.reconciler.reconcile(cmds, now=now)
        self.assertEqual(len(res.to_execute), 1)
        self.assertEqual(res.to_execute[0].coalesced_count, 4)
        self.assertEqual(len([d for d in res.dropped if d.reason == "coalesced"]), 3)


class TestMultiLaneExecution(unittest.TestCase):
    def test_turbo_and_safety_do_not_wait_behind_blocked_control_or_readonly(self):
        async def _run():
            gate = asyncio.Event()
            order = []
            notes = []

            async def _exec(ic):
                if ic.command in ("/reload_config", "/forensic"):
                    await gate.wait()
                order.append(ic.command)

            async def _notify(tok, cid, text, prio):
                notes.append((text, prio))

            pl = TelegramCommandPipeline(execute_fn=_exec, notify_fn=_notify, readonly_workers=1)
            pl.ensure_started()
            now = time.time()
            # Block both CONTROL and READ_ONLY workers
            await pl.submit_batch([_mk_cmd(pl, 1, "/reload_config", now)])
            await pl.submit_batch([_mk_cmd(pl, 2, "/forensic", now)])
            await asyncio.sleep(0.02)
            # Now send TURBO_PRIORITY and CRITICAL_SAFETY — both must finish while gate is still closed!
            await pl.submit_batch([_mk_cmd(pl, 3, "/turbo_status", now)])
            await pl.submit_batch([_mk_cmd(pl, 4, "/turbo_off", now)])
            await asyncio.sleep(0.05)
            self.assertIn("/turbo_status", order)
            self.assertIn("/turbo_off", order)
            self.assertNotIn("/reload_config", order)
            self.assertNotIn("/forensic", order)
            gate.set()
            await asyncio.sleep(0.05)
            await pl.stop()
            self.assertIn("/reload_config", order)
            self.assertIn("/forensic", order)

        asyncio.run(_run())

    def test_inflight_abort_when_safety_halt_arrives_while_queued(self):
        async def _run():
            gate = asyncio.Event()
            executed = []
            notices = []

            async def _exec(ic):
                if ic.command == "/reload_config":
                    await gate.wait()
                executed.append(ic.command)

            async def _notify(tok, cid, text, prio):
                notices.append((text, prio))

            pl = TelegramCommandPipeline(execute_fn=_exec, notify_fn=_notify)
            pl.ensure_started()
            now = time.time()
            await pl.submit_batch([_mk_cmd(pl, 1, "/reload_config", now)])
            await asyncio.sleep(0.01)
            # Enqueue risky /run behind /reload_config
            await pl.submit_batch([_mk_cmd(pl, 2, "/run", now)])
            # Now /stop fires on safety lane while /run is still waiting in control queue
            await pl.submit_batch([_mk_cmd(pl, 3, "/stop", now)])
            await asyncio.sleep(0.02)
            self.assertIn("/stop", executed)
            gate.set()
            await asyncio.sleep(0.05)
            await pl.stop()
            self.assertNotIn("/run", executed)
            self.assertTrue(any("Command Aborted" in t and p == OutboundPriority.EXPRESS for t, p in notices))

        asyncio.run(_run())


class TestOutboundDispatcher(unittest.TestCase):
    def test_express_jumps_ahead_and_low_shed_under_saturation(self):
        async def _run():
            sent = []
            release = asyncio.Event()

            async def _send(tok, method, payload):
                if not sent:
                    await release.wait()
                sent.append(payload["text"])
                return {"ok": True, "result": {"message_id": len(sent)}}

            disp = TelegramOutboundDispatcher(send_fn=_send, max_queue_size=50, dedup_window_seconds=30.0, normal_chat_spacing=0.0)
            disp.ensure_started()
            # Trigger first in-flight send so remaining items queue up
            await disp.enqueue(TOK, CHAT, "first", priority=OutboundPriority.LOW)
            await asyncio.sleep(0.01)
            for i in range(60):
                await disp.enqueue(TOK, CHAT, f"low-{i}", priority=OutboundPriority.LOW)
            await disp.enqueue(TOK, CHAT, "normal-1", priority=OutboundPriority.NORMAL)
            await disp.enqueue(TOK, CHAT, "high-1", priority=OutboundPriority.HIGH)
            await disp.enqueue(TOK, CHAT, "express-turbo", priority=OutboundPriority.EXPRESS)
            # Re-verify dedup skips duplicate NORMAL alert, never EXPRESS
            await disp.enqueue(TOK, CHAT, "normal-1", priority=OutboundPriority.NORMAL)
            await disp.enqueue(TOK, CHAT, "express-turbo", priority=OutboundPriority.EXPRESS)

            release.set()
            await asyncio.sleep(0.15)
            await disp.stop()

            self.assertEqual(sent[0], "first")
            # Next two must be both EXPRESS turbo messages!
            self.assertEqual(sent[1], "express-turbo")
            self.assertEqual(sent[2], "express-turbo")
            self.assertEqual(sent[3], "high-1")
            self.assertGreater(disp.stats["dropped_saturation"], 0)
            self.assertEqual(disp.stats["deduped"], 1)

        asyncio.run(_run())

    def test_429_requeues_non_blockingly(self):
        async def _run():
            calls = {"n": 0}

            async def _send(tok, method, payload):
                calls["n"] += 1
                if calls["n"] == 1:
                    return {"ok": False, "error_code": 429, "parameters": {"retry_after": 1}, "description": "Too Many Requests"}
                return {"ok": True, "result": {"message_id": 2}}

            disp = TelegramOutboundDispatcher(send_fn=_send, normal_chat_spacing=0.0)
            disp.ensure_started()
            res = await disp.enqueue(TOK, CHAT, "express-retry", priority=OutboundPriority.EXPRESS, wait=True)
            await disp.stop()
            self.assertTrue(res["ok"])
            self.assertEqual(calls["n"], 2)
            self.assertEqual(disp.stats["rate_limited_429"], 1)

        asyncio.run(_run())


class TestTelegramCommandJournal(unittest.TestCase):
    def test_raw_token_never_persisted_only_hash(self):
        with tempfile.TemporaryDirectory() as td:
            jpath = os.path.join(td, "tg_journal.json")
            j = TelegramCommandJournal(jpath)
            is_new, rec = j.record_receipt(
                token=TOK,
                update_id=42,
                chat_id=CHAT,
                from_id=CHAT,
                command="/status",
                cmd_text="/status",
                authorized=True,
                is_secondary=False,
                message_date=time.time(),
                state=CommandJournalState.QUEUED,
            )
            self.assertTrue(is_new)
            self.assertEqual(rec["bot_key"], _bot_key_hash(TOK))
            raw_file = Path(jpath).read_text(encoding="utf-8")
            self.assertNotIn(TOK, raw_file)
            self.assertNotIn("ABCDEFGHIJKLMNOPQRSTUVWXYZ", raw_file)
            self.assertIn(_bot_key_hash(TOK), raw_file)

    def test_duplicate_update_id_rejected_across_restart_and_offset_recovered(self):
        async def _run():
            with tempfile.TemporaryDirectory() as td:
                jpath = os.path.join(td, "tg_journal.json")
                executed = []

                async def _exec(ic):
                    executed.append(ic.update_id)

                async def _notify(*a):
                    pass

                pl1 = TelegramCommandPipeline(execute_fn=_exec, notify_fn=_notify, journal_path=jpath)
                pl1.ensure_started()
                now = time.time()
                await pl1.submit_batch([_mk_cmd(pl1, 501, "/status", now)])
                await asyncio.sleep(0.05)
                await pl1.stop()
                self.assertEqual(executed, [501])
                self.assertEqual(pl1.journal.get_offset(TOK), 502)

                # Restart with fresh pipeline reading the same durable journal
                pl2 = TelegramCommandPipeline(execute_fn=_exec, notify_fn=_notify, journal_path=jpath)
                pl2.ensure_started()
                self.assertEqual(pl2.journal.get_offset(TOK), 502)
                res = await pl2.submit_batch([_mk_cmd(pl2, 501, "/status", now)])
                await asyncio.sleep(0.05)
                await pl2.stop()
                self.assertEqual(executed, [501])
                self.assertEqual(res.duplicate_count, 1)
                self.assertEqual(pl2.journal.get_entry(TOK, 501)["state"], CommandJournalState.COMPLETED.value)

        asyncio.run(_run())

    def test_crash_during_executing_promotes_to_ambiguous_restart_without_replay(self):
        async def _run():
            with tempfile.TemporaryDirectory() as td:
                jpath = os.path.join(td, "tg_journal.json")
                j1 = TelegramCommandJournal(jpath)
                j1.record_receipt(
                    token=TOK,
                    update_id=700,
                    chat_id=CHAT,
                    from_id=CHAT,
                    command="/run",
                    cmd_text="/run",
                    authorized=True,
                    is_secondary=False,
                    message_date=time.time(),
                    state=CommandJournalState.QUEUED,
                )
                j1.transition(token=TOK, update_id=700, state=CommandJournalState.EXECUTING)

                executed = []

                async def _exec(ic):
                    executed.append(ic.update_id)

                pl2 = TelegramCommandPipeline(execute_fn=_exec, notify_fn=lambda *a: asyncio.sleep(0), journal_path=jpath)
                pl2.ensure_started()
                ambig = pl2.journal.get_ambiguous()
                self.assertEqual(len(ambig), 1)
                self.assertEqual(ambig[0]["update_id"], 700)
                self.assertEqual(ambig[0]["state"], CommandJournalState.AMBIGUOUS_RESTART.value)
                # Re-delivery of same update_id must NOT replay
                await pl2.submit_batch([_mk_cmd(pl2, 700, "/run", time.time())])
                await asyncio.sleep(0.05)
                await pl2.stop()
                self.assertEqual(executed, [])

        asyncio.run(_run())

    def test_unfinished_entries_surfaced_on_reload(self):
        with tempfile.TemporaryDirectory() as td:
            jpath = os.path.join(td, "tg_journal.json")
            j1 = TelegramCommandJournal(jpath)
            j1.record_receipt(
                token=TOK, update_id=801, chat_id=CHAT, from_id=CHAT,
                command="/status", cmd_text="/status", authorized=True, is_secondary=False,
                state=CommandJournalState.QUEUED,
            )
            j1.record_receipt(
                token=TOK, update_id=802, chat_id=CHAT, from_id=CHAT,
                command="/stop", cmd_text="/stop", authorized=True, is_secondary=False,
                state=CommandJournalState.AUTHORIZED,
            )
            j1.record_receipt(
                token=TOK, update_id=803, chat_id=CHAT, from_id=CHAT,
                command="/help", cmd_text="/help", authorized=True, is_secondary=False,
                state=CommandJournalState.COMPLETED,
            )
            j2 = TelegramCommandJournal(jpath)
            unfin_ids = sorted(x["update_id"] for x in j2.get_unfinished())
            self.assertEqual(unfin_ids, [801, 802])

    def test_persistence_failure_fails_closed(self):
        async def _run():
            with tempfile.TemporaryDirectory() as td:
                jpath = os.path.join(td, "tg_journal.json")
                executed = []

                async def _exec(ic):
                    executed.append(ic.command)

                pl = TelegramCommandPipeline(execute_fn=_exec, notify_fn=lambda *a: asyncio.sleep(0), journal_path=jpath)
                pl.ensure_started()
                with patch.object(pl.journal, "_save_locked", side_effect=RuntimeError("disk_full")):
                    await pl.submit_batch([_mk_cmd(pl, 900, "/run", time.time())])
                await asyncio.sleep(0.05)
                await pl.stop()
                self.assertEqual(executed, [])
                self.assertGreaterEqual(pl.stats["errors"], 1)
                self.assertIn("disk_full", pl.last_error or "")

        asyncio.run(_run())

    def test_safety_preemption_and_rich_status_with_journal(self):
        async def _run():
            with tempfile.TemporaryDirectory() as td:
                jpath = os.path.join(td, "tg_journal.json")
                gate = asyncio.Event()
                executed = []

                async def _exec(ic):
                    if ic.command == "/reload_config":
                        await gate.wait()
                    executed.append(ic.command)

                disp = TelegramOutboundDispatcher(
                    send_fn=lambda t, m, p: asyncio.sleep(0, result={"ok": True, "result": {"message_id": 1}}),
                    normal_chat_spacing=0.0,
                )
                disp.ensure_started()
                await disp.enqueue(TOK, CHAT, "hello", priority=OutboundPriority.HIGH, wait=True)

                pl = TelegramCommandPipeline(execute_fn=_exec, notify_fn=lambda *a: asyncio.sleep(0), journal_path=jpath)
                pl.ensure_started()
                now = time.time()
                await pl.submit_batch([_mk_cmd(pl, 1001, "/reload_config", now)])
                await asyncio.sleep(0.01)
                await pl.submit_batch([_mk_cmd(pl, 1002, "/run", now)])
                await pl.submit_batch([_mk_cmd(pl, 1003, "/stop", now)])
                await asyncio.sleep(0.03)
                self.assertIn("/stop", executed)
                gate.set()
                await asyncio.sleep(0.05)

                p_status = pl.get_status()
                self.assertIn("alive_workers", p_status)
                self.assertEqual(p_status["alive_workers"], p_status["total_workers"])
                self.assertEqual(p_status["last_processed_update_id"], 1003)
                self.assertIsNotNone(p_status["journal"])
                self.assertEqual(p_status["journal"]["offsets"][_bot_key_hash(TOK)], 1004)
                self.assertNotIn("/run", executed)
                self.assertEqual(pl.journal.get_entry(TOK, 1002)["state"], CommandJournalState.REJECTED.value)

                o_status = disp.get_status()
                self.assertIsNotNone(o_status["last_delivery_ts"])
                self.assertIsNone(o_status["last_error"])

                await pl.stop()
                await disp.stop()

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()

