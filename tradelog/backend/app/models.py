"""Database schema.

Layers:
  1. Raw broker data  (orders, fills, snapshots)  - written only by sync/import
  2. Journal trades   (round trips built from fills) - rebuilt any time
  3. Your input       (reviews, tags, strategies, daily reviews) - never touched by sync

Journal trades have a deterministic `key`, so reviews keyed by it survive a rebuild.
"""
from datetime import date, datetime
from typing import Any

from sqlalchemy import (JSON, Boolean, Column, Date, DateTime, Float, ForeignKey,
                        Integer, String, Table, Text, UniqueConstraint)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .db import Base

# ---------------------------------------------------------------- broker / sync

class KiteSession(Base):
    __tablename__ = "kite_session"
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[str] = mapped_column(String(32))
    user_name: Mapped[str | None] = mapped_column(String(128))
    access_token_enc: Mapped[str] = mapped_column(Text)
    login_at: Mapped[datetime] = mapped_column(DateTime)


class SyncLog(Base):
    __tablename__ = "sync_log"
    id: Mapped[int] = mapped_column(primary_key=True)
    run_at: Mapped[datetime] = mapped_column(DateTime)
    kind: Mapped[str] = mapped_column(String(32))      # kite / csv / rebuild
    status: Mapped[str] = mapped_column(String(16))    # ok / error
    records: Mapped[dict | None] = mapped_column(JSON)
    message: Mapped[str | None] = mapped_column(Text)


class Order(Base):
    __tablename__ = "orders"
    order_id: Mapped[str] = mapped_column(String(40), primary_key=True)
    exchange_order_id: Mapped[str | None] = mapped_column(String(40))
    tradingsymbol: Mapped[str] = mapped_column(String(64), index=True)
    exchange: Mapped[str] = mapped_column(String(8))
    product: Mapped[str | None] = mapped_column(String(8))
    variety: Mapped[str | None] = mapped_column(String(16))
    order_type: Mapped[str | None] = mapped_column(String(16))
    transaction_type: Mapped[str] = mapped_column(String(4))
    quantity: Mapped[float] = mapped_column(Float)
    price: Mapped[float | None] = mapped_column(Float)
    trigger_price: Mapped[float | None] = mapped_column(Float)
    average_price: Mapped[float | None] = mapped_column(Float)
    filled_quantity: Mapped[float | None] = mapped_column(Float)
    status: Mapped[str | None] = mapped_column(String(32))
    status_message: Mapped[str | None] = mapped_column(Text)
    tag: Mapped[str | None] = mapped_column(String(32))
    order_time: Mapped[datetime | None] = mapped_column(DateTime, index=True)
    raw: Mapped[dict | None] = mapped_column(JSON)


class Fill(Base):
    """One execution. uid = '<exchange>:<trade_id>' so API + CSV imports dedupe."""
    __tablename__ = "fills"
    uid: Mapped[str] = mapped_column(String(64), primary_key=True)
    trade_id: Mapped[str] = mapped_column(String(40))
    order_id: Mapped[str | None] = mapped_column(String(40))
    exchange: Mapped[str] = mapped_column(String(8))
    tradingsymbol: Mapped[str] = mapped_column(String(64), index=True)
    instrument_token: Mapped[int | None] = mapped_column(Integer)
    product: Mapped[str | None] = mapped_column(String(8))   # CNC/MIS/NRML (None for CSV)
    transaction_type: Mapped[str] = mapped_column(String(4))  # BUY/SELL
    quantity: Mapped[float] = mapped_column(Float)
    price: Mapped[float] = mapped_column(Float)
    fill_time: Mapped[datetime] = mapped_column(DateTime, index=True)
    source: Mapped[str] = mapped_column(String(8))            # kite/csv/openalgo
    account: Mapped[str] = mapped_column(String(8), default="live", server_default="live", index=True)  # live/paper
    raw: Mapped[dict | None] = mapped_column(JSON)


