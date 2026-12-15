"""
NSE scraper v4 - downloads the CSV of every page/tab listed in the config into market_data/<date>/.

One config (scraper_config.yaml) with two groups:
    market     daily market-data pages (gainers, most active, index performance, ...)
    corporate  corporate filings, EQUITY tab only:  corporate_filings/<page>/equity.csv  for
               board_meetings, corporate_actions, event_calendar, financial_results, shareholding_pattern, pledged_data
Use --list to see exactly which files a run will produce.

Setup:
    pip install playwright pandas pyyaml
    playwright install chromium            (real Google Chrome is used if installed)

Usage:
    python nse_scraper.py                              # every page
    python nse_scraper.py --list                       # show the files that WOULD be downloaded, then exit
    python nse_scraper.py --group market               # only the daily market-data pages
    python nse_scraper.py --only corporate_actions     # specific pages (keys from the config)
    python nse_scraper.py --discover board_meetings    # inspect ONE page: tabs, buttons, inputs, data feeds
    python nse_scraper.py --date 2026-11-27            # write into a specific date folder (default: today)
    python nse_scraper.py --force                      # re-download files that already exist
    python nse_scraper.py --headless                   # hide the browser (more likely to be blocked)

Pages with `apis:` in the config (e.g. ASM/GSM surveillance) skip the page UI: the page is opened once for its
cookies, then each JSON feed is fetched inside it and saved as CSV.

How each CSV is produced (first that works):  1. the page's own "Download (.csv)" button
                                              2. the JSON data feed the page loaded
                                              3. the visible <table>
Outputs:  market_data/<date>/<files per config>      market_data/<date>/manifest.csv (one row per file / problem)
          market_data/logs/extraction.log            market_data/debug/ (screenshots + HTML when something fails)

Safe to re-run: files that already exist are skipped (use --force to redo). Empty downloads (header only) are
kept but reported as 'empty' in the manifest and log.
"""
import argparse
import csv
import json
import logging
import random
import re
import shutil
import sys
import tempfile
import time
from datetime import date, datetime, timedelta
from io import StringIO
from pathlib import Path
from urllib.parse import urlparse

import pandas as pd
import yaml
from playwright.sync_api import Error as PWError
from playwright.sync_api import sync_playwright

log = logging.getLogger("nse")

BLOCK_MARKERS = ("access denied", "request unsuccessful", "forbidden", "captcha")
# True when an element is site navigation (header/nav/footer/menu) or a real link that would leave the page
NAV_JS = """el => {
  if (el.closest('header, nav, footer, [class*="navbar" i], [class*="menu" i]')) return true;
  const a = el.tagName === 'A' ? el : el.querySelector('a');
  if (a) { const h = (a.getAttribute('href') || '').trim();
           if (h && !h.startsWith('#') && !h.toLowerCase().startsWith('javascript')) return true; }
  return false; }"""


class Blocked(Exception):
    """The site refused / blocked the request -> rotate user agent and retry."""


# =============================================================== small utilities
def slug(text):
    return re.sub(r"[^a-z0-9]+", "_", str(text).lower()).strip("_") or "default"


def rand_between(pair):
    return random.uniform(pair[0], pair[1])


def count_rows(path: Path):
    """(data rows, columns) of a CSV; (0, 0) if unreadable."""
    try:
        with open(path, encoding="utf-8-sig", errors="replace", newline="") as fh:
            reader = csv.reader(fh)
            header = next(reader, None)
            if not header:
                return 0, 0
            return sum(1 for r in reader if any(c.strip() for c in r)), len(header)
    except OSError:
        return 0, 0


def load_config(path):
    with open(path, encoding="utf-8") as fh:
        cfg = yaml.safe_load(fh)
    for key, p in cfg["pages"].items():
        if sum(k in p for k in ("targets", "all_tabs", "apis")) != 1:
            sys.exit(f"Config error in page '{key}': give exactly one of 'targets', 'all_tabs' or 'apis'")
    return cfg


