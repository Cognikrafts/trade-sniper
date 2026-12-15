"""trade_plan.py - the trade-plan agent: Entry / SL / T1 / T2 for the Stage-1 picks, plus a global-indices verdict.

    python trade_plan.py --date 2026-12-11 --config trade_plan.yaml --technical-config technical.yaml
    python trade_plan.py ... --explain NH          # also print the 10 best candidate plans for one stock
    python trade_plan.py ... --no-journal          # don't log this run (experiments)

Run from the folder that contains market_data/ (the pipeline does this). Steps:
  1. learning loop first (trade_feedback daily): replay earlier plans on the bars that followed, refit the
     calibration (with selection: p_t1 also retune min_p_t1 toward a real 70% T1 hit rate) and pick the best
     after-T1 stop rule;
  2. plans for every stock in stage1_top15.csv (+ stage1_fresh.csv) with the engine in trade_engine.py, on
     split/bonus-adjusted bhavcopy bars;
  3. global overlay from market_regime_today.json + global/global_indices.csv: market light (GREEN/AMBER/RED),
     size multiplier, GIFT Nifty gap handling -> TAKE / TAKE_REDUCED / WAIT / WATCH / SKIP;
  4. outputs  <date>/trade_plan.csv, <date>/trade_plan.md, and every plan + its full context appended to
     trade_model/trade_journal.csv (the dataset for the ML model later).
"""
import argparse
import json
import logging
import math
import sys
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent))
import trade_engine as TE  # noqa: E402
import trade_feedback as FB  # noqa: E402

log = logging.getLogger("trade_plan")
CONTEXT_COLS = ["list", "slot", "model_rank", "sector", "S_final", "Q", "V", "G", "T", "N", "X", "P", "C", "R", "regime", "M",
                "hm_beta_1y", "x_global_link", "light", "global_score", "flows_score", "breadth_score", "gift_pct",
                "us_day_pct", "asia_day_pct", "price_regime", "price_bias", "macro_action", "size_mult", "final_qty"]
MOM_COLS = ["symbol", "mom_x", "mom_rank", "avoid_reason"]
RANK_COLS = ["symbol", "name", "composite", "technical_score", "confidence", "trend_label", "dist_sma200_pct",
             "red_flag_count", "avg_traded_value_20d_cr"]
STAGE1_COLS = ["symbol", "model_rank", "sector", "S_final", "Q", "V", "G", "T", "N", "X", "P", "C", "R", "regime", "M",
               "hm_beta_1y", "x_global_link", "days_to_results", "liquidity_cr"]


# ============================================================================================ inputs
def read(path, **kw):
    return pd.read_csv(path, **kw) if Path(path).exists() else None


def picks(day, lists):
    files = {"top15": "stage1_top15.csv", "fresh": "stage1_fresh.csv"}
    parts = []
    for k in lists:
        d = read(TE.ROOT / day / files[k])
        if d is not None and len(d):
            d = d.assign(list=k)
            if "slot" not in d:
                d["slot"] = range(1, len(d) + 1)
            parts.append(d[["symbol", "list", "slot"]])
    if not parts:
        raise SystemExit(f"no stage1_top15.csv / stage1_fresh.csv for {day}: run stage1_equation first")
    return pd.concat(parts, ignore_index=True).drop_duplicates("symbol")


def stock_rows(day, sel):
    d = sel.copy()
    rank = read(TE.ROOT / day / "rank.csv")
    if rank is not None:
        d = d.merge(rank[[c for c in RANK_COLS if c in rank]], on="symbol", how="left")
    s1 = read(TE.ROOT / day / "stage1_scores.csv")
    if s1 is not None:
        d = d.merge(s1[[c for c in STAGE1_COLS if c in s1]], on="symbol", how="left")
    mom = read(TE.ROOT / day / "momentum_rank.csv")
    if mom is not None:
        d = d.drop(columns=[c for c in MOM_COLS[1:] if c in d]).merge(
            mom[[c for c in MOM_COLS if c in mom]], on="symbol", how="left")
    if "avg_traded_value_20d_cr" not in d:
        d["avg_traded_value_20d_cr"] = np.nan
    if "liquidity_cr" in d:
        d["avg_traded_value_20d_cr"] = d["avg_traded_value_20d_cr"].fillna(d["liquidity_cr"])
    return d


