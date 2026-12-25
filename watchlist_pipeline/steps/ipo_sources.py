"""Where the IPO data comes from.

InvestorGain  GMP, price, dates, past listings        (Playwright)
IPOJi         subscription by investor type           (Playwright)
Chittorgarh   fundamentals, OFS, anchor investors     (Playwright)
NSE           official calendar                       (plain HTTP)

Rules that keep this stable:
* One page load per page, one browser, no parallel loads. InvestorGain shows a Cloudflare check when it is loaded too often.
* A Cloudflare check raises SourceBlocked. We never try to get past it; the pipeline waits and uses its last good data.
* A changed page raises LayoutChanged. A value we could not read is None, never 0 (0 is a real GMP).
"""
import html
import json
import re
from datetime import datetime, timedelta

LIVE_URL = "https://www.investorgain.com/report/ipo-gmp-live/331/"
HISTORY_URL = "https://www.investorgain.com/report/ipo-gmp-performance-tracker/377/"
SUBSCRIPTION_URL = "https://www.ipoji.com/ipo-subscription-status"
ISSUES_URL = "https://www.chittorgarh.com/report/ipo-in-india-list-main-board-sme/82/"
# Pages that fill their table after loading: wait until this appears.
WAIT_FOR = {ISSUES_URL: 'table td a[href*="/ipo/"]'}
NSE_HOME = "https://www.nseindia.com/market-data/all-upcoming-issues-ipo"
NSE_APIS = [
    "https://www.nseindia.com/api/ipo-current-issue",
    "https://www.nseindia.com/api/all-upcoming-issues?category=ipo",
]
USER_AGENT = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36")
FIRE = "\U0001F525"


class SourceError(Exception):
    """The source could not be read."""


class SourceBlocked(SourceError):
    """The site is showing a bot check."""


class LayoutChanged(SourceError):
    """The page loaded, but the data is not where we expect it."""


# ---------------------------------------------------------------- fetching

def fetch_pages(urls, pause_s=8, timeout_ms=25000):
    """Load each URL once, one after the other, in one headless browser. Returns {url: html}."""
    from playwright.sync_api import Error as PWError, sync_playwright

    pages = {}
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                page = browser.new_page()
                page.route("**/*", lambda r: r.abort()
                           if r.request.resource_type in ("image", "media", "font") else r.continue_())
                for i, url in enumerate(urls):
                    if i:
                        page.wait_for_timeout(pause_s * 1000)
                    response = page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
                    status = response.status if response else None
                    check_not_blocked(page.content(), status, url)
                    if url in WAIT_FOR:
                        page.wait_for_selector(WAIT_FOR[url], state="attached", timeout=15000)
                    content = page.content()
                    check_not_blocked(content, status, url)
                    pages[url] = content
            finally:
                browser.close()
    except PWError as e:
        if not pages:
            raise SourceError(f"browser could not load {urls[0]}: {str(e).splitlines()[0]}") from e
    except SourceBlocked:
        if not pages:       # the first page is the one that matters; keep it if only a later one was blocked
            raise
    return pages


def check_not_blocked(content, status, url=""):
    title = re.search(r"<title[^>]*>(.*?)</title>", content, re.S | re.I)
    if (title and "just a moment" in title.group(1).lower()) or status in (403, 429):
        raise SourceBlocked(f"{url.split('/')[2] if url else 'the site'} is showing a bot check (HTTP {status})")
    if status and status >= 400:
        raise SourceError(f"HTTP {status} for {url}")


def fetch_nse_calendar():
    """Open and forthcoming NSE issues (mainboard + NSE SME) from the exchange itself."""
    import requests

    s = requests.Session()
    s.headers.update({"User-Agent": USER_AGENT, "Accept": "*/*", "Referer": NSE_HOME})
    out, errors = {}, []
    for url in NSE_APIS:
        try:
            r = s.get(url, timeout=12)
            r.raise_for_status()
            for row in r.json():
                if row.get("companyName"):
                    out[row.get("symbol") or row["companyName"]] = {
                        "name": row["companyName"].strip(),
                        "open": _date(row.get("issueStartDate"), "%d-%b-%Y"),
                        "close": _date(row.get("issueEndDate"), "%d-%b-%Y"),
                        "price_band": row.get("issuePrice"),
                        "type": "SME" if row.get("series") == "SME" else "IPO",
                    }
        except (requests.RequestException, ValueError) as e:
            errors.append(e)
    if len(errors) == len(NSE_APIS):
        raise SourceError(f"NSE calendar: {errors[0]}")
    return list(out.values())


# ---------------------------------------------------------------- parsing