def setup_logging(root: Path):
    log_file = root / "logs" / "extraction.log"
    log_file.parent.mkdir(parents=True, exist_ok=True)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    log.setLevel(logging.INFO)
    for h in (logging.FileHandler(log_file, encoding="utf-8"), logging.StreamHandler()):
        h.setFormatter(fmt)
        log.addHandler(h)


class Manifest:
    """One row per file written / skipped / failed, appended to market_data/<date>/manifest.csv."""
    FIELDS = ["timestamp", "page", "tab", "file", "method", "rows", "cols", "status", "message"]

    def __init__(self, path: Path):
        self.path, self.rows = path, []

    def add(self, page, tab, file, method, rows, cols, status, message=""):
        self.rows.append(dict(timestamp=datetime.now().isoformat(timespec="seconds"), page=page, tab=tab,
                              file=file, method=method, rows=rows, cols=cols, status=status, message=message))

    def write(self):
        new = not self.path.exists()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.path, "a", newline="", encoding="utf-8") as fh:
            w = csv.DictWriter(fh, fieldnames=self.FIELDS)
            if new:
                w.writeheader()
            w.writerows(self.rows)

    def summary(self):
        return pd.DataFrame(self.rows).groupby("status").size().to_dict() if self.rows else {}


# =============================================================== browser
def open_context(p, cfg, headless, ua_index, profile_dir):
    b = cfg.get("browser", {})
    launch = dict(
        user_data_dir=str(profile_dir),
        headless=headless,
        user_agent=cfg["user_agents"][ua_index % len(cfg["user_agents"])],
        viewport={"width": 1440, "height": 900},
        locale="en-IN",
        timezone_id="Asia/Kolkata",
        accept_downloads=True,
        args=["--disable-blink-features=AutomationControlled"] + list(b.get("extra_args") or []),
    )
    if b.get("executable_path"):
        return p.chromium.launch_persistent_context(executable_path=b["executable_path"], **launch)
    try:   # prefer the real installed Chrome (much harder to fingerprint than bundled Chromium)
        return p.chromium.launch_persistent_context(channel=b.get("channel", "chrome"), **launch)
    except PWError:
        return p.chromium.launch_persistent_context(**launch)


class BrowserSession:
    """ONE Chrome for the whole run. It is only relaunched (new profile + next user agent) after a failure."""

    def __init__(self, p, cfg, headless):
        self.p, self.cfg, self.headless = p, cfg, headless
        self.ctx, self.ua_index, self.warmed = None, None, None
        self.profile, self.profile_is_temp, self.launches = None, False, 0

    def _new_profile(self):
        """Default: a fresh temporary Chrome profile per launch (deleted afterwards). In testing, relaunching Chrome
        on a USED profile made downloads fail silently; a fresh profile worked every time, and after a block it
        also gives a clean identity. Set persistent_profile: true to keep cookies between runs (first launch only)."""
        if self.cfg.get("persistent_profile") and self.launches == 0:
            d = Path(self.cfg.get("profile_dir", "chrome_profile"))
            d.mkdir(parents=True, exist_ok=True)
            return d, False
        return Path(tempfile.mkdtemp(prefix="nse_chrome_")), True

    def context(self, ua_index):
        if self.ctx is not None and self.ua_index == ua_index:
            return self.ctx
        self.close()
        self.profile, self.profile_is_temp = self._new_profile()
        self.launches += 1
        self.ctx = open_context(self.p, self.cfg, self.headless, ua_index, self.profile)
        self.ua_index, self.warmed = ua_index, None
        return self.ctx

    def new_page(self, ua_index, base):
        """A fresh tab; the home page is visited once per browser launch + domain to collect cookies."""
        ctx = self.context(ua_index)
        page = ctx.new_page()
        if self.warmed != base:
            page.goto(base, wait_until="domcontentloaded", timeout=60000)
            time.sleep(rand_between(self.cfg["timing"].get("warmup_s", [2, 4])))
            self.warmed = base
        return page

    def close(self):
        if self.ctx is not None:
            try:
                self.ctx.close()
            except PWError:
                pass
            self.ctx, self.warmed = None, None
            time.sleep(1)
            if self.profile_is_temp and self.profile:
                shutil.rmtree(self.profile, ignore_errors=True)