# ============================================================================================ global overlay
def macro_view(day, mc):
    """Market light and world-index context for the day."""
    v = {"light": "AMBER", "M": None, "label": "neutral", "global_score": None, "flows_score": None,
         "breadth_score": None, "gift_pct": None, "us_day_pct": None, "asia_day_pct": None, "notes": [], "indices": None,
         "price_regime": None, "price_bias": None, "date": day}
    pf = TE.ROOT / day / "price_regime.json"                  # momentum_rank step: Notion step-1 bias from prices
    if pf.exists():
        pr = json.loads(pf.read_text(encoding="utf-8"))
        v.update(price_regime=pr.get("label"), price_bias=pr.get("bias"))
    else:
        v["notes"].append("no price_regime.json: no Bearish size cut")
    f = TE.ROOT / day / "market_regime_today.json"
    if f.exists():
        r = json.loads(f.read_text(encoding="utf-8"))
        ss = r.get("sub_scores") or {}
        reg = ((r.get("details") or {}).get("global") or {}).get("by_region_day_pct") or {}
        v.update(M=r.get("M"), label=r.get("effective_label", "neutral"), global_score=ss.get("global"),
                 flows_score=ss.get("flows"), breadth_score=ss.get("breadth"),
                 us_day_pct=reg.get("US"), asia_day_pct=reg.get("Asia"))
        if v["label"] == "risk_on" or (v["M"] is not None and v["M"] >= mc["green_at"]):
            v["light"] = "GREEN"
        if v["label"] == "risk_off" or (v["M"] is not None and v["M"] <= mc["red_at"]):
            v["light"] = "RED"
    else:
        v["notes"].append("no market_regime_today.json: neutral (AMBER)")
    g = read(TE.ROOT / day / "global" / "global_indices.csv")
    if g is not None:
        v["indices"] = g
        gift = g[g["key"] == "gift_nifty"]
        if len(gift) and pd.notna(gift["change_pct"].iloc[0]):
            v["gift_pct"] = float(gift["change_pct"].iloc[0])
    return v


def results_sessions(days_to_results, day):
    """Sessions from the run date to the company's next results date (weekdays; 0 = results on the run date
    itself). None when the date is unknown or already past."""
    try:
        d = float(days_to_results)
    except (TypeError, ValueError):
        return None
    if not np.isfinite(d) or d < 0:
        return None
    d0 = np.datetime64(str(day)[:10], "D")
    return int(np.busday_count(d0, d0 + int(d)))