class HoldingSnapshot(Base):
    __tablename__ = "holding_snapshots"
    date: Mapped[date] = mapped_column(Date, primary_key=True)
    exchange: Mapped[str] = mapped_column(String(8), primary_key=True)
    tradingsymbol: Mapped[str] = mapped_column(String(64), primary_key=True)
    isin: Mapped[str | None] = mapped_column(String(16))
    quantity: Mapped[float] = mapped_column(Float)
    average_price: Mapped[float | None] = mapped_column(Float)
    last_price: Mapped[float | None] = mapped_column(Float)
    close_price: Mapped[float | None] = mapped_column(Float)
    pnl: Mapped[float | None] = mapped_column(Float)
    day_change_pct: Mapped[float | None] = mapped_column(Float)


class PositionSnapshot(Base):
    __tablename__ = "position_snapshots"
    date: Mapped[date] = mapped_column(Date, primary_key=True)
    exchange: Mapped[str] = mapped_column(String(8), primary_key=True)
    tradingsymbol: Mapped[str] = mapped_column(String(64), primary_key=True)
    product: Mapped[str] = mapped_column(String(8), primary_key=True)
    quantity: Mapped[float] = mapped_column(Float)
    average_price: Mapped[float | None] = mapped_column(Float)
    last_price: Mapped[float | None] = mapped_column(Float)
    pnl: Mapped[float | None] = mapped_column(Float)
    m2m: Mapped[float | None] = mapped_column(Float)


class FundsSnapshot(Base):
    __tablename__ = "funds_snapshots"
    date: Mapped[date] = mapped_column(Date, primary_key=True)
    net: Mapped[float | None] = mapped_column(Float)
    available_cash: Mapped[float | None] = mapped_column(Float)
    utilised: Mapped[float | None] = mapped_column(Float)


class CashFlow(Base):
    __tablename__ = "cash_flows"
    id: Mapped[int] = mapped_column(primary_key=True)
    date: Mapped[date] = mapped_column(Date)
    kind: Mapped[str] = mapped_column(String(16))  # DEPOSIT / WITHDRAWAL
    amount: Mapped[float] = mapped_column(Float)
    note: Mapped[str | None] = mapped_column(Text)

# ---------------------------------------------------------------- journal

class JournalTrade(Base):
    __tablename__ = "journal_trades"
    key: Mapped[str] = mapped_column(String(128), primary_key=True)
    tradingsymbol: Mapped[str] = mapped_column(String(64), index=True)
    exchange: Mapped[str] = mapped_column(String(8))
    segment: Mapped[str] = mapped_column(String(16))         # EQUITY / FNO / COMMODITY / CURRENCY
    product: Mapped[str | None] = mapped_column(String(8))
    direction: Mapped[str] = mapped_column(String(8))        # LONG / SHORT
    status: Mapped[str] = mapped_column(String(12))          # OPEN / CLOSED / UNMATCHED
    entry_time: Mapped[datetime | None] = mapped_column(DateTime, index=True)
    exit_time: Mapped[datetime | None] = mapped_column(DateTime, index=True)
    qty: Mapped[float] = mapped_column(Float)                # max position size
    open_qty: Mapped[float] = mapped_column(Float, default=0)
    avg_entry: Mapped[float | None] = mapped_column(Float)
    avg_exit: Mapped[float | None] = mapped_column(Float)
    gross_pnl: Mapped[float | None] = mapped_column(Float)   # realised, before charges
    fill_uids: Mapped[list | None] = mapped_column(JSON)
    account: Mapped[str] = mapped_column(String(8), default="live", server_default="live", index=True)


trade_tags = Table(
    "trade_tags", Base.metadata,
    Column("trade_key", String(128), ForeignKey("trade_reviews.trade_key", ondelete="CASCADE"), primary_key=True),
    Column("tag_id", Integer, ForeignKey("tags.id", ondelete="CASCADE"), primary_key=True),
)


class Strategy(Base):
    __tablename__ = "strategies"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(64), unique=True)
    description: Mapped[str | None] = mapped_column(Text)
    rules: Mapped[list | None] = mapped_column(JSON)  # checklist items
    active: Mapped[bool] = mapped_column(Boolean, default=True)