def capture_json(resp, captured):
    """Remember JSON data feeds (xhr/fetch) the page loads - used as a fallback and by --discover."""
    try:
        if resp.request.resource_type in ("xhr", "fetch") and resp.status == 200 \
                and "json" in (resp.headers.get("content-type") or ""):
            captured.append((resp.url, json.loads(resp.body())))
    except Exception:
        pass


def check_block(page, resp=None):
    if resp is not None and resp.status in (401, 403, 429):
        raise Blocked(f"HTTP {resp.status}")
    try:
        text = page.inner_text("body", timeout=5000).lower()[:2000]
    except PWError:
        raise Blocked("empty body")
    if any(m in text for m in BLOCK_MARKERS):
        raise Blocked("block page detected")


# =============================================================== page inspection helpers
def visible_download_button(page, cfg):
    for sel in cfg["download"]["selectors"]:
        try:
            loc = page.locator(sel)
            for i in range(min(loc.count(), 5)):
                if loc.nth(i).is_visible():
                    return loc.nth(i)
        except PWError:
            continue
    return None


def wait_for_content(page, cfg, timeout):
    """Wait until a Download button or a table/grid with rows appears."""
    end = time.time() + timeout
    while time.time() < end:
        if visible_download_button(page, cfg) or page.locator("table tr").count() > 2 \
                or page.locator("[role='row']").count() > 2:
            return True
        time.sleep(1)
    return False


def list_tabs(page, cfg):
    """Every tab-like element with an accept/reject decision. Navigation items are rejected so a click can
    never take the browser to another page (unless tabs.allow_href_tabs is true)."""
    tcfg = cfg["tabs"]
    out, seen = [], set()
    for sel in tcfg["selectors"]:
        loc = page.locator(sel)
        for i in range(min(loc.count(), 60)):
            el = loc.nth(i)
            try:
                if not el.is_visible():
                    continue
                label = re.sub(r"\s+", " ", el.inner_text(timeout=1000)).strip()
                role_tab = el.get_attribute("role") == "tab"
                is_nav = False if tcfg.get("allow_href_tabs") else el.evaluate(NAV_JS)
            except PWError:
                continue
            if not label or label.lower() in seen:
                continue
            seen.add(label.lower())
            reason = ""
            if len(label) > tcfg.get("max_label_len", 40):
                reason = "label too long"
            elif is_nav and not role_tab:
                reason = "navigation item / real link"
            out.append(dict(label=label, el=el, selector=sel, accepted=not reason, reason=reason))
    return out


def json_to_df(obj):
    """The largest list-of-dicts inside a JSON payload, as a DataFrame."""
    best = []

    def walk(o):
        nonlocal best
        if isinstance(o, list):
            if o and all(isinstance(x, dict) for x in o) and len(o) > len(best):
                best = o
            for x in o[:3]:
                walk(x)
        elif isinstance(o, dict):
            for v in o.values():
                walk(v)

    walk(obj)
    return pd.json_normalize(best) if best else None


def save_view(page, cfg, captured, out_path: Path):
    """Write the current view as CSV. Returns the method used."""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    btn = visible_download_button(page, cfg)
    if btn is not None:
        try:
            with page.expect_download(timeout=cfg["download"]["timeout_s"] * 1000) as dl:
                btn.click()
            dl.value.save_as(out_path)
            return "download button"
        except PWError as e:
            log.warning("download click failed: %s", str(e).splitlines()[0])

    best = None
    for _url, payload in captured:
        df = json_to_df(payload)
        if df is not None and (best is None or len(df) > len(best)):
            best = df
    if best is not None and len(best):
        best.to_csv(out_path, index=False)
        return "json feed"

    try:
        tables = pd.read_html(StringIO(page.content()))
        if tables:
            max(tables, key=len).to_csv(out_path, index=False)
            return "table scrape"
    except ValueError:
        pass
    raise RuntimeError("no download button, JSON feed or table found")


