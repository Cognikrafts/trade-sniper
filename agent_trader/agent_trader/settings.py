"""Runtime settings (environment) + rulebook parameters (config/params.yaml).

Environment (non-secret, /etc/trade-sniper/agent_trader.env on the VM):
    MODE                  PAPER (default) | LIVE
    BROKER                openalgo (default) | sim
    DATA_DIR              /var/lib/agent_trader
    OPENALGO_URL          http://127.0.0.1:5000
    WATCHLIST_SOURCE      gcs (default on the VM) | dir
    WATCHLIST_BUCKET      trade-sniper-watchlist
    WATCHLIST_DIR         <DATA_DIR>/inbox  (used when WATCHLIST_SOURCE=dir)
    NSE_DATA_REFDATA_DIR  /var/lib/nse_data/refdata
    HOLIDAYS_FILE         /etc/trade-sniper/holidays.csv
    GCP_PROJECT / VERTEX_PROJECT   project for Secret Manager / Vertex AI
    TELEGRAM_CHAT_ID
Secrets (never in files): OPENALGO_API_KEY / TELEGRAM_BOT_TOKEN from the environment, or
Secret Manager names OPENALGO_API_KEY_SECRET / TELEGRAM_BOT_TOKEN_SECRET (read via the VM
service account).
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from . import RULEBOOK_VERSION

PKG_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_PARAMS = PKG_ROOT / "config" / "params.yaml"

# LIVE trading is locked in code. Unlocking it is a deliberate two-step change:
# set LIVE_ENABLED = True here (code review + CHANGE LOG row) AND MODE=LIVE in the environment.
LIVE_ENABLED = False


class ConfigError(Exception):
    pass


@dataclass
class Settings:
    mode: str = "PAPER"
    broker: str = "openalgo"
    data_dir: str = "data"
    openalgo_url: str = "http://127.0.0.1:5000"
    openalgo_api_key: str = ""
    watchlist_source: str = "dir"
    watchlist_bucket: str = ""
    watchlist_dir: str = ""
    refdata_dir: str = "data/refdata"
    holidays_file: str = ""
    gcp_project: str = ""
    telegram_bot_token: str = ""
    telegram_chat_id: str = ""
    orders_enabled: bool = False          # ORDERS_ENABLED: engine proposals are sent to execution (paper/live)
    claude_enabled: bool = False
    claude_model: str = ""
    claude_region: str = "global"
    params_path: str = str(DEFAULT_PARAMS)
    params: dict = field(default_factory=dict)

    @property
    def db_path(self) -> str:
        return os.path.join(self.data_dir, "agent_trader.sqlite")

    @property
    def reports_dir(self) -> str:
        return os.path.join(self.data_dir, "reports")

    @property
    def log_path(self) -> str:
        return os.path.join(self.data_dir, "agent_trader.log")


def load_params(path: str | os.PathLike = DEFAULT_PARAMS) -> dict:
    with open(path, encoding="utf-8") as fh:
        p = yaml.safe_load(fh) or {}
    if p.get("rulebook_version") != RULEBOOK_VERSION:
        raise ConfigError(f"params rulebook_version {p.get('rulebook_version')!r} != {RULEBOOK_VERSION!r} (G14)")
    return p


def _bool(v) -> bool:
    return str(v).strip().lower() in ("1", "true", "yes", "on")


def _secret_from_manager(project: str, name: str) -> str:
    """'' when unset/empty/unreachable: the service keeps running and reports LOGIN NEEDED instead
    of crash-looping (the error is logged; nothing can be traded without the key)."""
    if not (project and name):
        return ""
    from .gcp import GcpError, access_secret   # lazy: only on the VM
    try:
        return access_secret(project, name)
    except (GcpError, KeyError, ValueError) as e:
        import logging
        logging.getLogger("agent_trader.settings").error("secret %s unavailable: %s", name, e)
        return ""


def load_settings(env=os.environ) -> Settings:
    mode = env.get("MODE", "PAPER").strip().upper()
    if mode not in ("PAPER", "LIVE"):
        raise ConfigError(f"MODE must be PAPER or LIVE, got {mode!r}")
    if mode == "LIVE" and not LIVE_ENABLED:
        raise ConfigError("MODE=LIVE requested but LIVE_ENABLED is False in settings.py (deliberate lock)")
    data_dir = env.get("DATA_DIR", "data")
    project = env.get("GCP_PROJECT") or env.get("VERTEX_PROJECT", "")
    s = Settings(
        mode=mode,
        broker=env.get("BROKER", "openalgo").strip().lower(),
        data_dir=data_dir,
        openalgo_url=env.get("OPENALGO_URL", "http://127.0.0.1:5000").rstrip("/"),
        watchlist_source=env.get("WATCHLIST_SOURCE", "gcs" if env.get("WATCHLIST_BUCKET") else "dir").lower(),
        watchlist_bucket=env.get("WATCHLIST_BUCKET", ""),
        watchlist_dir=env.get("WATCHLIST_DIR", os.path.join(data_dir, "inbox")),
        refdata_dir=env.get("NSE_DATA_REFDATA_DIR", os.path.join(data_dir, "refdata")),
        holidays_file=env.get("HOLIDAYS_FILE", ""),
        gcp_project=project,
        telegram_chat_id=env.get("TELEGRAM_CHAT_ID", ""),
        orders_enabled=_bool(env.get("ORDERS_ENABLED", "false")),
        claude_enabled=_bool(env.get("CLAUDE_ENABLED", "false")),
        claude_model=env.get("CLAUDE_MODEL", ""),
        claude_region=env.get("CLAUDE_REGION", "global"),
        params_path=env.get("PARAMS_FILE", str(DEFAULT_PARAMS)),
    )
    if s.claude_enabled and not (s.claude_model and project):
        raise ConfigError("CLAUDE_ENABLED needs CLAUDE_MODEL and GCP_PROJECT")
    s.openalgo_api_key = env.get("OPENALGO_API_KEY") or _secret_from_manager(project, env.get("OPENALGO_API_KEY_SECRET", ""))
    s.telegram_bot_token = env.get("TELEGRAM_BOT_TOKEN") or _secret_from_manager(
        project, env.get("TELEGRAM_BOT_TOKEN_SECRET", ""))
    if s.broker not in ("openalgo", "sim"):
        raise ConfigError(f"BROKER must be openalgo or sim, got {s.broker!r}")
    if s.watchlist_source not in ("gcs", "dir"):
        raise ConfigError(f"WATCHLIST_SOURCE must be gcs or dir, got {s.watchlist_source!r}")
    if s.watchlist_source == "gcs" and not s.watchlist_bucket:
        raise ConfigError("WATCHLIST_SOURCE=gcs needs WATCHLIST_BUCKET")
    s.params = load_params(s.params_path)
    return s
