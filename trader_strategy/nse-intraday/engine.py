"""Trade handling shared by the backtest and paper trading, so both follow the same rules."""
from collections import Counter

from strategy import Setup, merge, mirror

TRADE_FIELDS = ["date", "symbol", "side", "in", "out", "qty", "entry", "stop", "target", "exit",
                "reason", "charges", "pnl", "r"]


def hhmm(m):
    return f"{m // 60:02d}:{m % 60:02d}"


# -- costs and size --------------------------------------------------------- #
def charges(buy_value, sell_value, c):
    """All Zerodha and statutory charges for one intraday round trip."""
    turnover = buy_value + sell_value
    brokerage = sum(min(v * c.brokerage_pct / 100, c.brokerage_max) for v in (buy_value, sell_value))
    exchange, sebi = turnover * c.transaction_pct / 100, turnover * c.sebi_pct / 100
    return (brokerage + exchange + sebi + (brokerage + exchange + sebi) * c.gst_pct / 100
            + sell_value * c.stt_sell_pct / 100 + buy_value * c.stamp_buy_pct / 100)


def net_pnl(side, qty, entry, exit_, costs):
    buy, sell = (entry, exit_) if side > 0 else (exit_, entry)
    fees = charges(buy * qty, sell * qty, costs)
    return (exit_ - entry) * side * qty - fees, fees


def size(side, entry, stop, risk, costs):
    """Largest quantity whose loss at the stop, with costs, stays inside the limit."""
    stop_fill = stop - side * stop * costs.slippage_pct / 100
    qty = int(risk.max_position_value / entry)
    while qty > 0:
        loss = -net_pnl(side, qty, entry, stop_fill, costs)[0]
        if loss <= risk.risk_per_trade:
            return qty
        qty = min(qty - 1, int(qty * risk.risk_per_trade / loss))
    return 0


# -- one open trade --------------------------------------------------------- #
class Position:
    """Prices are mirrored for shorts, so 'up' is always profit."""

    def __init__(self, symbol, ctx, qty, entry, signal, minute, cfg):
        self.symbol, self.ctx, self.qty, self.minute, self.cfg = symbol, ctx, qty, minute, cfg
        self.side = ctx.side
        self.entry = entry * self.side
        self.stop = self.first_stop = signal.stop * self.side
        self.target = signal.target * self.side
        self.stop_note = "stop"
        self.five, self.prev, self.last = [], None, None

    def step(self, candle):
        """Return (real exit price, reason) or None. The stop is checked before the target."""
        x = candle if self.side > 0 else mirror(candle)
        self.last = x
        if x.m >= self.cfg.session.flat_time:
            return self._slipped(x.o), "end of day"
        if x.l <= self.stop:
            return self._slipped(min(x.o, self.stop)), self.stop_note
        if x.h > self.target:
            return self.target * self.side, "target"
        self._manage(x)
        return None

    def close_at_last(self):
        return self._slipped(self.last.c if self.last else self.entry), "data ended"

    def _slipped(self, p):
        return (p - abs(p) * self.cfg.costs.slippage_pct / 100) * self.side

    def _raise(self, level, note):
        if level > self.stop:
            self.stop, self.stop_note = level, note

    def _manage(self, x):
        """New stop levels apply from the next minute."""
        v = self.ctx.value
        if v.poc > self.entry and x.h > v.poc:
            self._raise(self.entry, "breakeven")
        if self.five and self.five[0].m // 5 != x.m // 5:
            self._bar(merge(self.five))
            self.five = []
        self.five.append(x)
        if x.m % 5 == 4:
            self._bar(merge(self.five))
            self.five = []

    def _bar(self, bar):
        whole = bar.m // 5 > self.minute // 5                 # began after the entry
        if whole and self.prev and bar.c > self.prev.c and bar.c > self.ctx.value.val:
            self._raise(min(bar.l - self.cfg.strategy.buffer_range * self.ctx.adr, bar.c), "trail")
        self.prev = bar


