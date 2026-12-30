"""Local account, session, role and audit controls for the desktop cockpit.

Accounts are provisioned from the local console; there are no default passwords
or web-based bootstrap credentials. The service is intentionally loopback-only.
"""

from __future__ import annotations

import argparse
import getpass
import hashlib
import hmac
import json
import os
import secrets
import sqlite3
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from functools import wraps
from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote, urlparse

from flask import has_request_context, jsonify, redirect, request, session

from runtime_paths import PROJECT_ROOT

ROLES = {"ceo", "supervisor", "user"}
ROLE_PERMISSIONS = {
    "ceo": {"telemetry", "settings", "service_control", "security_admin", "source_access"},
    "supervisor": {"telemetry", "settings", "service_control"},
    "user": {"telemetry", "service_control"},
}
SECURITY_DIR = PROJECT_ROOT / ".security"
DATABASE_PATH = SECURITY_DIR / "access.sqlite3"
SESSION_KEY_PATH = SECURITY_DIR / "session.key"
SESSION_LIFETIME_SECONDS = 8 * 60 * 60
LOGIN_FAILURE_LIMIT = 5
LOGIN_LOCK_SECONDS = 15 * 60
_db_lock = threading.RLock()
_login_failures: dict[str, tuple[int, float]] = {}
_schema_ready = False
_USER_CACHE_TTL_SECONDS = float(os.environ.get("F35_USER_CACHE_TTL_SEC", "2.0"))
_user_cache_lock = threading.Lock()
_user_cache: dict[str, tuple[str, str, str, float]] = {}


def loopback_host(value: str) -> str:
    host = str(value or "127.0.0.1").strip().lower()
    if host not in ("127.0.0.1", "localhost"):
        raise RuntimeError("The desktop app only supports 127.0.0.1 or localhost. Network binding is disabled.")
    return host


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _connection() -> sqlite3.Connection:
    SECURITY_DIR.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(DATABASE_PATH, timeout=5)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA busy_timeout=5000")
    return connection


@contextmanager
def _database():
    connection = _connection()
    try:
        yield connection
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def initialize() -> None:
    global _schema_ready
    if _schema_ready:
        return
    with _db_lock, _database() as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("""CREATE TABLE IF NOT EXISTS users (
            username TEXT PRIMARY KEY COLLATE NOCASE,
            role TEXT NOT NULL CHECK(role IN ('ceo','supervisor','user')),
            password_salt BLOB NOT NULL,
            password_hash BLOB NOT NULL,
            active INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )""")
        db.execute("""CREATE TABLE IF NOT EXISTS security_audit (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp TEXT NOT NULL,
            username TEXT,
            role TEXT,
            event TEXT NOT NULL,
            source TEXT NOT NULL,
            detail TEXT NOT NULL DEFAULT '{}'
        )""")
        db.execute("CREATE INDEX IF NOT EXISTS idx_security_audit_time ON security_audit(timestamp)")
    if not SESSION_KEY_PATH.exists():
        SECURITY_DIR.mkdir(parents=True, exist_ok=True)
        try:
            with SESSION_KEY_PATH.open("xb") as stream:
                stream.write(secrets.token_bytes(48))
        except FileExistsError:
            pass
    _schema_ready = True


def session_key() -> bytes:
    initialize()
    key = SESSION_KEY_PATH.read_bytes()
    if len(key) < 32:
        raise RuntimeError("Security session key is invalid; recover it from a protected backup or reprovision accounts.")
    return key


def _password_hash(password: str, salt: bytes) -> bytes:
    # scrypt is available in Python's standard library and resists GPU cracking.
    return hashlib.scrypt(password.encode("utf-8"), salt=salt, n=2**15, r=8, p=1, maxmem=64 * 1024 * 1024, dklen=32)


def provision_user(username: str, password: str, role: str) -> None:
    normalized = username.strip()
    if not normalized or len(normalized) > 64 or any(ord(char) < 33 for char in normalized):
        raise ValueError("Username must be 1–64 visible characters.")
    if role not in ROLES:
        raise ValueError(f"Role must be one of: {', '.join(sorted(ROLES))}.")
    if len(password) < 14 or len(password) > 256:
        raise ValueError("Use a password between 14 and 256 characters.")
    initialize()
    salt = secrets.token_bytes(16)
    digest = _password_hash(password, salt)
    now = _now()
    with _db_lock, _database() as db:
        existing = db.execute("SELECT role, active FROM users WHERE username=?", (normalized,)).fetchone()
        if existing and existing["active"] and existing["role"] == "ceo" and role != "ceo":
            active_ceos = db.execute("SELECT COUNT(*) FROM users WHERE role='ceo' AND active=1").fetchone()[0]
            if active_ceos <= 1:
                raise ValueError("At least one active CEO account must remain.")
        db.execute("""INSERT INTO users(username, role, password_salt, password_hash, active, created_at, updated_at)
            VALUES(?,?,?,?,1,?,?) ON CONFLICT(username) DO UPDATE SET
            role=excluded.role, password_salt=excluded.password_salt,
            password_hash=excluded.password_hash, active=1, updated_at=excluded.updated_at""",
            (normalized, role, salt, digest, now, now))
    with _user_cache_lock:
        _user_cache.pop(normalized.casefold(), None)
    audit_event(normalized, role, "account_provisioned", {"role": role})