def dump_debug(page, root: Path, key, label):
    d = root / "debug"
    d.mkdir(parents=True, exist_ok=True)
    stem = f"{key}__{slug(label)}"
    try:
        page.screenshot(path=d / f"{stem}.png", full_page=True)
        (d / f"{stem}.html").write_text(page.content(), encoding="utf-8")
        cands = page.locator("[class*='download' i], [id*='download' i], [title*='download' i], text=/download/i")
        snippets = []
        for i in range(min(cands.count(), 15)):
            try:
                snippets.append(cands.nth(i).evaluate("e => e.outerHTML.slice(0, 300)"))
            except PWError:
                pass
        (d / f"{stem}__download_candidates.txt").write_text("\n\n".join(snippets), encoding="utf-8")
        log.info("debug files written: %s", d / stem)
    except PWError:
        pass


# =============================================================== jobs: which tab -> which file
def build_jobs(pcfg, tabs):
    """List of (tab_info | None, relative output path, label). Missing tabs are returned as (None, path, label, True)."""
    jobs, used = [], set()
    accepted = [t for t in tabs if t["accepted"]]
    if "targets" in pcfg:
        # A tab whose label matches the keywords of two or more targets (e.g. the site menu item
        # "Top 20 Gainers/ Losers" or "New 52 Week High/ Low") is a page link, not the tab we want: picking it
        # would save the page's default view for every target. Such tabs are never chosen.
        kw_sets = [tg["tabs"] for tg in pcfg["targets"] if tg.get("tabs")]
        hits = lambda t, kws: any(k in slug(t["label"]) for k in kws)
        accepted = [t for t in accepted if sum(hits(t, kws) for kws in kw_sets) <= 1]
        for tg in pcfg["targets"]:
            kws = tg.get("tabs")
            if kws is None:
                jobs.append(dict(tab=None, out=tg["out"], label="default", missing=False))
                continue
            # prefer a label that starts with the keyword ("GAINERS") over one that only contains it ("Volume Gainers")
            match = next((t for t in accepted if any(slug(t["label"]).startswith(k) for k in kws)), None) \
                or next((t for t in accepted if hits(t, kws)), None)
            if match is None and not accepted and tg.get("default_if_no_tabs"):
                # the page shows no tabs at all -> its default view is the one wanted (e.g. an equity-only page)
                jobs.append(dict(tab=None, out=tg["out"], label="default (page has no tabs)", missing=False))
                continue
            jobs.append(dict(tab=match, out=tg["out"], label=match["label"] if match else "/".join(kws),
                             missing=match is None))
    else:
        at = pcfg["all_tabs"]
        if accepted:
            for t in accepted:
                name, n = slug(t["label"]), 2
                while name in used:
                    name, n = f"{slug(t['label'])}_{n}", n + 1
                used.add(name)
                jobs.append(dict(tab=t, out=f"{at['dir']}/{name}.csv", label=t["label"], missing=False))
        else:
            jobs.append(dict(tab=None, out=at["default_file"], label="default", missing=False))
    return jobs


def click_tab(page, cfg, tab):
    """Click a tab; return False (after going back) if the click navigated to another page."""
    before = urlparse(page.url).path
    tab["el"].click()
    time.sleep(rand_between(cfg["timing"]["tab_wait_s"]))
    wait_for_content(page, cfg, 15)
    if urlparse(page.url).path != before:
        log.warning("clicking '%s' navigated away (%s) -> going back", tab["label"], page.url)
        page.go_back(wait_until="domcontentloaded")
        time.sleep(rand_between(cfg["timing"].get("settle_s", [2, 2])))
        return False
    return True


