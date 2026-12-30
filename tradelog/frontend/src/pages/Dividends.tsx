import { Fragment, useEffect, useState } from "react";
import Accumulation from "../components/Accumulation";
import { api, fmtDT, inr, num, pnlClass } from "../api";

type Plan = { start: string; asof: string; prices: number[]; reached: (string | null)[]; stopped?: string };
type Pick = {
  shortlist?: "core" | "reserve" | null; shortlist_why?: string | null;
  priority?: number | null; f_fundamentals?: number | null; f_fd?: number | null; f_valuation?: number | null; f_market?: number | null;
  vs_nifty_6m?: number | null; fd_price_growth_pct?: number | null;
  fd_income_year?: number | null; fd_total_year?: number | null; fd_growth_pct?: number | null; fd_note?: string | null;
  plan?: Plan | null; below_high_pct?: number | null; volume_ratio?: number | null; delivered_ratio?: number | null;
  symbol: string; name: string | null; industry: string | null; signal: string; why: string | null; score: number | null;
  close: number; buy_below: number | null; accumulate_below: number | null; low_52w: number | null; above_low_pct: number | null; yield_safe_pct: number | null; yield_median_5y_pct: number | null;
  dps_safe: number | null; dps_cagr_5y_pct: number | null; years_paid: number | null; payout_3y_pct: number | null;
  fcf_cover_3y: number | null; debt_equity: number | null; return_5y_pct: number | null; pe: number | null;
  pe_median_5y: number | null; months: number[] | null; next_ex: string | null; next_ex_announced: boolean;
};
type Item = {
  key: string; symbol: string; name: string | null; industry: string | null; sent_at: string; price_date: string; price: number;
  buy_below: number | null; score: number | null; yield_pct: number | null; payout_pct: number | null;
  details: Record<string, any> | null; signal: string; why: string | null; last_price: number; last_date: string;
  units: number; dividends: number; payments: { ex: string; amount: number }[] | null; buy_below_now: number | null;
  next_ex: string | null; next_ex_announced: boolean | null; check: string | null; review: boolean;
  days: number; price_pct: number; income_pct: number; total_pct: number; bench_pct: number | null; ahead_pct: number | null;
};
type Stay = {
  key: string; symbol: string; industry: string | null; kind: string; price_date: string; price: number; priority: number | null;
  left_date: string | null; left_why: string | null; last_price: number; last_date: string; dividends: number; check: string | null;
  total_pct: number; bench_pct: number | null;
};
type Group = { count: number; measured: number; median_total: number | null; median_bench: number | null; median_ahead: number | null; ahead_rate: number | null };
type Overview = {
  shortlist: Stay[]; compare: { shortlist: Group; others: Group };
  priority?: { style: string; text: string } | null;
  market?: { falling: boolean; text: string } | null;
  items: Item[]; date: string | null; picks: Pick[]; missing: string[];
  basket: { symbols: string[]; amount: number; months: number[];
    fill?: { month: number; stocks: { symbol: string; below: number; close: number; now: boolean }[]; trusts: string[] }[] } | null;
  stats: { count: number; measured: number; median_total: number | null; median_income: number | null;
    median_bench: number | null; ahead_rate: number | null; review: number; since: string | null };
};

const MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
const none = (v: unknown) => v === null || v === undefined;
const round1 = (v: number) => Math.round(v * 10) / 10 || 0; // no "-0.0%"
const gain = (v: number | null | undefined) => (none(v) ? "–" : `${round1(v!) > 0 ? "+" : ""}${round1(v!).toFixed(1)}%`);
const gainClass = (v: number | null | undefined) => (none(v) ? "" : pnlClass(round1(v!)));
const pct = (v: number | null | undefined, d = 1) => (none(v) ? "–" : `${num(v, d)}%`);
const times = (v: number | null | undefined) => (none(v) ? "–" : `${num(v, 1)}x`);
const day = (s: string | null) =>
  s ? new Date(`${s.slice(0, 10)}T00:00:00`).toLocaleDateString("en-IN", { day: "2-digit", month: "short", year: "2-digit" }) : "–";
