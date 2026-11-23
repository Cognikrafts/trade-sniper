"""Configuration: dataclass defaults, optionally overridden by a YAML/JSON file."""
from __future__ import annotations
import json
import os
from dataclasses import dataclass, field


@dataclass
class HttpConfig:
    min_delay_s: float = 1.0          # polite gap between requests to one host
    jitter_s: float = 0.5             # random extra delay (avoids bot-like regularity)
    max_retries: int = 5
    timeout_s: float = 20.0
    backoff_base_s: float = 2.0       # exponential backoff with full jitter
    backoff_cap_s: float = 60.0
    circuit_fail_threshold: int = 5   # consecutive failed calls before the circuit opens
    circuit_cooldown_s: float = 600.0 # stop calling a failing source for this long


@dataclass
class PollingConfig:
    meeting_day_start: str = "09:00"          # IST; start fast polling on board-meeting day
    meeting_day_end: str = "23:59"
    meeting_day_interval_min: int = 10        # Reg 30: results due within 30 min of meeting end
    watch_interval_min: int = 60              # meeting passed / filing awaiting XBRL
    baseline_sweep_times: tuple = ("08:00", "23:30")
    calendar_refresh_min: int = 120
    revision_watch_days: int = 30             # keep watching for revised filings after deadline
    lookback_days: int = 3                    # every sweep re-reads the last N days (late listings)
    partial_wait_hours: int = 48              # standalone arrived; wait this long for consolidated
    expected_window_days: int = 2             # +/- days around the history-estimated date
    retry_min: int = 5                        # retry interval after a failed sweep
    filed_wait_hours: int = 24                # FILED but nothing parsed for this long -> stalled,
                                              # fall back to WATCHING/OVERDUE logic + FILED_STALLED alert


@dataclass
class DeadlineConfig:
    quarterly_days: int = 45                  # SEBI LODR Reg 33 (Q1-Q3)
    annual_days: int = 60                     # SEBI LODR Reg 33 (annual audited)
    missed_after_days: int = 15               # OVERDUE -> MISSED after deadline + N days
    give_up_after_days: int = 60              # stop polling MISSED events after deadline + N days


@dataclass
class ValidationConfig:
    qoq_change_limit: float = 3.0             # flag revenue change > 3x or < 1/3x vs prior quarter
    bs_identity_tol: float = 0.02
    eps_tol: float = 0.30                     # loose: weighted shares differ from period-end shares
    min_core_coverage: float = 0.5            # share of core concepts found (taxonomy-drift detector)


@dataclass
class ScoreConfig:
    """F / Z / M scores (pipeline/scores.py) and the default screen (pipeline/screen.py)."""
    enabled: bool = True                      # compute scores after every parse
    m_max: float = -1.78                      # Beneish 8-variable: M above this = likely manipulator
    m5_max: float = -2.22                     # Beneish 5-variable fallback threshold
    # --- default screen ("good" stocks) ---
    min_f: int = 7                            # Piotroski: 8-9 strong, 7 good, <=3 weak
    min_f_tests: int = 7                      # at least this many of the 9 tests had data
    min_z: float = 2.60                       # Altman Z'' safe zone
    require_m: bool = True                    # exclude stocks whose M-Score can't be computed
    max_age_days: int = 400                   # ignore scores whose period end is older than this
    exclude_financials: bool = True           # banks/NBFCs/insurers: models not meaningful


@dataclass
class FundamentalsConfig:
    """Value / quality / growth / DCF metrics (pipeline/metrics.py) and the combined screen."""
    enabled: bool = True                      # compute metrics after every parse
    # --- DCF: V = sum FCF_t/(1+r)^t + TV/(1+r)^N, TV = FCF_N (1+g)/(r-g)
    discount_rate: float = 0.12               # r: cost of equity/capital (India, nominal INR)
    terminal_growth: float = 0.05             # g: long-run nominal growth; must be < r
    forecast_years: int = 5                   # N
    growth_floor: float = 0.0                 # FCF growth for years 1..N = TTM revenue growth,
    growth_cap: float = 0.20                  #   clamped to [floor, cap]
    default_tax_rate: float = 0.25            # for ROIC when the effective rate is unusable
    margin_quarters: int = 8                  # quarters used for margin stability
    min_margin_quarters: int = 4
    market_cap_max_age_days: int = 10         # valuation: ignore older market caps
    # --- combined screen (screen-all): applied on top of the F/Z/M screen
    max_pe: float = 40.0
    max_ev_ebitda: float = 25.0
    min_roe: float = 0.12
    min_roic: float = 0.10
    max_accruals: float = 0.10                # Sloan: higher accruals -> lower future returns
    min_revenue_growth: float = 0.0
    min_margin_of_safety: float | None = None # e.g. 0.2 = price at least 20% below DCF value
    min_eps_revision: float | None = None     # e.g. 0.0 = consensus EPS not cut (needs estimates)
    revision_lookback_days: int = 90          # estimate revision window
    require_valuation: bool = False           # drop stocks without a market cap (P/E etc.)
    apply_fzm: bool = True                    # screen-all starts from the F/Z/M "good" list

    def validate(self):
        if self.discount_rate <= self.terminal_growth:
            raise ValueError("fundamentals.discount_rate must be greater than terminal_growth")
        if self.forecast_years < 1:
            raise ValueError("fundamentals.forecast_years must be >= 1")
        if self.growth_floor > self.growth_cap:
            raise ValueError("fundamentals.growth_floor must be <= growth_cap")