class Tag(Base):
    __tablename__ = "tags"
    __table_args__ = (UniqueConstraint("name", "kind"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(64))
    kind: Mapped[str] = mapped_column(String(16))  # MISTAKE / SETUP / CONTEXT


class TradeReview(Base):
    __tablename__ = "trade_reviews"
    trade_key: Mapped[str] = mapped_column(String(128), primary_key=True)
    strategy_id: Mapped[int | None] = mapped_column(ForeignKey("strategies.id", ondelete="SET NULL"))
    emotion: Mapped[str | None] = mapped_column(String(24))
    followed_plan: Mapped[bool | None] = mapped_column(Boolean)
    rules_checked: Mapped[list | None] = mapped_column(JSON)
    rating: Mapped[int | None] = mapped_column(Integer)       # execution 1-5
    stop_loss: Mapped[float | None] = mapped_column(Float)
    target: Mapped[float | None] = mapped_column(Float)
    charges: Mapped[float | None] = mapped_column(Float)      # brokerage + taxes
    notes: Mapped[str | None] = mapped_column(Text)
    screenshot: Mapped[str | None] = mapped_column(String(256))
    updated_at: Mapped[datetime | None] = mapped_column(DateTime)
    tags: Mapped[list[Tag]] = relationship(secondary=trade_tags, lazy="selectin")


class DailyReview(Base):
    __tablename__ = "daily_reviews"
    date: Mapped[date] = mapped_column(Date, primary_key=True)
    premarket_plan: Mapped[str | None] = mapped_column(Text)
    market_bias: Mapped[str | None] = mapped_column(String(16))   # BULLISH/BEARISH/RANGE
    nifty_change_pct: Mapped[float | None] = mapped_column(Float)
    lessons: Mapped[str | None] = mapped_column(Text)
    mood: Mapped[str | None] = mapped_column(String(24))
    rules_score: Mapped[int | None] = mapped_column(Integer)      # 1-10
    notes: Mapped[str | None] = mapped_column(Text)
    updated_at: Mapped[datetime | None] = mapped_column(DateTime)


# ---------------------------------------------------------------- paper trading (OpenAlgo sandbox)

class ExternalFile(Base):
    """One CSV of outside recommendations (bucket inbox or Telegram). Traded only after approval."""
    __tablename__ = "external_files"
    id: Mapped[int] = mapped_column(primary_key=True)
    source: Mapped[str] = mapped_column(String(48))
    filename: Mapped[str] = mapped_column(String(256))
    via: Mapped[str] = mapped_column(String(12))                # gcs / telegram / api
    stored_as: Mapped[str | None] = mapped_column(String(300))  # path in the bucket / folder
    received_at: Mapped[datetime] = mapped_column(DateTime)
    status: Mapped[str] = mapped_column(String(12))             # AWAITING/APPROVED/REJECTED/EXPIRED/INVALID
    n_valid: Mapped[int] = mapped_column(Integer, default=0)
    n_rejected: Mapped[int] = mapped_column(Integer, default=0)
    errors: Mapped[list | None] = mapped_column(JSON)
    telegram_message_id: Mapped[int | None] = mapped_column(Integer)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime)
    sessions_waiting: Mapped[int] = mapped_column(Integer, default=0)
    valid_days: Mapped[int] = mapped_column(Integer, default=5)