const months = (m: number[] | null | undefined) => (m?.length ? m.map((x) => MONTHS[x - 1]).join(" ") : "–");
const nextEx = (d: string | null, announced: boolean | null) =>
  !d ? "–" : announced ? day(d) : `~${new Date(`${d}T00:00:00`).toLocaleDateString("en-IN", { month: "short", year: "2-digit" })}`;
const pill = (s: string) => (s === "ACCUMULATE" || s === "STRONG" ? "pill long" : s === "REJECT" ? "pill short" : "pill");
const wrap = { textAlign: "left", whiteSpace: "normal", maxWidth: 760 } as const;

const SIGNALS: Record<string, string> = {
  ACCUMULATE: "Accumulate", STRONG: "Strong, not near its low", "BUY ZONE": "Good value, wait for the price", NEAR: "Slightly too dear", WAIT: "Wait", CAUTION: "Caution", REJECT: "Rejected",
};

function Facts({ rows }: { rows: [string, string, string?][] }) {
  return (
    <div className="facts">
      {rows.map(([k, v, sub]) => <div key={k}><span>{k}</span>{v}{sub && <small>{sub}</small>}</div>)}
    </div>
  );
}

/** The price of each part, and when it was reached. */
function PlanParts({ p }: { p: Plan }) {
  return (
    <>
      <Facts rows={p.prices.map((x, k) => [`Part ${k + 1} of ${p.prices.length}`, `₹${num(x)}`,
        p.reached[k] ? `reached ${day(p.reached[k])}` : "or less"] as [string, string, string])} />
      {p.stopped && <div className="neg small">Plan stopped: {p.stopped}</div>}
    </>
  );
}

const beatsFd = (p: Pick) =>
  none(p.fd_growth_pct) ? "–" : none(p.fd_income_year) ? "no" : p.fd_income_year === 0 ? "now" : `year ${p.fd_income_year}`;

const nextPart = (p: Plan | null | undefined) => {
  if (!p) return "–";
  const k = p.reached.filter(Boolean).length;
  return p.stopped ? "stopped" : p.reached.includes(p.asof) ? `buy part ${k} now` : k < p.prices.length ? `part ${k + 1} at ₹${num(p.prices[k])}` : "all reached";
};

function PickDetails({ p }: { p: Pick }) {
  return (
    <div style={wrap}>
      {p.plan && <PlanParts p={p.plan} />}
      <Facts rows={[
        ["Fundamentals", num(p.f_fundamentals, 0), "of 100"], ["Against an FD", num(p.f_fd, 0), "income, of 100"],
        ["Valuation", num(p.f_valuation, 0), "of 100"], ["Market", num(p.f_market, 0), none(p.vs_nifty_6m) ? "of 100" : `${gain(p.vs_nifty_6m)} against Nifty, 6 months`],
        ["Price growth needed", pct(p.fd_price_growth_pct), "a year, to match an FD"], ["Score", num(p.score, 0), "60 or more to qualify"],
        ["Volume", times(p.volume_ratio), "of usual, last 10 days"], ["Delivered shares", times(p.delivered_ratio), "of usual"],
        ["52-week low", num(p.low_52w), "lowest close"], ["Buy below", num(p.buy_below), "good value up to here"],
        ["Safe dividend", none(p.dps_safe) ? "–" : `₹${num(p.dps_safe)}`, "a share, yearly"],
        ["Usual yield", pct(p.yield_median_5y_pct), "its 5-year median"],
        ["Dividend growth", gain(p.dps_cagr_5y_pct), "a year, over 5 years"],
        ["Years paid", num(p.years_paid, 0), "without a break"],
        ["Payout", pct(p.payout_3y_pct, 0), "of profit"],
        ["Cash cover", times(p.fcf_cover_3y), "free cash / dividends"],
        ["Return on capital", pct(p.return_5y_pct, 0)], ["Debt/equity", num(p.debt_equity)],
        ["P/E", num(p.pe, 1), none(p.pe_median_5y) ? undefined : `usually ${num(p.pe_median_5y, 1)}`],
      ]} />
      {p.fd_note && <div className="small">{p.fd_note}. An estimate; leaves out the share price.</div>}
      <div className="muted small">{p.name}{p.industry ? ` · ${p.industry}` : ""}</div>
    </div>
  );
}