def report_rows(page_html):
    """The table rows InvestorGain ships inside its page (Next.js payload)."""
    chunks = re.findall(r'self\.__next_f\.push\(\[1,"((?:[^"\\]|\\.)*)"\]\)', page_html)
    payload = "".join(json.loads(f'"{c}"') for c in chunks)
    marker = '"reportTableData":'
    at = payload.find(marker)
    if at < 0:
        raise LayoutChanged("reportTableData is not in the page")
    try:
        rows, _ = json.JSONDecoder().raw_decode(payload, at + len(marker))
    except ValueError as e:
        raise LayoutChanged(f"reportTableData is not readable: {e}") from e
    if not isinstance(rows, list) or not rows:
        raise LayoutChanged("reportTableData is empty")
    return rows


def _listed_at(name):
    """'OYO IPO L@13.50 (3.85%)' -> 13.5"""
    m = re.search(r"L@\s*₹?([\d,]+(?:\.\d+)?)", name or "")
    return num(m[1]) if m else None


def parse_live(page_html, now):
    out = []
    for r in report_rows(page_html):
        rating_key = next((k for k in r if "Rating" in k), None)
        rating = _fires(r[rating_key]) if rating_key else None
        gmp_pct = num(r.get("~gmp_percent_calc"))
        price = num(r.get("Price (₹)"))
        out.append({
            "id": r.get("~id"),
            "name": (r.get("~ipo_name") or "").strip(),
            "type": r.get("~IPO_Category"),
            "status": r.get("~ipo_status1"),
            "price": price,
            "lot": num(r.get("Lot")),
            "size": text(r.get("IPO Size")),
            "pe": num(r.get("~P/E")),
            "gmp_pct": gmp_pct,
            "gmp_rs": round(price * gmp_pct / 100, 2) if price and gmp_pct is not None else None,
            "max_gmp_rs": num(r.get("~max_gmp1")),
            "rating": rating,
            "subscription": num(r.get("Sub")),
            "open": _date(r.get("~Srt_Open"), "%Y-%m-%d"),
            "close": _date(r.get("~Srt_Close"), "%Y-%m-%d"),
            "listing": _date(r.get("~Str_Listing"), "%Y-%m-%d"),
            "listing_price": _listed_at(text(r.get("Name"))),
            "updated": _updated_on(text(r.get("Updated-On")), now),
        })
    _require(out, ("id", "name"), "live GMP")
    if all(r["gmp_pct"] is None and r["rating"] is None for r in out):
        raise LayoutChanged("neither GMP % nor the rating is in the live table any more")
    return out


def parse_history(page_html):
    out = []
    for r in report_rows(page_html):
        out.append({
            "id": r.get("~id"),
            "name": text(re.sub(r"<span.*", "", r.get("IPO") or "")),
            "type": r.get("~IPO_Category"),
            "listed": _date(r.get("Listing Dt"), "%d-%b-%y"),
            "rating": r.get("~srt_gmp_rating"),
            "subscription": num(r.get("Sub")),
            "listing_gain_pct": num(r.get("~str_listing_gain_in_per")),
            "symbol": r.get("Symbol") or None,
            "price": num(r.get("Price")),
            "listing_price": num((r.get("Listing Price") or "").split("(")[0]),
            "day_close": num((r.get("Listing Day Close") or "").split("(")[0]),
        })
    _require(out, ("name", "rating", "listing_gain_pct"), "listing history")
    return out


def parse_subscription(page_html):
    """IPOJi: every issue of the year, with its (final or running) subscription per investor type."""
    out = []
    for tr in _tree(page_html).xpath('//tr[contains(@class, "ipo-row")]'):
        c = [_cell(td) for td in tr.xpath("./td")]
        name, link = tr.xpath('.//div[@class="company-name"]'), tr.xpath(".//a/@href")
        if len(c) < 10 or not name or not link:
            continue
        out.append({"key": link[0], "name": _cell(name[0]), "close": _date(c[1].replace("Sept", "Sep"), "%d %b %Y"),
                    "qib": num(c[2]), "nii": num(c[5]), "retail": num(c[6]), "total": num(c[9])})
    if not out:
        raise LayoutChanged("the IPOJi subscription table is not in the page")
    _require(out, ("name", "close", "total"), "IPOJi subscription")
    return out


