"""Small client for the OpenAlgo REST API (https://docs.openalgo.in), used for PAPER trading only.

Every order first checks that OpenAlgo is in Analyzer (sandbox) mode. If it isn't, or if
PAPER_ONLY is false, no order is sent and the caller gets NotPaperMode.
"""
import logging

import requests

from .config import settings

log = logging.getLogger("openalgo")


class OpenAlgoError(RuntimeError):
    pass


class NotPaperMode(OpenAlgoError):
    """OpenAlgo is not in Analyzer mode: an order would reach the real broker."""


def enabled() -> bool:
    return bool(settings.openalgo_url and settings.openalgo_api_key)


class OpenAlgo:
    def __init__(self, url: str | None = None, api_key: str | None = None, timeout: float = 10):
        self.url = (url or settings.openalgo_url).rstrip("/")
        self.key = api_key or settings.openalgo_api_key
        self.timeout = timeout

    def _post(self, endpoint: str, **body):
        try:
            r = requests.post(f"{self.url}/api/v1/{endpoint}", json={"apikey": self.key, **body},
                              timeout=self.timeout)
            data = r.json()
        except Exception as e:
            raise OpenAlgoError(f"{endpoint}: {type(e).__name__}: {e}") from e
        if data.get("status") != "success":
            raise OpenAlgoError(f"{endpoint}: {data.get('message') or data}")
        return data

    # ---------------------------------------------------------------- read
    def analyzer_mode(self) -> bool:
        d = self._post("analyzer").get("data") or {}
        return bool(d.get("analyze_mode")) or str(d.get("mode", "")).lower() == "analyze"

    def quotes(self, symbols: list[str], exchange: str | None = None) -> dict[str, float]:
        """LTP per symbol. Uses multiquotes when the server has it, else one call per symbol."""
        exch = exchange or settings.openalgo_exchange
        out: dict[str, float] = {}
        if not symbols:
            return out
        try:
            res = self._post("multiquotes", symbols=[{"symbol": s, "exchange": exch} for s in symbols])
            for item in res.get("results") or res.get("data") or []:
                ltp = (item.get("data") or {}).get("ltp", item.get("ltp"))
                if item.get("symbol") and ltp is not None:
                    out[item["symbol"]] = float(ltp)
            if out:
                return out
        except OpenAlgoError as e:
            log.debug("multiquotes unavailable (%s); falling back to quotes", e)
        for s in symbols:
            try:
                ltp = (self._post("quotes", symbol=s, exchange=exch).get("data") or {}).get("ltp")
                if ltp is not None:
                    out[s] = float(ltp)
            except OpenAlgoError as e:
                log.warning("quote %s: %s", s, e)
        return out

    def broker_connected(self) -> bool:
        """Quotes need the broker (Kite) session, so a quote that works means the login is done."""
        try:
            return bool(self.quotes(["RELIANCE"]))
        except OpenAlgoError:
            return False

    def order_status(self, order_id: str, strategy: str) -> dict:
        return self._post("orderstatus", orderid=order_id, strategy=strategy).get("data") or {}

    def tradebook(self) -> list[dict]:
        return self._post("tradebook").get("data") or []

    def positionbook(self) -> list[dict]:
        return self._post("positionbook").get("data") or []

    def holdings(self) -> list[dict]:
        d = self._post("holdings").get("data") or {}
        return d.get("holdings", d) if isinstance(d, dict) else d

    # ---------------------------------------------------------------- write (paper only)
    def place_market(self, symbol: str, action: str, qty: int, strategy: str, exchange: str | None = None) -> str:
        if not settings.paper_only:
            raise NotPaperMode("PAPER_ONLY is false: this app only paper-trades")
        if not self.analyzer_mode():
            raise NotPaperMode("OpenAlgo is NOT in Analyzer mode")
        res = self._post("placeorder", strategy=strategy[:40], symbol=symbol, action=action,
                         exchange=exchange or settings.openalgo_exchange, pricetype="MARKET",
                         product="CNC", quantity=str(int(qty)), price="0", trigger_price="0")
        return str(res.get("orderid"))