def overlay(plan, row, mv, mc):
    """-> macro_action, size_mult, final quantities, order hints."""
    o = {"macro_action": None, "size_mult": 1.0, "final_qty": 0, "final_qty_t1": 0, "max_buy": np.nan, "when": "",
         "macro_note": []}
    act = plan.get("action")
    if act == "AVOID":
        o["macro_action"] = "SKIP"
        return o
    mult = mc["size_mult"][mv["light"]]
    o["macro_note"].append(f"market {mv['light']}" + (f" (M {mv['M']:.0f})" if mv["M"] is not None else ""))
    pmult = (mc.get("price_regime_mult") or {}).get(mv.get("price_regime"), 1.0)
    if pmult < 1.0:                     # a cap, not stacked on the light: a RED light on a Bearish day stays 0.5
        mult = min(mult, pmult)
        o["macro_note"].append(f"price regime {mv['price_regime']} (bias {mv['price_bias']:+d}): size capped at {pmult:g}")
    beta = TE.num(row.get("hm_beta_1y"), np.nan)
    if mv["light"] == "RED" and beta >= mc["high_beta"]:
        mult *= mc["high_beta_red_mult"]
        o["macro_note"].append(f"high beta {beta:.2f} on a RED day")
    link = TE.num(row.get("x_global_link"), np.nan)
    if link < mc["weak_link_below"]:
        mult *= mc["weak_link_mult"]
        o["macro_note"].append(f"linked world index weak ({link:.0f})")
    o["size_mult"] = round(mult, 3)
    gift = mv["gift_pct"]
    if plan.get("order") == "MARKET":
        o["max_buy"] = round(plan["entry"] + mc["max_chase_atr"] * plan.get("atr", 0), 2)
        o["when"] = "at the open, not above max_buy"
        if gift is not None and gift <= mc["gift_gap_down_pct"]:
            o["when"] = "gap-down expected: wait 15 min, then LIMIT at entry"
            o["macro_note"].append(f"GIFT Nifty {gift:+.2f}%")
        elif gift is not None and gift >= mc["gift_gap_up_pct"]:
            o["when"] = "gap-up expected: don't chase above max_buy; skip if it opens higher"
            o["macro_note"].append(f"GIFT Nifty {gift:+.2f}%")
    elif plan.get("order") == "LIMIT":
        o["when"] = "place limit before the open, valid 5 sessions"
        if gift is not None and gift >= mc["gift_gap_up_pct"]:
            o["macro_note"].append(f"GIFT Nifty {gift:+.2f}%: pullback fill less likely today")
    elif plan.get("order") == "BUY-STOP":
        o["when"] = "buy-stop at entry, valid 5 sessions"
        if mv["light"] == "RED":
            o["macro_note"].append("breakouts fail more often on RED days")
    q = int(math.floor((plan.get("qty") or 0) * mult))
    o["final_qty"] = q
    o["final_qty_t1"] = q if q <= 1 else int(math.ceil(q * 0.5))
    rs = results_sessions(row.get("days_to_results"), mv["date"])
    rb = mc.get("results_blackout_sessions") or 0
    if act == "WATCH":
        o["macro_action"] = "WATCH"
    elif rb and rs is not None and rs <= rb:
        o["macro_action"] = "WATCH"
        due = (pd.Timestamp(str(mv["date"])[:10]) + pd.Timedelta(days=int(float(row["days_to_results"])))).date()
        o["macro_note"].append(f"results due {due}: no new entry within {rb} sessions of results")
    elif mult < mc["skip_size_below"] or q < 1:
        o["macro_action"] = "SKIP"
        o["macro_note"].append("size too small after the macro cut")
    elif mv["light"] == "RED" and (mv["global_score"] or 50) < mc["wait_on_red_global"] and plan.get("order") == "MARKET":
        o["macro_action"] = "WAIT"
        o["macro_note"].append(f"world markets very weak (global {mv['global_score']:.0f}): wait one session")
    else:
        o["macro_action"] = "TAKE" if mult >= 0.999 else "TAKE_REDUCED"
    return o


# ============================================================================================ outputs
def fmt(x, d=2):
    return "–" if x is None or (isinstance(x, float) and math.isnan(x)) else f"{x:,.{d}f}"


def rules_text(cal, lc):
    if (lc or {}).get("selection", "p_t1") == "edge":
        return (f"Rules: T1 at least {lc['min_rr_t1']}× the risk, stop at most {lc.get('max_stop_atr')} ATR / "
                f"{lc['max_risk_pct']}% away; a plan needs a calibrated P(T1) at least "
                f"{lc.get('min_edge_p_t1', 0):.0%} above its break-even (\"needs\") and the best expected R after costs.")
    return f"Rules: T1 only if calibrated P(T1 before SL) ≥ {cal['min_p_t1']:.0%}."