# =============================================================== scraping one page
def scrape_page(session, cfg, key, pcfg, base, ua_index, out_dir, manifest, args):
    root = Path(cfg["root"])
    captured = []
    page = session.new_page(ua_index, base)
    page.on("response", lambda r: capture_json(r, captured))
    saved = skipped = 0
    try:
        resp = page.goto(base + pcfg["path"], wait_until="domcontentloaded", timeout=60000)
        check_block(page, resp)
        wait_for_content(page, cfg, cfg["timing"]["content_wait_s"])
        time.sleep(rand_between(cfg["timing"].get("settle_s", [2, 2])))

        tabs = list_tabs(page, cfg)
        log.info("[%s] tabs accepted: %s | rejected: %s", key,
                 [t["label"] for t in tabs if t["accepted"]] or "none",
                 [f"{t['label']} ({t['reason']})" for t in tabs if not t["accepted"]] or "none")

        for job in build_jobs(pcfg, tabs):
            rel, label, tab = job["out"], job["label"], job["tab"]
            if job["missing"]:
                log.warning("[%s] no tab matching '%s' for %s", key, label, rel)
                manifest.add(key, label, rel, "", 0, 0, "tab_not_found", "no tab matched the keywords in the config")
                continue
            out = out_dir / rel
            if out.exists() and out.stat().st_size > 0 and not args.force:
                rows, cols = count_rows(out)
                manifest.add(key, label, rel, "", rows, cols, "exists")
                skipped += 1
                continue
            try:
                if tab is not None:
                    captured.clear()                     # JSON fallback must use THIS tab's feed
                    if not click_tab(page, cfg, tab):
                        manifest.add(key, label, rel, "", 0, 0, "failed", "click navigated away")
                        continue
                check_block(page)
                method = save_view(page, cfg, captured, out)
                rows, cols = count_rows(out)
                status = "ok" if rows > 0 else "empty"
                (log.info if rows else log.warning)("[%s] %s -> %s via %s (%d rows)", key, label, rel, method, rows)
                manifest.add(key, label, rel, method, rows, cols, status)
                saved += 1
            except (RuntimeError, PWError) as e:
                msg = str(e).splitlines()[0]
                log.error("[%s] %s: %s", key, label, msg)
                dump_debug(page, root, key, label)
                manifest.add(key, label, rel, "", 0, 0, "failed", msg)

        if saved == 0 and skipped == 0:
            raise RuntimeError("nothing saved")
    except PWError as e:                                  # navigation errors, timeouts, connection resets
        dump_debug(page, root, key, "error")
        raise Blocked(str(e).splitlines()[0])
    finally:
        try:
            page.close()
        except PWError:
            pass


# =============================================================== api pages (JSON feeds fetched inside the page)
def fill_api_url(url, day, lookback_days):
    end = date.fromisoformat(day)
    start = end - timedelta(days=int(lookback_days or 0))
    return url.format(from_dmy=start.strftime("%d-%m-%Y"), to_dmy=end.strftime("%d-%m-%Y"))


def records_at(obj, path):
    """'longterm.data' -> obj['longterm']['data']; '' -> obj itself. Returns a list of dicts."""
    for k in [k for k in (path or "").split(".") if k]:
        obj = obj.get(k) if isinstance(obj, dict) else None
    if isinstance(obj, dict) and obj.get("data") is not None and not path:
        obj = obj["data"]
    if not isinstance(obj, list):
        raise RuntimeError(f"no record list at '{path}' (got {type(obj).__name__})")
    return obj