function ItemDetails({ i }: { i: Item }) {
  const d = i.details || {};
  return (
    <div style={wrap}>
      {d.plan && <PlanParts p={d.plan} />}
      <Facts rows={[
        ["52-week low", num(d.low_52w), none(d.above_low_pct) ? undefined : `price was ${pct(d.above_low_pct, 0)} above`],
        ["Accumulate below", num(d.accumulate_below), "when recommended"],
        ["Buy below", num(i.buy_below), none(i.buy_below_now) ? undefined : `now ${num(i.buy_below_now)}`],
        ["Safe yield", pct(i.yield_pct), "when recommended"],
        ["Priority", num(d.priority, 0), "when recommended"], ["Score", num(i.score, 0)], ["Payout", pct(i.payout_pct, 0)],
        ["Return on capital", pct(d.return_5y_pct, 0)], ["P/E", num(d.pe, 1)],
        ["Price change", gain(i.price_pct)], ["Dividends", gain(i.income_pct), `₹${num(i.dividends)} a share`],
        ["Next ex-date", nextEx(i.next_ex, i.next_ex_announced)],
      ]} />
      <div className="muted small">
        Figures at the top are as sent on {fmtDT(i.sent_at)}, using the close of {day(i.price_date)}.
        {d.fd_note && <div>{d.fd_note}, as estimated then.</div>}
        {i.why && <div>Now: {i.why}</div>}
        {(i.payments || []).length > 0 && <div>Paid: {i.payments!.map((p) => `₹${num(p.amount)} (${day(p.ex)})`).join(", ")}</div>}
        {i.units !== 1 && <div>One share then is {num(i.units)} shares now, after a split or bonus.</div>}
        {i.check && <div className="neg">{i.check}</div>}
      </div>
    </div>
  );
}