def write_md(path, day, out, mv, cal, lc=None):
    L = [f"# Trade plan · {day}", "",
         f"**Market light: {mv['light']}**  ·  regime {mv['label']}  ·  M {fmt(mv['M'], 1)}  ·  "
         f"**price regime {mv['price_regime'] or '–'}** (bias {mv['price_bias'] if mv['price_bias'] is not None else '–'})  ·  "
         f"global {fmt(mv['global_score'], 0)}  ·  FII/DII flows {fmt(mv['flows_score'], 0)}  ·  breadth {fmt(mv['breadth_score'], 0)}",
         f"US last session {fmt(mv['us_day_pct'])}%  ·  Asia today {fmt(mv['asia_day_pct'])}%  ·  GIFT Nifty {fmt(mv['gift_pct'])}%",
         "", f"{rules_text(cal, lc)} At T1 sell half; then the stop on the rest "
         f"moves **{ {'breakeven': 'to entry (breakeven)', 't1': 'to T1', 'trail': 'trailing 2 ATR below the high'}[cal['after_t1_mode']] }**. "
         "Exit the rest at T2, at that stop, or after 20 sessions.", ""]
    if mv["indices"] is not None:
        g = mv["indices"]
        L += ["| index | region | last | day % | week % |", "|---|---|---|---|---|"]
        L += [f"| {r['name']} | {r['region']} | {fmt(r['price'])} | {fmt(r['change_pct'])} | {fmt(r['week_change_pct'])} |"
              for _, r in g.iterrows()]
        L.append("")
    L += ["| # | stock | list | verdict | order | entry | SL | T1 | T2 | P(T1) | needs | days→T1 | qty (T1/rest) | why |",
          "|---|---|---|---|---|---|---|---|---|---|---|---|---|---|"]
    for k, r in enumerate(out.itertuples(), 1):
        if pd.isna(r.entry):
            L.append(f"| {k} | {r.symbol} | {r.list} | {r.macro_action} | – | – | – | – | – | – | – | – | – | {r.notes} |")
            continue
        why = "; ".join(x for x in [r.setup, r.macro_note, r.notes] if isinstance(x, str) and x)
        L.append(f"| {k} | {r.symbol} | {r.list} | **{r.macro_action}** | {r.order} | {fmt(r.entry)} | {fmt(r.sl)} | "
                 f"{fmt(r.t1)} | {fmt(r.t2)} | {r.p_t1:.0%} | "
                 f"{(f'{r.be_p_t1:.0%}' if pd.notna(getattr(r, 'be_p_t1', np.nan)) else '–')} | {fmt(r.exp_days_t1, 0)} | "
                 f"{int(r.final_qty)} ({int(r.final_qty_t1)}/{int(r.final_qty - r.final_qty_t1)}) | {why} |")
    L += ["", "TAKE = full size · TAKE_REDUCED = size cut by the market light / beta / world-index link · "
          "WAIT = skip today, re-check tomorrow · WATCH = plan is weak or results are due within the blackout · "
          "SKIP = no plan passes the rules.",
          "", "_Model output for research, not investment advice._"]
    path.write_text("\n".join(L) + "\n", encoding="utf-8")


def append_journal(out, path, day):
    j = out[out["entry"].notna()].copy()
    j["run_date"], j["source"] = day, "live"
    j = j[[c for c in FB.PLAN_COLS + CONTEXT_COLS if c in j]]
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        j = pd.concat([pd.read_csv(path), j], ignore_index=True)
    j = j.drop_duplicates(["run_date", "symbol", "source"], keep="last")
    j.to_csv(path, index=False)
    return len(j)


