"""Where each reference dataset comes from.

!! NSE has no official public API. URLs and parameters below are what nseindia.com used on
!! 2026-11-22 (all 10 datasets fetched + parsed live from an Indian residential IP). They can
!! change without notice: if one fails, check it in DevTools > Network and edit URLS / PARAMS.
!!
!!   archives (nsearchives.nseindia.com) - static files, plain GET: reliable
!!   api      (www.nseindia.com/api/...) - needs cookies from the home page; NSE often blocks
!!                                         data-centre IPs (incl. GCP): NOT yet tested from the VM
!!
!! If an API source is blocked, drop the file by hand into refdata.manual_dir as
!! <dataset>_<YYYY-MM-DD>.csv|json (same format) and re-run `refdata`.
"""
from __future__ import annotations

from datetime import date, timedelta

from ..http import RobustSession
from ..sources.nse import HEADERS as NSE_JSON_HEADERS

ARCHIVES = "https://nsearchives.nseindia.com"
WWW = "https://www.nseindia.com"

FILE_HEADERS = {
    "User-Agent": NSE_JSON_HEADERS["User-Agent"],
    "Accept": "text/csv,application/zip,application/octet-stream,*/*",
    "Accept-Language": "en-US,en;q=0.9",
    "Referer": "https://www.nseindia.com/",
}

# dataset -> list of URL templates tried in order (first that works wins).
# {d} = trade date: {ymd}=YYYYMMDD, {dmy}=DDMMYYYY
URLS = {
    # all verified live on 2026-11-22 (EOD 2026-11-20) - re-check if a dataset starts failing
    "bhavcopy": [
        ARCHIVES + "/content/cm/BhavCopy_NSE_CM_0_0_0_{ymd}_F_0000.csv.zip",          # UDiFF, 2980 rows
        ARCHIVES + "/products/content/sec_bhavdata_full_{dmy}.csv",                     # legacy fallback
    ],
    "high_low_52w": [ARCHIVES + "/content/CM_52_wk_High_low_{dmy}.csv"],                # adjusted, 4800 rows
    "price_bands": [ARCHIVES + "/content/equities/sec_list_{dmy}.csv",                  # dated (may 404)
                    ARCHIVES + "/content/equities/sec_list.csv"],                       # current, 3621 rows
    "equity_list": [ARCHIVES + "/content/equities/EQUITY_L.csv"],                       # 2631 rows
    "asm": [WWW + "/api/reportASM"],                                                     # longterm/shortterm
    "gsm": [WWW + "/api/reportGSM"],
    "esm": [WWW + "/api/reportESM"],
    "suspended": [ARCHIVES + "/content/equities/suspension.csv"],                       # 152 rows
    "corporate_actions": [WWW + "/api/corporates-corporateActions"],
}

PARAMS = {  # verified 2026-11-22
    "corporate_actions": lambda f, t: {"index": "equities",
                                       "from_date": f.strftime("%d-%m-%Y"), "to_date": t.strftime("%d-%m-%Y")},
}

# File dated D is published after D's close. A run before the open on trade date T uses the
# last trading day before T; these sources are tried for that date only (no fallback to older
# files - a stale file must fail, not pass silently).
EOD_DATASETS = ("bhavcopy", "high_low_52w")


def fmt(url: str, d: date) -> str:
    return url.format(ymd=d.strftime("%Y%m%d"), dmy=d.strftime("%d%m%Y"))


class NseRefSources:
    """Thin fetch layer; parsing lives in parse.py, orchestration in snapshot.py."""

    def __init__(self, http_cfg, archive_session=None, api_session=None):
        self.files = archive_session or RobustSession("nse-archives", FILE_HEADERS, http_cfg)
        self.api = api_session or RobustSession("nse-api", NSE_JSON_HEADERS, http_cfg,
                                                warmup_url=WWW + "/")

    def _first(self, dataset: str, d: date, api: bool = False, params=None):
        errors = []
        for tmpl in URLS[dataset]:
            url = fmt(tmpl, d)
            try:
                sess = self.api if api else self.files
                data = sess.get(url, params=params, expect="bytes")
                return data, url
            except Exception as e:  # noqa: BLE001 - try the next candidate
                errors.append(f"{url}: {e}")
        raise RuntimeError("; ".join(errors))

    # archives ---------------------------------------------------------------
    def bhavcopy(self, eod: date):
        return self._first("bhavcopy", eod)

    def high_low_52w(self, eod: date):
        return self._first("high_low_52w", eod)

    def price_bands(self, trade_date: date):
        return self._first("price_bands", trade_date)

    def equity_list(self, trade_date: date):
        return self._first("equity_list", trade_date)

    # api --------------------------------------------------------------------
    def surveillance(self, which: str, trade_date: date):
        return self._first(which, trade_date, api=True)

    def suspended(self, trade_date: date):
        return self._first("suspended", trade_date)

    def corporate_actions(self, trade_date: date, back: int, ahead: int):
        f, t = trade_date - timedelta(days=back), trade_date + timedelta(days=ahead)
        return self._first("corporate_actions", trade_date, api=True, params=PARAMS["corporate_actions"](f, t))
