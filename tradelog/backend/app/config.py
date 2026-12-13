from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """All settings come from environment variables (see .env.example)."""

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    database_url: str = "sqlite:///./dev.db"

    # App login (single user)
    app_password: str = "changeme"
    jwt_secret: str = "dev-only-secret-change-me"
    jwt_days: int = 30

    # Kite Connect
    kite_api_key: str = ""
    kite_api_secret: str = ""
    fernet_key: str = ""  # encrypts the Kite access token at rest

    # Where the browser is sent after Kite login (must be reachable from phone + PC)
    public_base_url: str = "http://localhost:8080"

    upload_dir: str = "./uploads"
    state_dir: str = "./state"  # markers read by the VM's Friday power-off timer
    import_dir: str = "./imports"

    enable_scheduler: bool = True
    sync_intraday: bool = False  # poll every 5 min during market hours

    # Telegram bot: Kite login from anywhere + daily/weekly reports (empty token = off)
    telegram_bot_token: str = ""
    telegram_chat_id: str = ""          # only this chat may use the bot
    telegram_login_reminder: str = "08:30"  # HH:MM IST, Mon-Fri; empty = no reminder
    telegram_daily_report: bool = True   # after the 15:45 sync, Mon-Fri
    telegram_weekly_report: bool = True  # Friday, right after the daily report
    login_reminder_until: str = "09:10"  # keep reminding every 10 min until both logins are done

    # Paper trading through OpenAlgo (Analyzer / sandbox mode). Empty OPENALGO_URL = paper trading off.
    openalgo_url: str = ""               # e.g. http://openalgo:5000 (inside the compose network)
    openalgo_api_key: str = ""           # OpenAlgo > API Key
    openalgo_ui_url: str = ""            # the link sent on Telegram for the OpenAlgo Kite login (Tailscale URL)
    openalgo_exchange: str = "NSE"
    paper_only: bool = True              # must stay true: the executor refuses to run otherwise
    paper_capital: float = 500000        # used to size external calls (your real capital, not the sandbox's 1 Cr)
    paper_risk_pct: float = 1.0          # risk per external call, % of paper_capital
    paper_max_position_pct: float = 20.0 # cap per position, % of paper_capital
    slippage_bps: float = 5.0            # added against you on every paper fill (ledger P&L)
    round_trip_cost_pct: float = 0.30    # charges, same as the pipeline's costs.round_trip_pct
    paper_take_actions: str = "TAKE,TAKE_REDUCED"
    paper_entry_window: int = 5          # sessions an entry order stays valid (pipeline entry_window_days)
    paper_max_hold: int = 20             # sessions before a time exit (pipeline horizon_days)
    paper_trail_atr: float = 2.0         # pipeline after_t1.trail_atr
    paper_calls_deadline: str = "08:55"  # warn if today's watchlist isn't loaded by then

    # Files shared with the pipeline and the VM
    watchlist_dir: str = ""              # watchlist market_data root (read-only): <date>/trade_plan.csv, reference/
    ledger_dir: str = "./ledger"         # daily ledger folders + paper_outcomes.csv
    external_calls_bucket: str = ""      # GCS bucket for external calls; empty = use external_calls_dir
    external_calls_dir: str = "./external_calls"  # local stand-in for the bucket (dev / tests)


settings = Settings()