/** Shortlist against the other picks, each measured against the Nifty over its own days. */
function Compare({ c }: { c: Overview["compare"] }) {
  const rows: [string, Group][] = [["Shortlist", c.shortlist], ["Other picks", c.others]];
  if (!rows.some(([, g]) => g.measured)) return null;
  return (
    <>
      <div className="table-wrap">
        <table>
          <thead><tr><th>Median since the start of each</th><th>Stocks</th><th>Total return</th><th>Nifty 50</th><th>Against Nifty</th><th>Ahead of Nifty</th></tr></thead>
          <tbody>
            {rows.map(([name, g]) => (
              <tr key={name}>
                <td><b>{name}</b></td><td>{g.measured}</td><td className={gainClass(g.median_total)}>{gain(g.median_total)}</td>
                <td className={gainClass(g.median_bench)}>{gain(g.median_bench)}</td>
                <td className={gainClass(g.median_ahead)}><b>{gain(g.median_ahead)}</b></td><td>{none(g.ahead_rate) ? "–" : `${Math.round(g.ahead_rate! * 100)}%`}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      <p className="muted small">Compare "Against Nifty": the groups start on different days. With few stocks, less than a year of results is mostly luck.</p>
    </>
  );
}

function Stays({ rows }: { rows: Stay[] }) {
  if (rows.length === 0) return <p className="muted small">No stock has been on the shortlist yet.</p>;
  return (
    <div className="table-wrap">
      <table>
        <thead><tr><th>Stock</th><th>Joined</th><th>Price then</th><th>Price now</th><th>Dividends</th><th>Total return</th><th>Nifty 50</th><th>Now</th></tr></thead>
        <tbody>
          {rows.map((r) => (
            <tr key={r.key}>
              <td><b>{r.symbol}</b><div className="muted small">{r.industry}</div></td>
              <td>{day(r.price_date)}</td><td>{num(r.price)}</td><td>{num(r.last_price)}</td>
              <td>{r.dividends ? `₹${num(r.dividends)}` : "–"}</td>
              <td className={gainClass(r.total_pct)}>{gain(r.total_pct)}{r.check && <div className="muted small" title={r.check}>check</div>}</td>
              <td className={gainClass(r.bench_pct)}>{gain(r.bench_pct)}</td>
              <td>{r.left_date ? <><span className="pill">left {day(r.left_date)}</span><div className="muted small" style={{ whiteSpace: "normal", minWidth: 160 }}>{r.left_why}</div></>
                : <span className={r.kind === "core" ? "pill long" : "pill"}>{r.kind}</span>}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

function Tracked({ data }: { data: Overview }) {
  const [group, setGroup] = useState("all");
  const [open, setOpen] = useState<string | null>(null);
  const s = data.stats;
  return (
    <>
      {s.count > 0 && (
        <div className="kpis">
          <div className="kpi"><div className="kpi-label">Recommended</div><div className="kpi-value">{s.count}</div><div className="kpi-sub">since {day(s.since)}</div></div>
          <div className="kpi"><div className="kpi-label">Median return</div><div className={`kpi-value ${gainClass(s.median_total)}`}>{gain(s.median_total)}</div><div className="kpi-sub">price and dividends</div></div>
          <div className="kpi"><div className="kpi-label">Nifty 50</div><div className={`kpi-value ${gainClass(s.median_bench)}`}>{gain(s.median_bench)}</div><div className="kpi-sub">over the same days</div></div>
          <div className="kpi"><div className="kpi-label">Ahead of Nifty</div><div className="kpi-value">{none(s.ahead_rate) ? "–" : `${Math.round(s.ahead_rate! * 100)}%`}</div><div className="kpi-sub">of {s.measured} measured</div></div>
          <div className="kpi"><div className="kpi-label">To review</div><div className={`kpi-value ${s.review ? "neg" : ""}`}>{s.review}</div><div className="kpi-sub">fail a check now</div></div>
        </div>
      )}
      <div className="card">
        <h3>Track record</h3>
        <Compare c={data.compare} />
        <div className="filters">
          <select aria-label="Which picks to show" value={group} onChange={(e) => setGroup(e.target.value)}>
            <option value="all">All picks sent ({data.items.length})</option>
            <option value="shortlist">Shortlist only ({data.shortlist.length})</option>
          </select>
        </div>
        {group === "shortlist" ? <Stays rows={data.shortlist} /> : data.items.length === 0 ? (
          <p className="muted small">Nothing sent yet. Each stock on the accumulate or strong list is saved here when the next Telegram message goes out.</p>
        ) : (
          <div className="table-wrap">
            <table>
              <thead><tr><th>Stock</th><th>Recommended</th><th>Price then</th><th>Price now</th><th>Dividends</th>
                <th>Total return</th><th>Nifty 50</th><th>Now</th><th>Next ex-date</th></tr></thead>
              <tbody>
                {data.items.map((i) => (
                  <Fragment key={i.key}>
                    <tr className="clickable" onClick={() => setOpen(open === i.key ? null : i.key)}>
                      <td><b>{i.symbol}</b>{i.review && <div className="neg small">review</div>}</td>
                      <td>{day(i.sent_at)}{(i.details?.shortlist || i.details?.list === "STRONG") && <div className="muted small">{i.details?.shortlist ? `shortlist, ${i.details.shortlist}` : "strong"}</div>}</td>
                      <td>{num(i.price)}</td>
                      <td>{num(i.last_price)}{data.date && i.last_date < data.date && <div className="muted small">{day(i.last_date)}</div>}</td>
                      <td>{i.dividends ? `₹${num(i.dividends)}` : "–"}</td>
                      <td className={gainClass(i.total_pct)}>{gain(i.total_pct)}{i.check && <div className="muted small">check</div>}</td>
                      <td className={gainClass(i.bench_pct)}>{gain(i.bench_pct)}</td>
                      <td><span className={i.review ? "pill short" : pill(i.signal)}>{i.signal}</span></td>
                      <td>{nextEx(i.next_ex, i.next_ex_announced)}</td>
                    </tr>
                    {open === i.key && <tr><td colSpan={9}><ItemDetails i={i} /></td></tr>}
                  </Fragment>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </div>
    </>
  );
}

function Shortlist({ picks, stays }: { picks: Pick[]; stays: Stay[] }) {
  const since = (s: string) => stays.find((x) => x.symbol === s && !x.left_date);
  const best = (k: string) => picks.filter((p) => p.shortlist === k).sort((a, b) => (b.priority ?? 0) - (a.priority ?? 0));
  const rows = [...best("core"), ...best("reserve")];
  const out = picks.filter((p) => p.shortlist_why && !p.shortlist);
  return (
    <div className="card">
      <h3>Shortlist</h3>
      <p className="muted small">The best of both buy lists: high priority, a long unbroken dividend record, a safe payout and a dividend that is not falling. Core = the best of its industry. Reserve = passes too, but from the same industry.</p>
      {rows.length === 0 ? <p className="muted small">None today.</p> : (
        <div className="table-wrap">
          <table>
            <thead><tr><th>Stock</th><th></th><th>Priority</th><th>Price</th><th>Plan</th><th>Safe yield</th><th>Payout</th><th>Pays in</th><th>Joined</th></tr></thead>
            <tbody>
              {rows.map((p) => (
                <tr key={p.symbol}>
                  <td><b>{p.symbol}</b><div className="muted small">{p.industry}</div></td>
                  <td><span className={p.shortlist === "core" ? "pill long" : "pill"}>{p.shortlist}</span></td>
                  <td><b>{num(p.priority, 0)}</b></td><td>{num(p.close)}</td><td>{nextPart(p.plan)}</td>
                  <td>{pct(p.yield_safe_pct)}</td><td>{pct(p.payout_3y_pct, 0)}</td><td>{months(p.months)}</td>
                  <td>{day(since(p.symbol)?.price_date ?? null)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
      {out.length > 0 && <p className="muted small">High priority but left out: {out.map((p) => `${p.symbol} (${p.shortlist_why})`).join(", ")}.</p>}
    </div>
  );
}

function Income({ b }: { b: NonNullable<Overview["basket"]> }) {
  const top = Math.max(...b.months, 1);
  const total = b.months.reduce((x, y) => x + y, 0);
  return (
    <div className="card">
      <h3>Income by month</h3>
      <p className="muted small">{inr(b.amount)} split equally over {b.symbols.length} planned stocks: about {inr(total)} a year before tax once every part is bought, if dividends hold. {b.symbols.join(", ")}.</p>
      <div style={{ display: "grid", gridTemplateColumns: "repeat(12, minmax(0, 1fr))", gap: 4, textAlign: "center" }}>
        {b.months.map((v, m) => (
          <div key={MONTHS[m]} className="small">
            <div style={{ height: 90, display: "flex", flexDirection: "column", justifyContent: "flex-end" }}>
              <span style={{ fontSize: ".7rem" }}>{v ? num(v, 0) : "–"}</span>
              <div style={{ height: Math.round((66 * v) / top), background: "var(--accent)", borderRadius: "4px 4px 0 0" }} />
            </div>
            <span className="muted" style={{ fontSize: ".7rem" }}>{MONTHS[m]}</span>
          </div>
        ))}
      </div>
      {(b.fill || []).length > 0 && (
        <div className="table-wrap" style={{ marginTop: 14 }}>
          <table>
            <thead><tr><th>Empty month</th><th>Stocks that would fill it</th><th>REITs / InvITs, not scored</th></tr></thead>
            <tbody>
              {b.fill!.map((f) => (
                <tr key={f.month}>
                  <td>{MONTHS[f.month - 1]}</td>
                  <td style={{ whiteSpace: "normal" }}>{f.stocks.map((x) => (x.now ? `${x.symbol} (on the list now)` : `${x.symbol} under ₹${num(x.below, 0)} (now ₹${num(x.close, 0)})`)).join(", ") || "–"}</td>
                  <td className="muted" style={{ whiteSpace: "normal" }}>{f.trusts.join(", ") || "–"}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </div>
  );
}

export default function Dividends() {
  const [data, setData] = useState<Overview | null>(null);
  const [view, setView] = useState("ACCUMULATE");
  const [open, setOpen] = useState<string | null>(null);
  const [err, setErr] = useState("");
  useEffect(() => { api<Overview>("/dividends").then(setData).catch((e) => setErr(e.message)); }, []);

  const picks = (data?.picks ?? []).filter((p) => p.signal === view);
  return (
    <div className="page">
      <p className="muted small">Accumulate = passes every check, good value against its own 5 years, and within 10% of its 52-week low. Strong = the same, not near its low, but with a high priority. Priority says which to buy first, the plan says when: 3 parts, each at its own price. Click a stock to see both.{data?.priority && ` Priority = ${data.priority.text} (style: ${data.priority.style}).`} Each one sent on Telegram is tracked here. A rule-based screen, not investment advice.</p>
      {err && <div className="error">{err}</div>}
      {data?.market && <div className={data.market.falling ? "error" : "ok"}>{data.market.text}</div>}
      {data && data.picks.length > 0 && <Shortlist picks={data.picks} stays={data.shortlist} />}
      <Accumulation />
      {data && <Tracked data={data} />}
      {data && (
        <div className="card">
          <h3>Today's list{data.date ? `, prices of ${day(data.date)}` : ""}</h3>
          {data.picks.length === 0 ? <p className="muted small">No list yet. It appears after the pipeline's next dividend step.</p> : (
            <>
              <div className="filters">
                <select aria-label="Which stocks to show" value={view} onChange={(e) => setView(e.target.value)}>
                  {Object.entries(SIGNALS).map(([k, v]) => <option key={k} value={k}>{v} ({data.picks.filter((p) => p.signal === k).length})</option>)}
                </select>
              </div>
              <div className="table-wrap">
                <table>
                  <thead><tr><th>Stock</th><th>Priority</th><th>Price</th><th>Under 52w high</th><th>Accumulate below</th><th>Plan</th><th>Safe yield</th><th>Beats FD</th><th>Payout</th>
                    <th>Pays in</th><th>Next ex-date</th></tr></thead>
                  <tbody>
                    {picks.map((p) => (
                      <Fragment key={p.symbol}>
                        <tr className="clickable" onClick={() => setOpen(open === p.symbol ? null : p.symbol)}>
                          <td><b>{p.symbol}</b><div className="muted small" style={{ whiteSpace: "normal", minWidth: 160 }}>{p.why}</div></td>
                          <td><b>{num(p.priority, 0)}</b></td><td>{num(p.close)}</td><td>{pct(p.below_high_pct, 0)}</td><td>{num(p.accumulate_below)}</td><td>{nextPart(p.plan)}</td>
                          <td>{pct(p.yield_safe_pct)}</td><td>{beatsFd(p)}</td><td>{pct(p.payout_3y_pct, 0)}</td>
                          <td>{months(p.months)}</td><td>{nextEx(p.next_ex, p.next_ex_announced)}</td>
                        </tr>
                        {open === p.symbol && <tr><td colSpan={11}><PickDetails p={p} /></td></tr>}
                      </Fragment>
                    ))}
                  </tbody>
                </table>
              </div>
              {picks.length === 0 && <p className="muted small">Nothing here today.</p>}
              {data.missing.length > 0 && <p className="muted small">Not scored, no data: {data.missing.join(", ")}.</p>}
            </>
          )}
        </div>
      )}
      {data?.basket && data.basket.months.length === 12 && <Income b={data.basket} />}
    </div>
  );
}