class PaperPlan(Base):
    """One paper trade: the plan (levels + context at signal time) and its live state."""
    __tablename__ = "paper_plans"
    plan_id: Mapped[str] = mapped_column(String(96), primary_key=True)  # WL:<run_date>:<sym>:<list> | EXT:<src>:<date>:<sym>
    kind: Mapped[str] = mapped_column(String(4))               # WL / EXT
    source: Mapped[str] = mapped_column(String(48))            # pipeline / broker name
    list: Mapped[str] = mapped_column(String(16))              # top15 / fresh / external
    strategy: Mapped[str] = mapped_column(String(64), index=True)
    run_date: Mapped[date] = mapped_column(Date, index=True)   # pipeline run date / external call date
    created_at: Mapped[datetime] = mapped_column(DateTime)
    external_file_id: Mapped[int | None] = mapped_column(ForeignKey("external_files.id", ondelete="SET NULL"))

    symbol: Mapped[str] = mapped_column(String(32), index=True)
    name: Mapped[str | None] = mapped_column(String(128))
    exchange: Mapped[str] = mapped_column(String(8), default="NSE")
    order_type: Mapped[str] = mapped_column(String(12))        # MARKET / LIMIT / BUY-STOP
    close: Mapped[float | None] = mapped_column(Float)
    entry: Mapped[float] = mapped_column(Float)
    max_buy: Mapped[float | None] = mapped_column(Float)
    sl: Mapped[float] = mapped_column(Float)                   # initial stop (1R = entry - sl)
    t1: Mapped[float] = mapped_column(Float)
    t2: Mapped[float] = mapped_column(Float)
    atr: Mapped[float | None] = mapped_column(Float)
    qty: Mapped[int] = mapped_column(Integer)
    qty_t1: Mapped[int] = mapped_column(Integer)
    after_t1: Mapped[str] = mapped_column(String(12), default="breakeven")  # breakeven / t1 / trail
    p_t1: Mapped[float | None] = mapped_column(Float)
    exp_days_t1: Mapped[float | None] = mapped_column(Float)
    regime: Mapped[str | None] = mapped_column(String(12))
    M: Mapped[float | None] = mapped_column(Float)
    light: Mapped[str | None] = mapped_column(String(8))
    macro_action: Mapped[str | None] = mapped_column(String(16))
    entry_window: Mapped[int] = mapped_column(Integer, default=5)
    context: Mapped[dict | None] = mapped_column(JSON)

    status: Mapped[str] = mapped_column(String(18), index=True)  # AWAITING_APPROVAL/PENDING/OPEN/T1_DONE/CLOSED/EXPIRED/CANCELLED
    status_reason: Mapped[str | None] = mapped_column(String(200))
    order_ids: Mapped[Any] = mapped_column(JSON, nullable=True)  # (annotation: `list` is a column name here)
    current_sl: Mapped[float | None] = mapped_column(Float)
    entry_price: Mapped[float | None] = mapped_column(Float)   # actual fill (before slippage)
    entry_time: Mapped[datetime | None] = mapped_column(DateTime)
    filled_qty: Mapped[int] = mapped_column(Integer, default=0)
    open_qty: Mapped[int] = mapped_column(Integer, default=0)
    exit_qty: Mapped[int] = mapped_column(Integer, default=0)
    exit_value: Mapped[float] = mapped_column(Float, default=0.0)
    exit_time: Mapped[datetime | None] = mapped_column(DateTime)
    exit_reason: Mapped[str | None] = mapped_column(String(24))
    t1_time: Mapped[datetime | None] = mapped_column(DateTime)
    t1_session: Mapped[int | None] = mapped_column(Integer)
    t2_time: Mapped[datetime | None] = mapped_column(DateTime)
    first_hit: Mapped[str | None] = mapped_column(String(4))  # t1 / sl / none
    sessions_waiting: Mapped[int] = mapped_column(Integer, default=0)  # sessions without a fill
    sessions_held: Mapped[int] = mapped_column(Integer, default=0)
    high_since_entry: Mapped[float | None] = mapped_column(Float)
    low_since_entry: Mapped[float | None] = mapped_column(Float)
    high_since_t1: Mapped[float | None] = mapped_column(Float)
    last_ltp: Mapped[float | None] = mapped_column(Float)
    shadow: Mapped[dict | None] = mapped_column(JSON)          # the other after-T1 rules on the same prices
    updated_at: Mapped[datetime | None] = mapped_column(DateTime)


class PaperEvent(Base):
    __tablename__ = "paper_events"
    id: Mapped[int] = mapped_column(primary_key=True)
    plan_id: Mapped[str] = mapped_column(String(96), index=True)
    time: Mapped[datetime] = mapped_column(DateTime, index=True)
    kind: Mapped[str] = mapped_column(String(16))   # LOADED/APPROVED/ORDER/FILL/T1/SL_MOVE/EXIT/EXPIRED/CANCELLED/BLOCKED/ERROR
    side: Mapped[str | None] = mapped_column(String(4))
    qty: Mapped[int | None] = mapped_column(Integer)
    price: Mapped[float | None] = mapped_column(Float)
    ltp: Mapped[float | None] = mapped_column(Float)
    order_id: Mapped[str | None] = mapped_column(String(48))
    message: Mapped[str | None] = mapped_column(Text)