def list_users() -> list[dict[str, Any]]:
    initialize()
    with _database() as db:
        rows = db.execute("SELECT username, role, active, created_at, updated_at FROM users ORDER BY username").fetchall()
    return [dict(row) for row in rows]


def deactivate_user(username: str) -> None:
    initialize()
    with _db_lock, _database() as db:
        row = db.execute("SELECT role, active FROM users WHERE username=?", (username,)).fetchone()
        if not row:
            raise ValueError("Account not found.")
        if row["role"] == "ceo" and row["active"]:
            active_ceos = db.execute("SELECT COUNT(*) FROM users WHERE role='ceo' AND active=1").fetchone()[0]
            if active_ceos <= 1:
                raise ValueError("At least one active CEO account must remain.")
        db.execute("UPDATE users SET active=0, updated_at=? WHERE username=?", (_now(), username))
    with _user_cache_lock:
        _user_cache.pop(username.strip().casefold(), None)
    audit_event(username, row["role"], "account_disabled", {})


def user_count() -> int:
    initialize()
    with _database() as db:
        return int(db.execute("SELECT COUNT(*) FROM users WHERE active=1").fetchone()[0])


def _verify(username: str, password: str) -> dict[str, Any] | None:
    initialize()
    with _database() as db:
        row = db.execute("SELECT username, role, password_salt, password_hash, active, updated_at FROM users WHERE username=?", (username,)).fetchone()
    if not row or not row["active"]:
        # Keep failed known and unknown usernames on the same expensive path.
        _password_hash(password, b"cockpit-invalid-user-salt")
        return None
    try:
        candidate = _password_hash(password, bytes(row["password_salt"]))
    except (ValueError, TypeError):
        return None
    if not hmac.compare_digest(candidate, bytes(row["password_hash"])):
        return None
    return {"username": row["username"], "role": row["role"], "updated_at": row["updated_at"]}


def current_user() -> dict[str, str] | None:
    identity = session.get("identity")
    if not isinstance(identity, dict):
        return None
    try:
        if time.time() - float(session.get("authenticated_at", 0)) > SESSION_LIFETIME_SECONDS:
            session.clear()
            return None
    except (TypeError, ValueError):
        session.clear()
        return None
    username = str(identity.get("username") or "")
    if not username:
        return None
    cache_key = username.casefold()
    now_mono = time.monotonic()
    cached_row = None
    if _USER_CACHE_TTL_SECONDS > 0:
        with _user_cache_lock:
            entry = _user_cache.get(cache_key)
            if entry is not None and entry[3] > now_mono:
                cached_row = entry
    if cached_row is not None:
        c_username, c_role, c_updated_at, _ = cached_row
        if identity.get("updated_at") != c_updated_at:
            session.clear()
            return None
        return {"username": c_username, "role": c_role}
    initialize()
    with _database() as db:
        row = db.execute("SELECT username, role, updated_at FROM users WHERE username=? AND active=1", (username,)).fetchone()
    if not row:
        with _user_cache_lock:
            _user_cache.pop(cache_key, None)
        session.clear()
        return None
    if _USER_CACHE_TTL_SECONDS > 0:
        with _user_cache_lock:
            _user_cache[cache_key] = (row["username"], row["role"], row["updated_at"], now_mono + _USER_CACHE_TTL_SECONDS)
    if identity.get("updated_at") != row["updated_at"]:
        session.clear()
        return None
    return {"username": row["username"], "role": row["role"]}


def audit_event(username: str | None, role: str | None, event: str, detail: dict[str, Any] | None = None) -> None:
    initialize()
    safe_detail = json.dumps(detail or {}, separators=(",", ":"), default=str)[:2000]
    source = request.remote_addr if has_request_context() else "local-console"
    with _db_lock, _database() as db:
        cursor = db.execute("INSERT INTO security_audit(timestamp,username,role,event,source,detail) VALUES(?,?,?,?,?,?)",
                            (_now(), username, role, event[:80], source or "local", safe_detail))
        if cursor.lastrowid % 500 == 0:
            db.execute("DELETE FROM security_audit WHERE id < ?", (cursor.lastrowid - 10000,))


