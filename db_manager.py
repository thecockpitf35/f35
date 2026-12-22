# -*- coding: utf-8 -*-
"""
Local SQLite Database Manager for Aviator Betting System.
Stores rounds history, NRO predictions, placed bets, and session performance metrics.
Features thread-local connection caching, WAL mode, and thread-safe pooled operations.
"""

import sqlite3
import threading
import logging
from datetime import datetime, timedelta, timezone
import os
from runtime_paths import PROJECT_ROOT, resolve_path, rounds_path

logger = logging.getLogger("db_manager")
_configured_db_path = os.environ.get("F35_DB_PATH", "").strip()
_DB_PATH = str(resolve_path(_configured_db_path)) if _configured_db_path else str(PROJECT_ROOT / "aviator_data.db")
DB_PATH = _DB_PATH
_db_lock = threading.RLock()
_local = threading.local()
_round_insert_counter = 0
_rebuild_guard = threading.Lock()
_rebuild_thread = None


def _utc_now_str() -> str:
    """UTC timestamp matching SQLite datetime('now', ...) format ('YYYY-MM-DD HH:MM:SS')."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _reset_thread_conn() -> None:
    conn = getattr(_local, "conn", None)
    if conn is not None:
        try:
            conn.close()
        except Exception:
            pass
        _local.conn = None

def get_db_path():
    """Returns the database file path."""
    return _DB_PATH

def checkpoint_wal(mode: str = "PASSIVE"):
    """
    Safely checkpoints SQLite WAL file to ensure writes are flushed to the main database.
    Modes: PASSIVE, FULL, RESTART, TRUNCATE.
    """
    with _db_lock:
        try:
            conn = get_db_connection()
            conn.execute(f"PRAGMA wal_checkpoint({mode});")
        except Exception as e:
            logger.debug(f"WAL checkpoint ({mode}) note: {e}")


def _schedule_round_rebuild() -> None:
    """Rebuild historical SQLite rows off the runtime startup path."""
    global _rebuild_thread
    with _rebuild_guard:
        if _rebuild_thread is not None and _rebuild_thread.is_alive():
            return
        _rebuild_thread = threading.Thread(
            target=rebuild_rounds_from_jsonl,
            name="f35-round-db-rebuild",
            daemon=True,
        )
        _rebuild_thread.start()

def rebuild_rounds_from_jsonl(jsonl_paths=None, batch_size=5000) -> int:
    """
    Scans and bulk-imports historical round records from all_rounds.jsonl into SQLite.
    Guarantees that if SQLite is recreated after corruption or restarted fresh,
    zero historical data is lost. Uses fast batch insertion with executemany in a single transaction.
    """
    if jsonl_paths is None:
        jsonl_paths = [str(rounds_path())]

    target_path = None
    for p in jsonl_paths:
        if os.path.exists(p) and os.path.getsize(p) > 0:
            target_path = p
            break

    if not target_path:
        logger.info("ℹ️ No historical all_rounds.jsonl file found for SQLite rebuild.")
        return 0

    import json
    imported = 0
    records = []

    with _db_lock:
        try:
            conn = get_db_connection()
            c = conn.cursor()

            with open(target_path, "r", encoding="utf-8", errors="ignore") as f:
                for line_idx, line in enumerate(f):
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        rec = json.loads(line)
                        rnum = rec.get("round_number") or rec.get("round_id") or (line_idx + 1)
                        mult = rec.get("crash_multiplier")
                        if mult is None:
                            mult = rec.get("multiplier") or rec.get("crash")
                        if mult is not None:
                            records.append((
                                int(rnum),
                                rec.get("timestamp") or _utc_now_str(),
                                float(mult),
                                rec.get("round_start_time"),
                                rec.get("round_end_time"),
                                rec.get("round_duration_seconds") or rec.get("duration"),
                                rec.get("player_count_peak"),
                                rec.get("player_count_final"),
                                rec.get("total_bets_placed"),
                                rec.get("bets_won"),
                                rec.get("bets_lost"),
                                rec.get("crash_detected_source") or rec.get("source") or "JSONL_REBUILD",
                                rec.get("round_event_id") or None,
                                rec.get("server_round_id") or None,
                                rec.get("integrity_status") or ("RECONCILED" if rec.get("reconciled_gap") else "LIVE"),
                            ))
                    except Exception:
                        pass

                    if len(records) >= batch_size:
                        c.executemany('''INSERT OR IGNORE INTO rounds 
                            (round_number, timestamp, crash_multiplier, round_start_time, round_end_time,
                             duration, player_count_peak, player_count_final, total_bets_placed,
                             bets_won, bets_lost, source, round_event_id, server_round_id, integrity_status)
                            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)''', records)
                        conn.commit()
                        imported += len(records)
                        records.clear()

            if records:
                c.executemany('''INSERT OR IGNORE INTO rounds 
                    (round_number, timestamp, crash_multiplier, round_start_time, round_end_time,
                     duration, player_count_peak, player_count_final, total_bets_placed,
                     bets_won, bets_lost, source, round_event_id, server_round_id, integrity_status)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)''', records)
                conn.commit()
                imported += len(records)
                records.clear()

            checkpoint_wal("PASSIVE")
            logger.info(f"✅ [SQLite DB Rebuild] Successfully imported/synchronized {imported} historical rounds from {target_path} into SQLite!")
            return imported
        except Exception as e:
            logger.error(f"❌ [SQLite DB Rebuild] Failed to rebuild rounds from {target_path}: {e}")
            return imported

def _handle_db_corruption():
    """Safe non-destructive recovery that preserves WAL files and database artifacts."""
    logger.warning("⚠️ Handling transient SQLite lock contention or connection reset...")
    _reset_thread_conn()

def get_db_connection(_retry_count: int = 0):
    """
    Returns a thread-local SQLite connection with WAL mode and optimized pragmas.
    Reuses connection per thread and automatically reconnects if closed or disconnected.
    Uses 30-second busy timeout for seamless concurrent multi-process access.
    """
    conn = getattr(_local, "conn", None)
    if conn is not None:
        try:
            conn.execute("SELECT 1;")
        except Exception as e:
            err_str = str(e).lower()
            if "malformed" in err_str or "file is not a database" in err_str:
                _handle_db_corruption()
                if _retry_count >= 1:
                    raise sqlite3.DatabaseError(f"SQLite database remained unreadable after reset: {e}") from e
                return get_db_connection(_retry_count=_retry_count + 1)
            _reset_thread_conn()
            conn = None

    if conn is None:
        try:
            conn = sqlite3.connect(_DB_PATH, check_same_thread=False, timeout=30.0)
            conn.row_factory = sqlite3.Row
            # Enable WAL mode and robust multi-process concurrency pragmas
            conn.execute("PRAGMA journal_mode = WAL;")
            conn.execute("PRAGMA synchronous = NORMAL;")
            conn.execute("PRAGMA busy_timeout = 30000;")
            conn.execute("PRAGMA wal_autocheckpoint = 1000;")
            conn.execute("PRAGMA cache_size = -32000;")  # 32MB cache
            _local.conn = conn
        except sqlite3.DatabaseError as db_err:
            err_str = str(db_err).lower()
            if "malformed" in err_str or "file is not a database" in err_str:
                _handle_db_corruption()
                if _retry_count >= 1:
                    raise
                return get_db_connection(_retry_count=_retry_count + 1)
            raise db_err
    return conn

def init_db():
    """Initializes SQLite tables and indexes if they do not exist."""
    with _db_lock:
        try:
            conn = get_db_connection()
            c = conn.cursor()
            
            # Rounds table
            c.execute('''CREATE TABLE IF NOT EXISTS rounds (
                round_number INTEGER PRIMARY KEY,
                timestamp TEXT,
                crash_multiplier REAL,
                round_start_time TEXT,
                round_end_time TEXT,
                duration REAL,
                player_count_peak INTEGER,
                player_count_final INTEGER,
                total_bets_placed INTEGER,
                bets_won INTEGER,
                bets_lost INTEGER,
                source TEXT,
                round_event_id TEXT,
                server_round_id TEXT,
                integrity_status TEXT
            )''')

            # Idempotent migration for existing databases
            existing_cols = {row[1] for row in c.execute("PRAGMA table_info(rounds)").fetchall()}
            for col_name, col_type in (
                ("round_event_id", "TEXT"),
                ("server_round_id", "TEXT"),
                ("integrity_status", "TEXT"),
            ):
                if col_name not in existing_cols:
                    c.execute(f"ALTER TABLE rounds ADD COLUMN {col_name} {col_type}")
            
            # Predictions table
            c.execute('''CREATE TABLE IF NOT EXISTS predictions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                round_number INTEGER,
                timestamp TEXT,
                signal TEXT,
                stake REAL,
                reason TEXT,
                T INTEGER,
                M INTEGER,
                disparity REAL,
                FOREIGN KEY(round_number) REFERENCES rounds(round_number)
            )''')
            
            # Bets table
            c.execute('''CREATE TABLE IF NOT EXISTS bets (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                round_number INTEGER,
                timestamp TEXT,
                panel_index INTEGER,
                stake REAL,
                target_multiplier REAL,
                outcome TEXT,
                profit REAL,
                step INTEGER,
                FOREIGN KEY(round_number) REFERENCES rounds(round_number)
            )''')
            
            # Session Metrics table
            c.execute('''CREATE TABLE IF NOT EXISTS session_metrics (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp TEXT,
                session_profit REAL,
                win_rate REAL,
                total_bets INTEGER,
                wins INTEGER,
                losses INTEGER,
                max_drawdown REAL,
                sharpe_ratio REAL,
                T INTEGER,
                M INTEGER
            )''')
            
            # Performance indexes for fast querying
            c.execute('''CREATE INDEX IF NOT EXISTS idx_predictions_round ON predictions(round_number)''')
            c.execute('''CREATE INDEX IF NOT EXISTS idx_bets_round ON bets(round_number)''')
            c.execute('''CREATE INDEX IF NOT EXISTS idx_bets_timestamp ON bets(timestamp)''')
            c.execute('''CREATE INDEX IF NOT EXISTS idx_rounds_crash ON rounds(crash_multiplier)''')
            c.execute('''CREATE UNIQUE INDEX IF NOT EXISTS idx_rounds_server_round_id
                         ON rounds(server_round_id)
                         WHERE server_round_id IS NOT NULL AND server_round_id != '' ''')
            c.execute('''CREATE UNIQUE INDEX IF NOT EXISTS idx_rounds_event_id
                         ON rounds(round_event_id)
                         WHERE round_event_id IS NOT NULL AND round_event_id != '' ''')

            conn.commit()
            logger.info("💾 [SQLite DB] Database initialized successfully (WAL mode enabled) at " + _DB_PATH)

            # Auto-rebuild rounds if SQLite table is empty but historical rounds exist in JSONL
            try:
                c.execute("SELECT COUNT(*) FROM rounds")
                cnt_row = c.fetchone()
                if cnt_row and cnt_row[0] == 0:
                    logger.info("ℹ️ SQLite rounds table is empty. Scheduling self-healing sync from JSONL in background...")
                    _schedule_round_rebuild()
            except Exception as check_err:
                logger.debug(f"Auto-sync check note: {check_err}")
        except Exception as e:
            logger.error(f"❌ [SQLite DB] Initialization error: {e}")

def insert_round(round_data: dict):
    """Non-destructively inserts a round into SQLite with identity deduplication and WAL flush."""
    global _round_insert_counter
    with _db_lock:
        try:
            conn = get_db_connection()
            c = conn.cursor()
            rnum = round_data.get('round_number') or round_data.get('round_id')
            mult = round_data.get('crash_multiplier')
            if mult is None:
                mult = round_data.get('multiplier') or round_data.get('crash')
            src = round_data.get('crash_detected_source') or round_data.get('source') or 'WS'
            ev_id = str(round_data.get('round_event_id') or '').strip() or None
            srv_id = str(round_data.get('server_round_id') or '').strip() or None
            integrity_status = round_data.get('integrity_status') or (
                'RECONCILED' if round_data.get('reconciled_gap') or str(src).startswith('reconciled') else 'LIVE'
            )
            c.execute('''INSERT OR IGNORE INTO rounds 
                (round_number, timestamp, crash_multiplier, round_start_time, round_end_time,
                 duration, player_count_peak, player_count_final, total_bets_placed,
                 bets_won, bets_lost, source, round_event_id, server_round_id, integrity_status)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)''',
                (
                    rnum,
                    round_data.get('timestamp') or _utc_now_str(),
                    mult,
                    round_data.get('round_start_time'),
                    round_data.get('round_end_time'),
                    round_data.get('round_duration_seconds') or round_data.get('duration'),
                    round_data.get('player_count_peak'),
                    round_data.get('player_count_final'),
                    round_data.get('total_bets_placed'),
                    round_data.get('bets_won'),
                    round_data.get('bets_lost'),
                    src,
                    ev_id,
                    srv_id,
                    integrity_status,
                )
            )
            conn.commit()

            _round_insert_counter += 1
            if _round_insert_counter % 200 == 0:
                checkpoint_wal("PASSIVE")
        except Exception as e:
            logger.error(f"❌ [SQLite DB] insert_round error: {e}")
            _reset_thread_conn()

def insert_prediction(round_no: int, signal: str, stake: float, reason: str, T: int, M: int, disparity: float = 0.0):
    """Records signal and strategy predictions."""
    with _db_lock:
        try:
            conn = get_db_connection()
            c = conn.cursor()
            c.execute('''INSERT INTO predictions 
                (round_number, timestamp, signal, stake, reason, T, M, disparity)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)''',
                (round_no, _utc_now_str(), signal, stake, reason, T, M, disparity)
            )
            conn.commit()
        except Exception as e:
            logger.error(f"❌ [SQLite DB] insert_prediction error: {e}")
            _reset_thread_conn()

def insert_bet(round_no: int, panel_index: int, stake: float, target_multiplier: float, outcome: str, profit: float, step: int):
    """Records placed bet details with deduplication guard."""
    with _db_lock:
        try:
            conn = get_db_connection()
            c = conn.cursor()
            # Deduplication guard: prevent inserting duplicate bets for the same round and panel
            c.execute('SELECT id, outcome FROM bets WHERE round_number=? AND panel_index=?', (round_no, panel_index))
            existing = c.fetchone()
            if existing:
                existing_id, existing_outcome = existing
                # If existing is already settled or current is updating pending, update instead of duplicating
                c.execute('''UPDATE bets SET stake=?, target_multiplier=?, outcome=?, profit=?, step=?, timestamp=? WHERE id=?''',
                          (stake, target_multiplier, outcome, profit, step, _utc_now_str(), existing_id))
            else:
                c.execute('''INSERT INTO bets 
                    (round_number, timestamp, panel_index, stake, target_multiplier, outcome, profit, step)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)''',
                    (round_no, _utc_now_str(), panel_index, stake, target_multiplier, outcome, profit, step)
                )
            conn.commit()
        except Exception as e:
            logger.error(f"❌ [SQLite DB] insert_bet error: {e}")
            _reset_thread_conn()

def update_bet_outcome(round_no: int, outcome: str, profit: float):
    """Updates pending bet outcome."""
    with _db_lock:
        try:
            conn = get_db_connection()
            c = conn.cursor()
            c.execute('''UPDATE bets SET outcome=?, profit=? WHERE round_number=? AND outcome='pending' ''',
                      (outcome, profit, round_no))
            conn.commit()
        except Exception as e:
            logger.error(f"❌ [SQLite DB] update_bet_outcome error: {e}")
            _reset_thread_conn()

def log_session_metric(session_profit: float, win_rate: float, total_bets: int, wins: int, losses: int, max_drawdown: float, sharpe_ratio: float, T: int, M: int):
    """Logs session KPI snapshot."""
    with _db_lock:
        try:
            conn = get_db_connection()
            c = conn.cursor()
            c.execute('''INSERT INTO session_metrics 
                (timestamp, session_profit, win_rate, total_bets, wins, losses, max_drawdown, sharpe_ratio, T, M)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)''',
                (_utc_now_str(), session_profit, win_rate, total_bets, wins, losses, max_drawdown, sharpe_ratio, T, M)
            )
            conn.commit()
        except Exception as e:
            logger.error(f"❌ [SQLite DB] log_session_metric error: {e}")

def get_recent_crashes(limit: int = 1000):
    """Fetches recent crash multipliers for analysis / backtesting, with JSONL fallback."""
    crashes = []
    with _db_lock:
        try:
            conn = get_db_connection()
            c = conn.cursor()
            c.execute('''SELECT crash_multiplier FROM rounds ORDER BY round_number DESC LIMIT ?''', (limit,))
            rows = c.fetchall()
            crashes = [float(r['crash_multiplier']) for r in reversed(rows) if r['crash_multiplier'] is not None]
        except Exception as e:
            logger.error(f"❌ [SQLite DB] get_recent_crashes error: {e}")

    if len(crashes) >= 50:
        return crashes

    # Dual-Source Fallback: read from JSONL if SQLite has insufficient rounds
    try:
        candidate_paths = [
            str(rounds_path()),
            str(PROJECT_ROOT / "round_data" / "all_rounds.jsonl"),
            str(PROJECT_ROOT / "all_rounds.jsonl"),
        ]
        for p in candidate_paths:
            if os.path.exists(p) and os.path.getsize(p) > 0:
                import json
                file_crashes = []
                with open(p, "r", encoding="utf-8", errors="ignore") as f:
                    for line in f:
                        line = line.strip()
                        if line:
                            try:
                                rec = json.loads(line)
                                m = rec.get("crash_multiplier")
                                if m is None:
                                    m = rec.get("multiplier") or rec.get("crash")
                                if m is not None:
                                    file_crashes.append(float(m))
                            except Exception:
                                pass
                if file_crashes:
                    return file_crashes[-limit:] if limit else file_crashes
    except Exception as fallback_err:
        logger.debug(f"JSONL crash fallback error: {fallback_err}")

    return crashes

def get_performance_summary(days: int = 1):
    """Returns aggregated performance for Telegram daily summaries or Dashboard."""
    with _db_lock:
        try:
            conn = get_db_connection()
            c = conn.cursor()
            c.execute('''SELECT 
                COUNT(*) as total_bets,
                SUM(CASE WHEN profit > 0 THEN 1 ELSE 0 END) as wins,
                SUM(CASE WHEN profit < 0 THEN 1 ELSE 0 END) as losses,
                SUM(profit) as total_profit,
                AVG(profit) as avg_profit
                FROM bets 
                WHERE datetime(replace(timestamp, 'T', ' ')) >= datetime('now', '-' || ? || ' days')
                  AND outcome != 'pending' ''', (days,))
            row = c.fetchone()
            if row and row['total_bets']:
                return dict(row)
            return {'total_bets': 0, 'wins': 0, 'losses': 0, 'total_profit': 0.0, 'avg_profit': 0.0}
        except Exception as e:
            logger.error(f"❌ [SQLite DB] get_performance_summary error: {e}")
            return {'total_bets': 0, 'wins': 0, 'losses': 0, 'total_profit': 0.0, 'avg_profit': 0.0}

def get_recent_rounds(limit: int = 100):
    """Fetches recent round records from SQLite."""
    with _db_lock:
        try:
            conn = get_db_connection()
            c = conn.cursor()
            c.execute('''SELECT * FROM rounds ORDER BY round_number DESC LIMIT ?''', (limit,))
            rows = c.fetchall()
            return [dict(r) for r in rows]
        except Exception as e:
            logger.error(f"❌ [SQLite DB] get_recent_rounds error: {e}")
            return []

def get_recent_predictions(limit: int = 100):
    """Fetches recent prediction records from SQLite."""
    with _db_lock:
        try:
            conn = get_db_connection()
            c = conn.cursor()
            c.execute('''SELECT * FROM predictions ORDER BY round_number DESC LIMIT ?''', (limit,))
            rows = c.fetchall()
            return [dict(r) for r in rows]
        except Exception as e:
            logger.error(f"❌ [SQLite DB] get_recent_predictions error: {e}")
            return []

def get_recent_bets(limit: int = 100):
    """Fetches recent bet records from SQLite."""
    with _db_lock:
        try:
            conn = get_db_connection()
            c = conn.cursor()
            c.execute('''SELECT * FROM bets ORDER BY round_number DESC LIMIT ?''', (limit,))
            rows = c.fetchall()
            return [dict(r) for r in rows]
        except Exception as e:
            logger.error(f"❌ [SQLite DB] get_recent_bets error: {e}")
            return []