class IpoRecommendation(Base):
    """One IPO sent in the last-day Telegram message. Everything above the result is frozen when it is sent."""
    __tablename__ = "ipo_recommendations"
    key: Mapped[str] = mapped_column(String(80), primary_key=True)      # IG:<InvestorGain id> | <name>:<close date>
    source_id: Mapped[int | None] = mapped_column(Integer)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime, index=True)  # empty = not sent yet
    verdict: Mapped[str] = mapped_column(String(12))                    # APPLY / CONSIDER / WAIT / SKIP
    final_figures: Mapped[bool] = mapped_column(Boolean)                # False = older figures, no 14:15 refresh
    notes: Mapped[Any] = mapped_column(JSON, nullable=True)

    name: Mapped[str] = mapped_column(String(160))
    type: Mapped[str | None] = mapped_column(String(8))                 # IPO (mainboard) / SME
    issue_price: Mapped[float | None] = mapped_column(Float)
    lot: Mapped[float | None] = mapped_column(Float)
    min_shares: Mapped[int | None] = mapped_column(Integer)             # smallest application
    open_date: Mapped[date | None] = mapped_column(Date)
    close_date: Mapped[date] = mapped_column(Date)

    gmp_pct: Mapped[float | None] = mapped_column(Float)
    gmp_rs: Mapped[float | None] = mapped_column(Float)
    qib: Mapped[float | None] = mapped_column(Float)
    nii: Mapped[float | None] = mapped_column(Float)
    retail: Mapped[float | None] = mapped_column(Float)
    total_sub: Mapped[float | None] = mapped_column(Float)
    qib_signal: Mapped[str | None] = mapped_column(String(12))          # strong / moderate / weak
    quality: Mapped[str | None] = mapped_column(String(16))
    quality_passed: Mapped[int | None] = mapped_column(Integer)
    quality_known: Mapped[int | None] = mapped_column(Integer)
    details: Mapped[dict | None] = mapped_column(JSON)                  # ROE, ROCE, D/E, profit, P/E, OFS, anchor ...

    # result, filled in after listing
    listing_date: Mapped[date | None] = mapped_column(Date)             # expected date until it lists
    symbol: Mapped[str | None] = mapped_column(String(32))
    exchange: Mapped[str | None] = mapped_column(String(8))
    listing_price: Mapped[float | None] = mapped_column(Float)
    listing_gain_pct: Mapped[float | None] = mapped_column(Float)
    day_close: Mapped[float | None] = mapped_column(Float)
    result_source: Mapped[str | None] = mapped_column(String(24))
    result_check: Mapped[str | None] = mapped_column(String(160))       # set when two sources disagree


class DividendRecommendation(Base):
    """One stock a Telegram message put on the dividend ACCUMULATE list. Everything above the result is frozen when it is sent."""
    __tablename__ = "dividend_recommendations"
    key: Mapped[str] = mapped_column(String(48), primary_key=True)      # <symbol>:<price date>
    symbol: Mapped[str] = mapped_column(String(32), index=True)
    name: Mapped[str | None] = mapped_column(String(160))
    industry: Mapped[str | None] = mapped_column(String(80))
    sent_at: Mapped[datetime] = mapped_column(DateTime)
    price_date: Mapped[date] = mapped_column(Date)                      # the close the message quoted
    price: Mapped[float] = mapped_column(Float)
    buy_below: Mapped[float | None] = mapped_column(Float)
    score: Mapped[float | None] = mapped_column(Float)
    yield_pct: Mapped[float | None] = mapped_column(Float)              # on the safe dividend
    payout_pct: Mapped[float | None] = mapped_column(Float)
    details: Mapped[dict | None] = mapped_column(JSON)
    bench_price: Mapped[float | None] = mapped_column(Float)            # NIFTYBEES on price_date

    # result, updated from each day's pipeline file
    signal: Mapped[str] = mapped_column(String(12))                     # today's signal, or OFF LIST
    why: Mapped[str | None] = mapped_column(Text)
    last_in_zone: Mapped[date] = mapped_column(Date)
    last_price: Mapped[float] = mapped_column(Float)
    last_date: Mapped[date] = mapped_column(Date)
    units: Mapped[float] = mapped_column(Float)                         # shares now for 1 bought (splits, bonuses)
    dividends: Mapped[float] = mapped_column(Float)                     # rupees received per share bought
    payments: Mapped[Any] = mapped_column(JSON, nullable=True)
    buy_below_now: Mapped[float | None] = mapped_column(Float)
    next_ex: Mapped[date | None] = mapped_column(Date)
    next_ex_announced: Mapped[bool | None] = mapped_column(Boolean)
    bench_last: Mapped[float | None] = mapped_column(Float)
    check: Mapped[str | None] = mapped_column(String(160))              # why the return may be off (demerger ...)