@dataclass
class RankWeights:
    value: float = 1.0
    quality: float = 1.0
    momentum: float = 1.0


@dataclass
class RankConfig:
    """Value + quality + momentum ranking (pipeline/rank.py, see rank_readme.md)."""
    enabled: bool = True                      # tick ranks on rebalance days (needs prices)
    prices_dir: str = ""                      # tick loads new/changed *.csv price files from here ("" = off)
    catchup_days: int = 5                     # rank a missed rebalance up to this many days late
    top_n: int = 20                           # stocks in the portfolio
    buffer_n: int = 40                        # a held stock stays while its rank <= this
    universe_top_by_mcap: int = 200           # keep only the N largest by market cap (0 = off)
    min_traded_value_cr: float = 5.0          # average daily traded value, INR crore
    liquidity_days: int = 63                  # trading days for the average traded value
    exclude_financials: bool = True
    safety_filter: bool = True                # drop Z'' distress or Beneish m_flag = 1 (unscored kept)
    weights: RankWeights = field(default_factory=RankWeights)
    momentum_months: int = 12
    skip_months: int = 1
    price_max_gap_days: int = 10              # price used for momentum may be at most this stale
    market_cap_max_age_days: int = 10         # loaded market caps older than this are ignored
    derive_market_cap: bool = True            # no loaded market cap -> last close x metrics.shares
    rebalance_dates: tuple = ("08-20", "11-20", "02-20", "06-05")   # MM-DD, IST
    rebalance_time: str = "09:30"             # as_of time on rebalance day
    cost_bps: float = 40.0                    # round-trip cost per unit of portfolio replaced
    benchmark_symbol: str = "NIFTY500_TRI"
    min_reliable_periods: int = 20            # backtests with fewer periods are flagged unreliable
    telegram_summary: bool = False

    def validate(self):
        if self.top_n < 1:
            raise ValueError("rank.top_n must be >= 1")
        if self.buffer_n < self.top_n:
            raise ValueError("rank.buffer_n must be >= rank.top_n")
        w = (self.weights.value, self.weights.quality, self.weights.momentum)
        if any(x is None or x < 0 for x in w) or sum(w) <= 0:
            raise ValueError("rank.weights must all be >= 0 with a positive sum")
        if not 0 <= self.skip_months < self.momentum_months:
            raise ValueError("rank.skip_months must be >= 0 and < rank.momentum_months")
        if self.catchup_days < 0 or self.liquidity_days < 1 or self.price_max_gap_days < 0:
            raise ValueError("rank.catchup_days/price_max_gap_days must be >= 0 and liquidity_days >= 1")
        if self.universe_top_by_mcap < 0:
            raise ValueError("rank.universe_top_by_mcap must be >= 0")
        if not self.rebalance_dates:
            raise ValueError("rank.rebalance_dates must not be empty")
        from datetime import date as _d
        for s in self.rebalance_dates:
            try:
                mm, dd = str(s).split("-")
                if len(mm) != 2 or len(dd) != 2:
                    raise ValueError
                _d(2024, int(mm), int(dd))            # leap year: allows 02-29 syntactically
            except ValueError:
                raise ValueError(f"rank.rebalance_dates: {s!r} is not a valid MM-DD date") from None
        try:
            h, m = (int(x) for x in str(self.rebalance_time).split(":"))
            if not (0 <= h < 24 and 0 <= m < 60):
                raise ValueError
        except ValueError:
            raise ValueError(f"rank.rebalance_time: {self.rebalance_time!r} is not HH:MM") from None


@dataclass
class TelegramConfig:
    """Telegram Bot API notifications. Create a bot with @BotFather to get the token; the chat_id
    is your user id, a group id (negative, e.g. -100123...) or a channel '@name'.
    Env vars TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID override these (keeps the token out of files)."""
    enabled: bool = False
    bot_token: str = ""                       # the bot's API key, e.g. 123456:ABC-DEF...
    chat_id: str = ""                         # one id, or several separated by commas
    min_level: str = "WARN"                   # INFO / WARN / ERROR: lowest level that is sent
    timeout_s: float = 10.0
    disable_notification: bool = False        # True -> deliver silently (no sound)

    def chat_ids(self) -> list[str]:
        return [c.strip() for c in str(self.chat_id or "").split(",") if c.strip()]

    @property
    def active(self) -> bool:
        return bool(self.enabled and self.bot_token and self.chat_ids())


