"""Shared, deterministic path and configuration helpers for local runtime processes."""

from __future__ import annotations

import hashlib
import json
import math
import os
import copy
from pathlib import Path
from typing import Any, Mapping


def _initial_project_root() -> Path:
    configured = os.environ.get("F35_PROJECT_ROOT", "").strip()
    if configured:
        return Path(configured).expanduser().resolve()
    return Path(__file__).resolve().parent


PROJECT_ROOT = _initial_project_root()


def load_local_env() -> None:
    """Load only the project's local .env without overriding inherited variables."""
    env_path = PROJECT_ROOT / ".env"
    if not env_path.is_file():
        return
    try:
        for raw in env_path.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            key, value = key.strip(), value.strip()
            if value.startswith(("'", '"')) and value.endswith(("'", '"')) and len(value) >= 2:
                value = value[1:-1]
            if key:
                os.environ.setdefault(key, value)
    except OSError as exc:
        raise RuntimeError(f"Cannot read project environment file {env_path}: {exc}") from exc


load_local_env()
_env_project_root = os.environ.get("F35_PROJECT_ROOT", "").strip()
if _env_project_root:
    PROJECT_ROOT = Path(_env_project_root).expanduser().resolve()

_CONFIG_CACHE: dict[str, Any] | None = None
_CONFIG_CACHE_PATH: str | None = None
_CONFIG_CACHE_MTIME_NS: int | None = None


def resolve_path(value: str | os.PathLike[str], *, base: Path = PROJECT_ROOT) -> Path:
    """Resolve an absolute path as-is, otherwise resolve it from the project root."""
    candidate = Path(value).expanduser()
    return candidate.resolve() if candidate.is_absolute() else (base / candidate).resolve()


def config_path() -> Path:
    configured = os.environ.get("F35_CONFIG_FILE", "").strip()
    return resolve_path(configured) if configured else PROJECT_ROOT / "config_enhanced.yaml"


def data_dir(config: Mapping[str, Any] | None = None) -> Path:
    explicit_rounds = (os.environ.get("F35_ROUNDS_FILE") or os.environ.get("AVIATOR_JSONL_PATH") or "").strip()
    if explicit_rounds:
        return resolve_path(explicit_rounds).parent
    configured = os.environ.get("F35_DATA_DIR", "").strip()
    if configured:
        return resolve_path(configured)
    effective = config if config is not None else load_runtime_config()
    from_config = effective.get("data_dir", "round_data")
    return resolve_path(str(from_config or "round_data"))


def rounds_path(config: Mapping[str, Any] | None = None) -> Path:
    explicit = (os.environ.get("F35_ROUNDS_FILE") or os.environ.get("AVIATOR_JSONL_PATH") or "").strip()
    if explicit:
        return resolve_path(explicit)
    return data_dir(config) / "all_rounds.jsonl"


def status_path(name: str, *, env_names: tuple[str, ...] = ()) -> Path:
    for env_name in env_names:
        configured = os.environ.get(env_name, "").strip()
        if configured:
            return resolve_path(configured)
    status_root = os.environ.get("F35_STATUS_DIR", "").strip()
    return resolve_path(name, base=resolve_path(status_root) if status_root else PROJECT_ROOT)


def patterns_path() -> Path:
    configured = os.environ.get("F35_PATTERNS_FILE", "").strip()
    return resolve_path(configured) if configured else PROJECT_ROOT / "patterns.json"


def nro_checkpoint_path() -> Path:
    configured = os.environ.get("F35_NRO_CHECKPOINT_FILE", "").strip()
    return resolve_path(configured) if configured else PROJECT_ROOT / "logs" / "nro_checkpoint.json"


def load_runtime_config(*, refresh: bool = False) -> dict[str, Any]:
    """Load and validate the authoritative YAML config; never silently default it."""
    path = config_path()
    if not path.is_file():
        raise FileNotFoundError(f"Required F-35 configuration was not found: {path}")
    stat = path.stat()
    global _CONFIG_CACHE, _CONFIG_CACHE_PATH, _CONFIG_CACHE_MTIME_NS
    if (
        not refresh
        and _CONFIG_CACHE is not None
        and _CONFIG_CACHE_PATH == str(path)
        and _CONFIG_CACHE_MTIME_NS == stat.st_mtime_ns
    ):
        return copy.deepcopy(_CONFIG_CACHE)
    try:
        import yaml
    except ImportError as exc:
        raise RuntimeError("PyYAML is required to load config_enhanced.yaml; install requirements.txt") from exc
    try:
        with path.open("r", encoding="utf-8") as stream:
            config = yaml.safe_load(stream)
    except Exception as exc:
        raise ValueError(f"Invalid YAML in {path}: {exc}") from exc
    if not isinstance(config, dict):
        raise ValueError(f"Configuration root in {path} must be a mapping")

    for section in ("bot", "strategy"):
        if section in config and not isinstance(config[section], dict):
            raise ValueError(f"Configuration section '{section}' must be a mapping")
    bot = config.setdefault("bot", {})
    strategy = config.setdefault("strategy", {})
    bot.setdefault("auto_bet", False)
    bot.setdefault("dry_run", True)
    if not isinstance(bot["auto_bet"], bool) or not isinstance(bot["dry_run"], bool):
        raise ValueError("bot.auto_bet and bot.dry_run must be explicit YAML booleans")
    if not bot["dry_run"] and os.environ.get("F35_ALLOW_LIVE_MODE", "false").lower() != "true":
        raise ValueError("Live mode is locked. Set F35_ALLOW_LIVE_MODE=true in the local environment to opt in.")
    if "T" in strategy and (not isinstance(strategy["T"], (int, float)) or not math.isfinite(float(strategy["T"])) or int(strategy["T"]) < 1):
        raise ValueError("strategy.T must be a finite positive number")
    if "M" in strategy and (not isinstance(strategy["M"], (int, float)) or not math.isfinite(float(strategy["M"])) or int(strategy["M"]) < 1):
        raise ValueError("strategy.M must be a finite positive number")
    _CONFIG_CACHE = copy.deepcopy(config)
    _CONFIG_CACHE_PATH = str(path)
    _CONFIG_CACHE_MTIME_NS = stat.st_mtime_ns
    return copy.deepcopy(config)


def effective_config_hash(config: Mapping[str, Any]) -> str:
    """Return a stable hash without exposing secret-like values in logs."""
    def scrub(value: Any) -> Any:
        if isinstance(value, Mapping):
            result = {}
            for key, item in value.items():
                if any(word in str(key).lower() for word in ("token", "password", "secret", "api_key", "cookie")):
                    result[str(key)] = "<redacted>" if item else item
                else:
                    result[str(key)] = scrub(item)
            return result
        if isinstance(value, (list, tuple)):
            return [scrub(item) for item in value]
        return value

    payload = json.dumps(scrub(config), sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()