# -- one day across all shortlisted stocks ---------------------------------- #
class DayEngine:
    """Feed it each closed minute. stocks = [(symbol, context)], most liquid first."""

    def __init__(self, day, stocks, cfg, stats=None, on_open=None, on_close=None):
        self.day, self.cfg = day, cfg
        self.stats = Counter() if stats is None else stats
        self.on_open, self.on_close = on_open, on_close
        self.setups = [(sym, ctx, Setup(ctx, cfg.strategy)) for sym, ctx in stocks]
        self.trades, self.pos, self.pending = [], None, None
        self.halted = None                                    # reason, once entries are blocked
        self.outcome = {}                                     # symbol -> what happened to it

    def __getstate__(self):
        """Saved to disk every minute for crash recovery, without the callbacks."""
        return {**self.__dict__, "on_open": None, "on_close": None}

    def _skip(self, sym, reason):
        self.stats["skipped: " + reason] += 1
        if self.outcome.get(sym) != "traded":
            self.outcome[sym] = "skipped: " + reason

    def limit_reached(self):
        risk = self.cfg.risk
        lost = -sum(t["pnl"] for t in self.trades)
        return (len(self.trades) >= risk.max_trades_per_day
                or lost + risk.risk_per_trade > risk.max_daily_loss)

    def fill(self, m, price):
        """Enter the pending signal at the opening price of minute m."""
        sym, ctx, sig, at = self.pending
        self.pending = None
        cfg = self.cfg
        if m != at + 1:
            return self._skip(sym, "no next candle")
        if self.halted:
            return self._skip(sym, "trading halted")
        entry = price * (1 + sig.side * cfg.costs.slippage_pct / 100)
        risk_pts = (entry - sig.stop) * sig.side
        reward = (sig.target - entry) * sig.side
        qty = size(sig.side, entry, sig.stop, cfg.risk, cfg.costs) if risk_pts > 0 else 0
        if risk_pts <= 0 or reward < cfg.strategy.min_rr * risk_pts:
            return self._skip(sym, "reward/risk too low")
        if qty < 1:
            return self._skip(sym, "stop too wide")
        self.stats["taken"] += 1
        self.outcome[sym] = "traded"
        self.pos = Position(sym, ctx, qty, entry, sig, m, cfg)
        if self.on_open:
            self.on_open(self.pos)

    def close_minute(self, m, candles):
        """candles = {symbol: Candle} for the minute that just ended."""
        if self.pending and self.pending[3] < m:
            self._skip(self.pending[0], "no next candle")
            self.pending = None
        if self.pos and self.pos.symbol in candles:
            result = self.pos.step(candles[self.pos.symbol])
            if result:
                self.record(result, m)
        ses = self.cfg.session
        if m >= ses.entry_end:
            return
        for sym, ctx, setup in self.setups:
            sig = setup.on_minute(candles[sym]) if sym in candles else None
            if sig is None or not ses.entry_start <= m + 1 < ses.entry_end:
                continue
            self.stats["signals"] += 1
            if self.pos or self.pending:
                self._skip(sym, "already in a trade")
            elif self.limit_reached():
                self._skip(sym, "daily limit")
            elif self.halted:
                self._skip(sym, "trading halted")
            else:
                self.pending = (sym, ctx, sig, m)

    def record(self, result, minute):
        """Close the open position at result = (real price, reason)."""
        pos, self.pos = self.pos, None
        price, reason = result
        entry = pos.entry * pos.side
        pnl, fees = net_pnl(pos.side, pos.qty, entry, price, self.cfg.costs)
        planned = (pos.entry - pos.first_stop) * pos.qty
        trade = {
            "date": self.day, "symbol": pos.symbol, "side": "LONG" if pos.side > 0 else "SHORT",
            "in": hhmm(pos.minute), "out": hhmm(minute), "qty": pos.qty,
            "entry": round(entry, 2), "stop": round(pos.first_stop * pos.side, 2),
            "target": round(pos.target * pos.side, 2), "exit": round(price, 2), "reason": reason,
            "charges": round(fees, 2), "pnl": round(pnl, 2), "r": round(pnl / planned, 2)}
        self.trades.append(trade)
        if self.on_close:
            self.on_close(trade)