@dataclass
class RefDataConfig:
    """Daily NSE reference snapshot for trade_sniper's agent_trader (pipeline/refdata/).
    Every dataset is required: if any fails, the snapshot is incomplete and agent_trader makes
    no new buys that day (RULEBOOK-IN v1.0 Step 2d, fail closed). Exits are unaffected."""
    out_dir: str = "data/refdata"             # reference_snapshot_<trade date>.json
    manual_dir: str = "data/refdata/manual"   # <dataset>_<trade date>.csv overrides a blocked source
    lock_file: str = "data/refdata.lock"      # separate from the tick lock (both may run at once)
    keep_days: int = 30                       # delete older snapshot files
    eod_series: tuple = ("EQ", "BE", "BZ")    # equity series kept from bhavcopy / 52-week file
    ca_lookback_days: int = 10                # corporate actions: ex-dates from trade date - N ...
    ca_lookahead_days: int = 30               # ... to trade date + N (P27: +/-5 trading days)
    bm_lookback_days: int = 7                 # board meetings window (P26: -5/+2 trading days)
    bm_lookahead_days: int = 30


@dataclass
class Config:
    db_path: str = "data/pipeline.db"
    raw_dir: str = "data/raw"
    log_file: str = "data/pipeline.log"
    lock_file: str = "data/tick.lock"
    holidays_file: str = "holidays.csv"
    use_jugaad: bool = False                  # opt-in: jugaad-xbrl cross-check API not yet verified
    max_download_attempts: int = 8            # DEAD needs BOTH this many attempts ...
    download_give_up_hours: int = 72          # ... AND this much time since discovery
    download_retry_base_min: int = 5          # download retry backoff: base * 2^(n-1) minutes ...
    download_retry_cap_min: int = 120         # ... capped here
    max_parse_attempts: int = 3
    alert_webhook: str = ""                   # optional Slack/Teams incoming webhook
    telegram: TelegramConfig = field(default_factory=TelegramConfig)
    scores: ScoreConfig = field(default_factory=ScoreConfig)
    fundamentals: FundamentalsConfig = field(default_factory=FundamentalsConfig)
    rank: RankConfig = field(default_factory=RankConfig)
    http: HttpConfig = field(default_factory=HttpConfig)
    polling: PollingConfig = field(default_factory=PollingConfig)
    deadlines: DeadlineConfig = field(default_factory=DeadlineConfig)
    validation: ValidationConfig = field(default_factory=ValidationConfig)
    refdata: RefDataConfig = field(default_factory=RefDataConfig)


def _merge(obj, data: dict) -> None:
    for k, v in (data or {}).items():
        if not hasattr(obj, k):
            raise ValueError(f"Unknown config key: {k}")
        cur = getattr(obj, k)
        if hasattr(cur, "__dataclass_fields__") and isinstance(v, dict):
            _merge(cur, v)
        else:
            setattr(obj, k, tuple(v) if isinstance(cur, tuple) else v)


def load_config(path: str | None = None) -> Config:
    cfg = Config()
    if path and os.path.exists(path):
        with open(path, encoding="utf-8") as fh:
            if path.endswith((".yaml", ".yml")):
                import yaml
                data = yaml.safe_load(fh) or {}
            else:
                data = json.load(fh)
        _merge(cfg, data)
    _apply_env(cfg)
    cfg.fundamentals.validate()
    cfg.rank.validate()
    return cfg


def _apply_env(cfg: Config, env=os.environ) -> None:
    """Secrets from the environment win over the file. Setting the token via env enables Telegram."""
    tg = cfg.telegram
    if env.get("TELEGRAM_BOT_TOKEN"):
        tg.bot_token = env["TELEGRAM_BOT_TOKEN"].strip()
        tg.enabled = True if env.get("TELEGRAM_ENABLED") is None else tg.enabled
    if env.get("TELEGRAM_CHAT_ID"):
        tg.chat_id = env["TELEGRAM_CHAT_ID"].strip()
    if env.get("TELEGRAM_ENABLED") is not None:
        tg.enabled = env["TELEGRAM_ENABLED"].strip().lower() in ("1", "true", "yes", "on")
    tg.chat_id = str(tg.chat_id or "")         # YAML reads numeric ids as int
    tg.min_level = str(tg.min_level or "WARN").upper()
    if tg.min_level not in LEVELS:
        raise ValueError(f"telegram.min_level must be one of {list(LEVELS)}, got {tg.min_level!r}")


LEVELS = {"INFO": 0, "WARN": 1, "ERROR": 2}