class DividendShortlist(Base):
    """One stay of a stock on the dividend shortlist: the day and close it joined at, and why it left. Followed after it leaves too."""
    __tablename__ = "dividend_shortlist"
    key: Mapped[str] = mapped_column(String(48), primary_key=True)      # <symbol>:<day it joined>
    symbol: Mapped[str] = mapped_column(String(32), index=True)
    name: Mapped[str | None] = mapped_column(String(160))
    industry: Mapped[str | None] = mapped_column(String(80))
    kind: Mapped[str] = mapped_column(String(12))                       # core / reserve, the latest one
    price_date: Mapped[date] = mapped_column(Date)                      # joined
    price: Mapped[float] = mapped_column(Float)
    priority: Mapped[float | None] = mapped_column(Float)               # when it joined
    bench_price: Mapped[float | None] = mapped_column(Float)
    left_date: Mapped[date | None] = mapped_column(Date)                # None = still on it
    left_why: Mapped[str | None] = mapped_column(Text)
    last_price: Mapped[float] = mapped_column(Float)
    last_date: Mapped[date] = mapped_column(Date)
    units: Mapped[float] = mapped_column(Float)
    dividends: Mapped[float] = mapped_column(Float)
    payments: Mapped[Any] = mapped_column(JSON, nullable=True)
    bench_last: Mapped[float | None] = mapped_column(Float)
    check: Mapped[str | None] = mapped_column(String(160))


class AccumCash(Base):
    """Dividend buyer: money added to one of its two pots, or moved between them. What orders used is worked out from accum_orders."""
    __tablename__ = "accum_cash"
    __table_args__ = (UniqueConstraint("mode", "day", "kind", "pot"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    mode: Mapped[str] = mapped_column(String(8))                        # practice / live
    day: Mapped[date] = mapped_column(Date)
    kind: Mapped[str] = mapped_column(String(8))                        # add1, add2 ... (by the owner) / daily / move
    pot: Mapped[str] = mapped_column(String(8))                         # daily (the pot) / wait / dip
    amount: Mapped[float] = mapped_column(Float)


class AccumOrder(Base):
    """Dividend buyer: one buy order, saved before it is sent. At most one per day and pot."""
    __tablename__ = "accum_orders"
    __table_args__ = (UniqueConstraint("mode", "day", "pot"),)
    id: Mapped[int] = mapped_column(primary_key=True)                   # also in the Kite order tag
    mode: Mapped[str] = mapped_column(String(8))
    day: Mapped[date] = mapped_column(Date)
    pot: Mapped[str] = mapped_column(String(8))
    symbol: Mapped[str] = mapped_column(String(32), index=True)
    industry: Mapped[str | None] = mapped_column(String(80))
    part: Mapped[int] = mapped_column(Integer)                          # part of the stock's price plan
    plan_start: Mapped[str] = mapped_column(String(10))
    close: Mapped[float] = mapped_column(Float)                         # the previous close it was priced from
    qty: Mapped[int] = mapped_column(Integer)
    limit_price: Mapped[float] = mapped_column(Float)
    status: Mapped[str] = mapped_column(String(10))                     # NEW / UNCLEAR / OPEN / FILLED / CANCELLED / REJECTED
    order_id: Mapped[str | None] = mapped_column(String(40))
    filled_qty: Mapped[int] = mapped_column(Integer)
    avg_price: Mapped[float | None] = mapped_column(Float)
    charges: Mapped[float | None] = mapped_column(Float)
    reason: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime)
    settled_on: Mapped[date | None] = mapped_column(Date)


class AccumState(Base):
    """Dividend buyer: paused, today's reason for not buying, what was already told."""
    __tablename__ = "accum_state"
    key: Mapped[str] = mapped_column(String(32), primary_key=True)
    value: Mapped[Any] = mapped_column(JSON, nullable=True)