def scrape_api_page(session, cfg, key, pcfg, base, ua_index, out_dir, manifest, args, day):
    """Open the page once (cookies), then fetch each feed with the page's own fetch() and save it as CSV."""
    page = session.new_page(ua_index, base)
    saved = skipped = 0
    try:
        resp = page.goto(base + pcfg["path"], wait_until="domcontentloaded", timeout=60000)
        check_block(page, resp)
        time.sleep(rand_between(cfg["timing"].get("settle_s", [3, 3])))
        fetched = 0
        for api in pcfg["apis"]:
            rel, out = api["out"], out_dir / api["out"]
            if out.exists() and out.stat().st_size > 0 and not args.force:
                rows, cols = count_rows(out)
                manifest.add(key, "api", rel, "", rows, cols, "exists")
                skipped += 1
                continue
            url = fill_api_url(api["url"], day, api.get("lookback_days"))
            if fetched:                                  # never two feed requests back to back
                time.sleep(rand_between(cfg["timing"].get("api_gap_s", [0, 0])))
            fetched += 1
            try:
                res = page.evaluate("""async u => { const r = await fetch(u, {credentials: 'include'});
                                       return {status: r.status, text: await r.text()}; }""", url)
                if res["status"] != 200:
                    raise RuntimeError(f"HTTP {res['status']} for {url}")
                try:
                    payload = json.loads(res["text"])
                except ValueError:
                    raise Blocked(f"not JSON from {url}: {res['text'][:80]!r}")
                df = pd.json_normalize(records_at(payload, api.get("records", "")))
                df.insert(0, "fetched_at", datetime.now().isoformat(timespec="seconds"))
                out.parent.mkdir(parents=True, exist_ok=True)
                df.to_csv(out, index=False, encoding="utf-8")
                status = "ok" if len(df) else "empty"
                (log.info if len(df) else log.warning)("[%s] %s -> %s via api (%d rows)", key, url, rel, len(df))
                manifest.add(key, "api", rel, "api", len(df), df.shape[1], status)
                saved += 1
            except (RuntimeError, PWError) as e:
                msg = str(e).splitlines()[0]
                log.error("[%s] %s: %s", key, rel, msg)
                manifest.add(key, "api", rel, "", 0, 0, "failed", msg)
        if saved == 0 and skipped == 0:
            raise RuntimeError("nothing saved")
    except PWError as e:
        raise Blocked(str(e).splitlines()[0])
    finally:
        try:
            page.close()
        except PWError:
            pass


# =============================================================== discover mode
def discover(session, cfg, key, args):
    pcfg = cfg["pages"][key]
    root = Path(cfg["root"])
    captured = []
    base = cfg["bases"][0]
    page = session.new_page(0, base)
    page.on("response", lambda r: capture_json(r, captured))
    try:
        page.goto(base + pcfg["path"], wait_until="domcontentloaded", timeout=60000)
        found = wait_for_content(page, cfg, cfg["timing"]["content_wait_s"])
        time.sleep(3)
        d = root / "debug" / key
        d.mkdir(parents=True, exist_ok=True)
        page.screenshot(path=d / "discover.png", full_page=True)
        (d / "discover.html").write_text(page.content(), encoding="utf-8")

        print(f"\n===== DISCOVER: {key} =====")
        print("url          :", page.url)
        print("title        :", page.title())
        print("content found:", found, "| <table>:", page.locator("table").count(),
              "| rows:", page.locator("table tr").count(), "| [role=row]:", page.locator("[role='row']").count())

        print("\n-- tabs --")
        for t in list_tabs(page, cfg):
            print(f"  {'ACCEPT' if t['accepted'] else 'reject'}  {t['label']!r:40} {t['selector']:28} {t['reason']}")

        print("\n-- download button --")
        btn = visible_download_button(page, cfg)
        print("  found:", bool(btn), "|", btn.evaluate("e => e.outerHTML.slice(0, 200)") if btn else "none")

        print("\n-- form controls (inputs / selects / buttons) --")
        controls = page.evaluate("""() => [...document.querySelectorAll('input, select, textarea, button')]
            .filter(e => e.offsetParent !== null).slice(0, 40)
            .map(e => ({tag: e.tagName.toLowerCase(), type: e.type || '', id: e.id || '', name: e.name || '',
                        placeholder: e.placeholder || '', text: (e.innerText || e.value || '').trim().slice(0, 40)}))""")
        for c in controls:
            print("  ", {k: v for k, v in c.items() if v})

        print("\n-- JSON data feeds loaded by the page --")
        for url, payload in captured[:25]:
            df = json_to_df(payload)
            print(f"  {len(json.dumps(payload)):>8} bytes  rows={len(df) if df is not None else '-':<6} {url[:110]}")
        print(f"\nScreenshot + HTML saved in {d}")
        print("Send me this output. If the page needs a date range or a search before it shows data, the controls "
              "list above shows the input names to fill.")
    finally:
        session.close()