def audit_records(limit: int = 100) -> list[dict[str, Any]]:
    initialize()
    with _database() as db:
        rows = db.execute("SELECT timestamp,username,role,event,source,detail FROM security_audit ORDER BY id DESC LIMIT ?",
                          (max(1, min(500, int(limit))),)).fetchall()
    result = []
    for row in rows:
        item = dict(row)
        try:
            item["detail"] = json.loads(item["detail"])
        except Exception:
            item["detail"] = {}
        result.append(item)
    return result


def authenticate_console(allowed: set[str] | None = None) -> dict[str, str] | None:
    """Prompt for a local account before starting or stopping desktop services."""
    username = input("Cockpit username: ").strip()
    password = getpass.getpass("Cockpit password: ")
    identity = _verify(username, password)
    if not identity or (allowed and identity["role"] not in allowed):
        audit_event(username or None, None, "console_authentication_failed", {})
        print("Authentication failed or this role cannot control the launcher.")
        return None
    audit_event(identity["username"], identity["role"], "launcher_authenticated", {})
    return identity


def allowed_roles(*roles: str) -> Callable:
    def decorate(function: Callable) -> Callable:
        @wraps(function)
        def wrapped(*args: Any, **kwargs: Any):
            identity = current_user()
            if not identity:
                return jsonify({"error": "authentication_required"}), 401
            if identity["role"] not in roles:
                audit_event(identity["username"], identity["role"], "authorization_denied", {"path": request.path, "required": list(roles)})
                return jsonify({"error": "forbidden"}), 403
            return function(*args, **kwargs)
        return wrapped
    return decorate


def _safe_next(value: str | None) -> str:
    login_host = loopback_host(os.environ.get("F35_DASH_HOST", "127.0.0.1"))
    login_port = int(os.environ.get("F35_DASH_PORT", "5000"))
    if not value:
        return f"http://{login_host}:{login_port}/"
    parsed = urlparse(value)
    configured_ports = {5000, 8050, 8051}
    for name, fallback in (("F35_DASH_PORT", 5000), ("F35_CHART_LIVE_PORT", 8050), ("CHARTPRO_PORT", 8051)):
        try:
            configured_ports.add(int(os.environ.get(name, fallback)))
        except (TypeError, ValueError):
            pass
    if parsed.scheme == "http" and parsed.hostname in ("127.0.0.1", "localhost") and parsed.port in configured_ports:
        return value
    if value.startswith("/") and not value.startswith("//"):
        return f"http://{login_host}:{login_port}" + value
    return f"http://{login_host}:{login_port}/"