def parse_issues(page_html):
    """Chittorgarh list: page address, issue size and the offer-for-sale share of each issue."""
    for table in _tree(page_html).xpath("//table"):
        rows = table.xpath(".//tr")
        head = [re.sub(r"[^a-z ()%.]", "", _cell(c).lower()).strip() for c in rows[0].xpath("./th|./td")] if rows else []
        col = {k: next((i for i, h in enumerate(head) if h.startswith(k)), None) for k in
               ("company", "closing date", "total issue amount", "offer for sale as %")}
        if None in col.values():
            continue
        out = []
        for tr in rows[1:]:
            c = tr.xpath("./td|./th")
            link = [a for a in tr.xpath(".//a") if re.search(r"/ipo/[^/]+/\d+/", a.get("href") or "")]
            if len(c) == len(head) and link:
                url = link[0].get("href")
                out.append({"url": url if url.startswith("http") else "https://www.chittorgarh.com" + url,
                            "name": _cell(link[0]), "close": _date(_cell(c[col["closing date"]]), "%d-%b-%Y"),
                            "issue_cr": num(_cell(c[col["total issue amount"]])),
                            "ofs_pct": num(_cell(c[col["offer for sale as %"]]))})
        if out:
            return out
    raise LayoutChanged("the Chittorgarh issue list is not in the page")


def parse_details(page_html):
    """Chittorgarh IPO page. Part-year columns are ignored: 3 months of profit is not a year's ROE or growth."""
    tables = {}
    for t in _tree(page_html).xpath("//table"):
        head = t.xpath("preceding::*[self::h2 or self::h3][1]")
        rows = [[_cell(c) for c in tr.xpath("./td|./th")] for tr in t.xpath(".//tr")]
        if head and rows:
            tables.setdefault(_cell(head[0]).lower(), rows)

    def table(keyword):
        return next((rows for h, rows in tables.items() if keyword in h), [])

    def row(rows, label):
        return next((r for r in rows if r and r[0].lower().startswith(label)), [])

    fin, kpi = table("company financials"), table("key performance indicator")
    if not fin and not kpi:
        raise LayoutChanged("no financials or KPI table on the Chittorgarh page")
    periods = [_period(c) for c in fin[0]] if fin else []
    ends = [p[5:] for p in periods if p]
    year_end = max(ends, key=ends.count) if ends else "03-31"       # month-day of the full years
    years = [i for i, p in enumerate(periods) if p and p[5:] == year_end]

    def fy(label, n):
        r = row(fin, label)
        return num(r[years[n]]) if len(years) > n and len(r) > years[n] else None

    kpi_col = next((i for i, c in enumerate(kpi[0]) if (_period(c) or "")[5:] == year_end), None) if kpi else None

    def ratio(label):
        r = row(kpi, label)
        return num(r[kpi_col]) if kpi_col is not None and len(r) > kpi_col else None

    def last(rows, label):
        r = row(rows, label)
        return num(r[-1]) if len(r) > 1 else None

    split = table("anchor investor category")
    total, mutual = row(split, "total"), row(split, "mutual fund")
    anchor = num(total[1]) if len(total) > 1 else last(table("ipo anchor investors"), "anchor portion")
    return {
        "year": periods[years[0]] if years else None,
        "roe": ratio("roe"), "roce": ratio("roce"), "debt_equity": ratio("debt/equity"),
        "revenue": fy("total income", 0), "revenue_prev": fy("total income", 1),
        "profit": fy("profit after tax", 0), "profit_prev": fy("profit after tax", 1),
        "pe_post": last(table("ipo valuation"), "p/e"),
        "promoter_post": last(table("shareholding structure"), "promoter"),
        "anchor_cr": anchor,
        "anchor_mf_pct": num(mutual[2]) if len(mutual) > 2 else (0.0 if total else None),
    }


def _tree(page_html):
    from lxml import html as lxml_html
    return lxml_html.fromstring(page_html)


def _cell(node):
    return " ".join(node.text_content().split())


def _period(v):
    return _date(v, "%d %b %Y") or _date(v, "%b %d, %Y")


def _require(rows, keys, what):
    for k in keys:
        missing = sum(r[k] in (None, "") for r in rows)
        if missing > 0.3 * len(rows):
            raise LayoutChanged(f"{what}: '{k}' is missing in {missing} of {len(rows)} rows")


def text(v):
    return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", str(v or ""))).split())


def num(v):
    m = re.search(r"-?\d[\d,]*\.?\d*", text(v) if v != 0 else "0")
    return float(m.group().replace(",", "")) if m else None


def _fires(v):
    return html.unescape(str(v or "")).count(FIRE)


def _date(v, fmt):
    try:
        return datetime.strptime(v, fmt).date().isoformat()
    except (TypeError, ValueError):
        return None


def _updated_on(v, now):
    """'25-Dec 21:37' has no year: take the latest one that is not in the future."""
    for year in (now.year, now.year - 1):
        try:
            t = datetime.strptime(f"{year} {v}", "%Y %d-%b %H:%M").replace(tzinfo=now.tzinfo)
        except ValueError:
            continue
        if t <= now + timedelta(hours=1):
            return t.isoformat()
    return None