# =============================================================== main
def selected_keys(cfg, args):
    unknown = [k for k in (args.only or []) if k not in cfg["pages"]]
    if unknown:
        sys.exit(f"Unknown page keys {unknown}. Pages: {list(cfg['pages'])}")
    return [k for k, v in cfg["pages"].items()
            if (not args.only or k in args.only) and (args.group == "all" or v.get("group") == args.group)]


def list_plan(cfg, args):
    """Print exactly which files a run would produce (no browser needed)."""
    day = args.date or date.today().isoformat()
    print(f"\nPlan for market_data/{day}/  (config: {args.config})\n")
    n = 0
    for key in selected_keys(cfg, args):
        pcfg = cfg["pages"][key]
        print(f"[{pcfg.get('group', '-')}] {key}   {pcfg['path']}")
        if "apis" in pcfg:
            for api in pcfg["apis"]:
                print(f"     api {api['url'][:28]:28} -> {api['out']}")
                n += 1
        elif "targets" in pcfg:
            for tg in pcfg["targets"]:
                tab = "tab matching " + "/".join(tg["tabs"]) if tg.get("tabs") else "default view"
                print(f"     {tab:32} -> {tg['out']}")
                n += 1
        else:
            print(f"     EVERY tab                        -> {pcfg['all_tabs']['dir']}/<tab>.csv   (not equity-only!)")
            n += 1
    print(f"\n{n} files from {len(selected_keys(cfg, args))} pages")


def outputs_present(pcfg, out_dir: Path) -> bool:
    """True when every file this page would write is already there (e.g. uploaded from a PC whose IP NSE allows):
    the page is then skipped without opening the browser."""
    if "apis" in pcfg:
        rels = [a["out"] for a in pcfg["apis"]]
    elif "targets" in pcfg:
        rels = [tg["out"] for tg in pcfg["targets"]]
    else:                                                    # all_tabs: file names depend on the tabs found
        d = out_dir / pcfg["all_tabs"]["dir"]
        return (d.is_dir() and any(f.stat().st_size > 0 for f in d.glob("*.csv"))) or \
            ((out_dir / pcfg["all_tabs"]["default_file"]).exists())
    return all((out_dir / r).exists() and (out_dir / r).stat().st_size > 0 for r in rels)