def install_auth(app: Any, *, service_name: str, dashboard_port: int = 5000) -> None:
    """Install the shared signed-session login gate on a Flask service."""
    app.secret_key = session_key()
    app.config.update(
        SESSION_COOKIE_NAME="f35_local_session",
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SECURE=False,  # loopback HTTP only; enforce TLS before any remote deployment
        SESSION_COOKIE_SAMESITE="Lax",
        PERMANENT_SESSION_LIFETIME=SESSION_LIFETIME_SECONDS,
        SESSION_REFRESH_EACH_REQUEST=True,
        MAX_CONTENT_LENGTH=2 * 1024 * 1024,
    )

    @app.after_request
    def local_security_headers(response: Any):
        response.headers["X-Content-Type-Options"] = "nosniff"
        if request.path.startswith(("/login", "/auth/")):
            response.headers["X-Frame-Options"] = "DENY"
        else:
            response.headers["Content-Security-Policy"] = "frame-ancestors 'self' http://127.0.0.1:* http://localhost:*"
        response.headers["Referrer-Policy"] = "no-referrer"
        if request.path.startswith(("/api/", "/auth/", "/_dash-")) or request.path in ("/", "/login"):
            response.headers["Cache-Control"] = "no-store, max-age=0"
        return response
    login_host = loopback_host(os.environ.get("F35_DASH_HOST", "127.0.0.1"))
    login_url = f"http://{login_host}:{dashboard_port}/login"

    @app.before_request
    def require_local_identity():
        path = request.path or ""
        is_public_brand_image = (
            ".." not in path.split("/")
            and (
                path in ("/cockpit-badge.png", "/cockpit-backdrop.png", "/favicon.ico")
                or path.startswith(("/assets/images/", "/src/assets/images/"))
            )
        )
        if (
            request.endpoint == "healthz"
            or path in ("/login", "/auth/login", "/auth/logout", "/auth/me")
            or is_public_brand_image
        ):
            return None
        identity = current_user()
        if identity:
            request.f35_identity = identity
            return None
        if request.path.startswith(("/api/", "/_dash-", "/_favicon")) or request.is_json:
            return jsonify({"error": "authentication_required", "login": login_url}), 401
        destination = request.url
        return redirect(f"{login_url}?next={quote(destination, safe='')}")

    @app.get("/auth/me")
    def auth_me():
        identity = current_user()
        if not identity:
            return jsonify({"authenticated": False, "setup_required": user_count() == 0})
        return jsonify({"authenticated": True, "user": identity, "permissions": sorted(ROLE_PERMISSIONS[identity["role"]]), "csrf": session.get("csrf")})

    @app.post("/auth/login")
    def auth_login():
        origin = urlparse(request.headers.get("Origin", ""))
        origin_port = origin.port or (443 if origin.scheme == "https" else 80)
        configured_ports = {5000, 8050, 8051}
        for name, fallback in (("F35_DASH_PORT", 5000), ("F35_CHART_LIVE_PORT", 8050), ("CHARTPRO_PORT", 8051)):
            try:
                configured_ports.add(int(os.environ.get(name, fallback)))
            except (TypeError, ValueError):
                pass
        if origin.hostname not in ("127.0.0.1", "localhost") or origin_port not in configured_ports:
            return jsonify({"error": "Sign-in must start from a Cockpit page on this PC."}), 403
        peer = request.remote_addr or "local"
        attempts, locked_until = _login_failures.get(peer, (0, 0.0))
        if time.monotonic() < locked_until:
            return jsonify({"error": "Sign-in temporarily unavailable. Try again later."}), 429
        body = request.get_json(silent=True) or {}
        username = str(body.get("username", "")).strip()
        password = str(body.get("password", ""))
        identity = _verify(username, password) if username and password else None
        if not identity:
            attempts += 1
            _login_failures[peer] = (0, time.monotonic() + LOGIN_LOCK_SECONDS) if attempts >= LOGIN_FAILURE_LIMIT else (attempts, 0.0)
            audit_event(username or None, None, "login_failed", {})
            return jsonify({"error": "Invalid username or password."}), 401
        _login_failures.pop(peer, None)
        session.clear()
        session.permanent = True
        session["identity"] = identity
        session["authenticated_at"] = time.time()
        session["csrf"] = secrets.token_urlsafe(32)
        audit_event(identity["username"], identity["role"], "login_succeeded", {})
        return jsonify({"authenticated": True, "user": {"username": identity["username"], "role": identity["role"]}, "next": _safe_next(body.get("next"))})

    @app.post("/auth/logout")
    def auth_logout():
        identity = current_user()
        if request.headers.get("X-F35-CSRF") != session.get("csrf"):
            return jsonify({"error": "csrf_validation_failed"}), 403
        if identity:
            audit_event(identity["username"], identity["role"], "logout", {})
        session.clear()
        return jsonify({"authenticated": False})

    @app.before_request
    def require_csrf_for_mutations():
        if request.method in ("GET", "HEAD", "OPTIONS") or request.path in ("/auth/login",):
            return None
        if request.path.startswith("/_dash-"):
            origin = request.headers.get("Origin", "")
            host = request.host.split(":", 1)[0]
            if origin:
                parsed_origin = urlparse(origin)
                if parsed_origin.scheme in ("http", "https") and parsed_origin.hostname == host:
                    return None
        if request.headers.get("X-F35-CSRF") != session.get("csrf"):
            return jsonify({"error": "csrf_validation_failed"}), 403

    # Expose an identity and CSRF token only to an authenticated local client.
    app.config["F35_SERVICE_NAME"] = service_name


def _cli() -> int:
    parser = argparse.ArgumentParser(description="Manage local Cockpit user accounts.")
    commands = parser.add_subparsers(dest="command", required=True)
    create = commands.add_parser("create-user", help="Create or reset a local account (password is prompted securely).")
    create.add_argument("--username", required=True)
    create.add_argument("--role", choices=sorted(ROLES), required=True)
    args = parser.parse_args()
    initialize()
    password = getpass.getpass("New password (14+ characters): ")
    confirm = getpass.getpass("Confirm password: ")
    if not hmac.compare_digest(password, confirm):
        print("Passwords did not match.")
        return 2
    try:
        provision_user(args.username, password, args.role)
    except (ValueError, sqlite3.Error) as exc:
        print(f"Account was not created: {exc}")
        return 2
    print(f"Created {args.role} account '{args.username}'. Sign in at http://127.0.0.1:5000/login")
    print("Keep .security/session.key and .security/access.sqlite3 private and include them in protected backups.")
    return 0


if __name__ == "__main__":
    raise SystemExit(_cli())