# ============================================================================================ main
def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--date", required=True)
    ap.add_argument("--config", required=True)
    ap.add_argument("--technical-config", required=True)
    ap.add_argument("--explain")
    ap.add_argument("--no-journal", action="store_true")
    ap.add_argument("--skip-feedback", action="store_true")
    a = ap.parse_args()
    day = a.date

    cfg = TE.load_cfg(a.config)
    if not a.skip_feedback:
        try:
            FB.resolve(cfg, day)
            FB.calibrate(cfg, day)
        except Exception as e:                                 # noqa: BLE001 - planning must still run
            log.warning("feedback step failed (planning continues with the last calibration): %s", e)
        cfg = TE.load_cfg(a.config)
    cal = cfg["calib"]
    log.info("calibration %s | min_p_t1 %.2f | after-T1 %s | vol_mult %.3f", cal["version"], cal["min_p_t1"],
             cal["after_t1_mode"], cal["vol_mult"])

    rows = stock_rows(day, picks(day, cfg["lists"]))
    news = TE.news_scores(read(TE.ROOT / day / "news_articles.csv", encoding="utf-8-sig"),
                          read(TE.ROOT / day / "news_summary.csv", encoding="utf-8-sig"), cfg)
    store = TE.BarStore(day, rows["symbol"].tolist(), cfg["bars"]["max_sessions"])
    if store.last_date != pd.Timestamp(day):
        log.warning("newest bhavcopy is %s, not %s", store.last_date.date(), day)
    mv = macro_view(day, cfg["macro"])
    log.info("market light %s (M %s, label %s, GIFT %s%%) | price regime %s (bias %s)", mv["light"], mv["M"],
             mv["label"], mv["gift_pct"], mv["price_regime"], mv["price_bias"])
    reg_platt = (cfg["calib"].get("platt_t1_by_regime") or {}).get(mv["label"])
    if reg_platt:                                             # P(T1) calibrated for today's market regime
        cfg["calib"]["platt_t1"] = {"a": reg_platt["a"], "b": reg_platt["b"]}
        log.info("P(T1) calibration for regime %s (n=%s): %s", mv["label"], reg_platt.get("n"), reg_platt)

    rng = np.random.default_rng(cfg["simulation"]["seed"])
    res = []
    for _, r in rows.iterrows():
        row = r.to_dict()
        explain = bool(a.explain) and a.explain.upper() == r["symbol"]
        plan, plans = TE.plan_stock(row, store.bars(r["symbol"]), news, cfg, rng, explain=explain)
        o = overlay(plan, row, mv, cfg["macro"])
        o["macro_note"] = "; ".join(o["macro_note"])
        plan["notes"] = "; ".join(plan["notes"])
        ctx = {k: row.get(k) for k in CONTEXT_COLS if k in row}
        ctx.update({k: mv[k] for k in ("light", "global_score", "flows_score", "breadth_score", "gift_pct",
                                       "us_day_pct", "asia_day_pct", "price_regime", "price_bias")})
        res.append({**ctx, **plan, **o})
        if explain:
            cols = ["setup", "entry", "sl", "t1", "t2", "p_fill", "p_sl", "p_t1", "p_t2", "ev_R", "score",
                    "exp_days_t1", "exp_days"]
            print(f"\n{r['symbol']}: top candidate plans")
            print(pd.DataFrame(plans[:10], columns=cols).round(3).to_string(index=False))

    out = pd.DataFrame(res)
    for c in ("score_R", "entry", "order", "setup", "sl", "t1", "t2", "p_t1", "exp_days_t1", "final_qty_t1"):
        if c not in out:
            out[c] = np.nan
    order = {"TAKE": 0, "TAKE_REDUCED": 1, "WAIT": 2, "WATCH": 3, "SKIP": 4}
    out = out.assign(_o=out["macro_action"].map(order), _l=(out["list"] != "top15").astype(int))
    out = out.sort_values(["_o", "_l", "score_R"], ascending=[True, True, False]).drop(columns=["_o", "_l"])
    first = ["symbol", "list", "slot", "sector", "macro_action", "action", "order", "when", "setup", "close", "entry",
             "max_buy", "sl", "t1", "t2", "p_t1", "be_p_t1", "edge_p_t1", "p_sl", "p_t2", "exp_days_t1", "p75_days_t1", "exp_days", "after_t1",
             "qty", "final_qty", "final_qty_t1", "size_mult", "risk_pct", "t1_pct", "t2_pct", "rr_t1", "rr_t2", "ev_R",
             "score_R", "light", "macro_note", "notes"]
    out = out[[c for c in first if c in out] + [c for c in out if c not in first]]
    if "final_qty_t1" not in out:
        out["final_qty_t1"] = 0
    dest = TE.ROOT / day
    out.to_csv(dest / "trade_plan.csv", index=False)
    write_md(dest / "trade_plan.md", day, out, mv, cal, cfg["levels"])
    log.info("wrote %s and trade_plan.md (%d stocks)", dest / "trade_plan.csv", len(out))
    if not a.no_journal:
        log.info("journal: %d rows in %s", append_journal(out, cfg["P"]["journal"], day), cfg["P"]["journal"])

    show = ["symbol", "list", "macro_action", "order", "entry", "sl", "t1", "t2", "p_t1", "exp_days_t1", "final_qty",
            "size_mult"]
    pd.set_option("display.width", 200)
    print(f"\nMarket light {mv['light']} | regime {mv['label']} | M {mv['M']} | GIFT {mv['gift_pct']}% | "
          f"after-T1: {cal['after_t1_mode']} | " + (f"edge >= {cfg['levels'].get('min_edge_p_t1', 0):.0%} over break-even"
                                                    if cfg["levels"].get("selection") == "edge" else
                                                    f"min P(T1) {cal['min_p_t1']:.0%}"))
    print(out[[c for c in show if c in out]].to_string(index=False))


if __name__ == "__main__":
    main()