def run(cfg, args):
    if args.list:
        return list_plan(cfg, args)
    root = Path(cfg["root"])
    setup_logging(root)
    day = args.date or date.today().isoformat()
    out_dir = root / day

    with sync_playwright() as p:
        session = BrowserSession(p, cfg, args.headless)
        if args.discover:
            if args.discover not in cfg["pages"]:
                sys.exit(f"Unknown page '{args.discover}'. Pages: {list(cfg['pages'])}")
            return discover(session, cfg, args.discover, args)

        keys = selected_keys(cfg, args)
        log.info("=== run started: %d pages -> %s ===", len(keys), out_dir)

        manifest = Manifest(out_dir / "manifest.csv")
        failed, ua_index = [], random.randrange(len(cfg["user_agents"]))
        t = cfg["timing"]
        # NSE blocks whole IP ranges (e.g. cloud VMs get HTTP 403 / ERR_HTTP2_PROTOCOL_ERROR on every page).
        # After this many pages in a row fail with nothing saved in the run, the rest are skipped, not retried.
        give_up_after = int(t.get("give_up_after_failed_pages", 2) or 0)
        streak, any_ok, blocked = 0, False, False
        started = False
        for key in keys:
            pcfg, ok = cfg["pages"][key], False
            if not args.force and outputs_present(pcfg, out_dir):
                log.info("[%s] files already present for %s -> skipped", key, day)
                manifest.add(key, "", "", "", 0, 0, "exists", "all files present before the run")
                any_ok = True
                continue
            if blocked:
                failed.append(key)
                manifest.add(key, "", "", "", 0, 0, "page_failed", "skipped: site blocked this machine")
                continue
            if not started:                              # random start, only when a request is really made
                d = rand_between(t.get("start_delay_s", [0, 0]))
                log.info("starting in %.0f s (random start delay)", d)
                time.sleep(d)
                started = True
            for attempt in range(1, t["attempts"] + 1):
                base = cfg["bases"][(attempt - 1) % len(cfg["bases"])]
                try:
                    log.info("[%s] attempt %d, UA #%d, %s", key, attempt, ua_index % len(cfg["user_agents"]), base)
                    if "apis" in pcfg:
                        scrape_api_page(session, cfg, key, pcfg, base, ua_index, out_dir, manifest, args, day)
                    else:
                        scrape_page(session, cfg, key, pcfg, base, ua_index, out_dir, manifest, args)
                    ok = True
                    break
                except (Blocked, RuntimeError, PWError) as e:
                    log.warning("[%s] failed: %s -> rotating user agent", key, str(e).splitlines()[0])
                    session.close()                     # relaunch with the next user agent
                    ua_index += 1
                    time.sleep(min(60, 2 ** attempt * 3) + random.uniform(0, 3))
            if not ok:
                log.error("[%s] gave up", key)
                failed.append(key)
                manifest.add(key, "", "", "", 0, 0, "page_failed", "all attempts failed")
                streak += 1
                if give_up_after and not any_ok and streak >= give_up_after:
                    blocked = True
                    log.error("first %d pages all failed: NSE is blocking this machine (cloud IPs get HTTP 403) -> "
                              "skipping the remaining pages; build_universe falls back to bhavcopy lists", streak)
            else:
                streak, any_ok = 0, True
            if random.random() < float(t.get("long_break_chance", 0) or 0):
                d = rand_between(t["long_break_s"])
                log.info("longer break: %.0f s", d)
            else:
                d = rand_between(t["page_pause_s"])
            time.sleep(d)
        session.close()

    manifest.write()
    log.info("=== done: %s | failed pages: %s | manifest: %s ===", manifest.summary(), failed or "none",
             out_dir / "manifest.csv")
    bad = [r for r in manifest.rows if r["status"] in ("empty", "failed", "tab_not_found", "page_failed")]
    if bad:
        print("\nNeeds attention:")
        for r in bad:
            print(f"  {r['status']:14} {r['page']:26} {r['tab'][:25]:25} {r['message']}")


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="Download NSE page/tab CSVs into market_data/<date>/")
    ap.add_argument("--config", default="scraper_config.yaml")
    ap.add_argument("--group", choices=["all", "market", "corporate"], default="all")
    ap.add_argument("--only", nargs="+", help="page keys from the config")
    ap.add_argument("--list", action="store_true", help="show which files this run would download, then exit")
    ap.add_argument("--discover", metavar="PAGE", help="inspect one page (tabs, buttons, inputs, data feeds) and exit")
    ap.add_argument("--date", help="output folder date YYYY-MM-DD (default: today)")
    ap.add_argument("--force", action="store_true", help="re-download files that already exist")
    ap.add_argument("--headless", action="store_true", help="hide the browser (more likely to be blocked)")
    a = ap.parse_args()
    run(load_config(a.config), a)