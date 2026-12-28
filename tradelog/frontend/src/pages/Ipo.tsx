import { Fragment, useEffect, useState } from "react";
import { api, fmtDT, inr, num, pnlClass } from "../api";

type Item = {
  key: string; sent_at: string | null; verdict: string; final_figures: boolean; notes: string[] | null; name: string;
  type: string | null; issue_price: number | null; min_shares: number | null; min_amount: number | null;
  open_date: string | null; close_date: string; gmp_pct: number | null; gmp_rs: number | null; qib: number | null;
  nii: number | null; retail: number | null; total_sub: number | null; qib_signal: string | null;
  quality: string | null; quality_passed: number | null; quality_known: number | null;
  details: Record<string, any> | null; listing_date: string | null; symbol: string | null; exchange: string | null;
  listing_price: number | null; listing_gain_pct: number | null; day_close: number | null;
  day_close_gain_pct: number | null; min_gain: number | null; result_source: string | null;
  result_check: string | null; status: "LISTED" | "WAITING" | "NOT_FOUND";
};
type Stat = {
  name: string; count: number; listed: number; up_rate: number | null; median_gain: number | null;
  worst_gain: number | null; gmp_miss: number | null; gmp_bias: number | null; past_n: number | null;
  past_up_rate: number | null; past_median: number | null;
};
type Overview = { open: { updated: string | null; items: Item[] }; items: Item[]; overall: Stat; by_verdict: Stat[]; by_type: Stat[]; by_qib: Stat[] };

const none = (v: unknown) => v === null || v === undefined;
const rate = (v: number | null) => (none(v) ? "–" : `${Math.round(v! * 100)}%`);
const round1 = (v: number) => Math.round(v * 10) / 10 || 0; // no "-0.0%"
const gain = (v: number | null | undefined) => (none(v) ? "–" : `${round1(v!) > 0 ? "+" : ""}${round1(v!).toFixed(1)}%`);
const gainClass = (v: number | null) => (v === null ? "" : pnlClass(round1(v)));
const pct = (v: number | null | undefined) => (none(v) ? "–" : `${num(v, 1)}%`);
const times = (v: number | null) => (none(v) ? "–" : `${num(v, 1)}x`);
const day = (s: string | null) =>
  s ? new Date(`${s.slice(0, 10)}T00:00:00`).toLocaleDateString("en-IN", { day: "2-digit", month: "short", year: "2-digit" }) : "–";
const kind = (t: string | null) => (t === "SME" ? "SME" : "Mainboard");
const growth = (a?: number | null, b?: number | null) => (none(a) || !b || b <= 0 ? null : 100 * (a! / b - 1));
const pill = (v: string) => (v === "APPLY" ? "pill long" : v === "SKIP" ? "pill short" : "pill");

const VIEWS: Record<string, { label: string; show: (i: Item) => boolean }> = {
  recommended: { label: "Recommended (apply, consider)", show: (i) => i.verdict === "APPLY" || i.verdict === "CONSIDER" },
  skipped: { label: "Skipped", show: (i) => i.verdict === "SKIP" || i.verdict === "WAIT" },
  waiting: { label: "Waiting to list", show: (i) => i.status !== "LISTED" },
  all: { label: "All", show: () => true },
};

function Quality({ title, rows, past }: { title: string; rows: Stat[]; past?: boolean }) {
  if (!rows.length) return null;
  return (
    <div className="card">
      <h3>{title}</h3>
      <div className="table-wrap">
        <table>
          <thead><tr><th>Group</th><th>Listed</th><th>Above issue price</th>{past && <th>Past listings</th>}
            <th>Median gain</th>{past && <th>Past median</th>}<th>Worst</th><th>GMP off by</th></tr></thead>
          <tbody>
            {rows.map((s) => (
              <tr key={s.name}>
                <td>{s.name}</td><td>{s.listed} of {s.count}</td><td>{rate(s.up_rate)}</td>
                {past && <td className="muted">{none(s.past_n) ? "–" : `${rate(s.past_up_rate)} of ${s.past_n}`}</td>}
                <td className={gainClass(s.median_gain)}>{gain(s.median_gain)}</td>
                {past && <td className="muted">{gain(s.past_median)}</td>}
                <td className={gainClass(s.worst_gain)}>{gain(s.worst_gain)}</td>
                <td>{none(s.gmp_miss) ? "–" : `${num(s.gmp_miss, 1)} pts`}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </div>
  );
}

function Details({ i }: { i: Item }) {
  const d = i.details || {};
  const facts: [string, string, string?][] = [
    ["GMP", none(i.gmp_rs) ? "–" : `₹${num(i.gmp_rs)}`, pct(i.gmp_pct)],
    ["NII", times(i.nii)], ["Retail", times(i.retail)], ["Total", times(i.total_sub)],
    ["ROE", pct(d.roe)], ["ROCE", pct(d.roce)], ["Debt/equity", num(d.debt_equity)],
    ["Revenue growth", gain(growth(d.revenue, d.revenue_prev))], ["Profit growth", gain(growth(d.profit, d.profit_prev))],
    ["P/E", num(d.pe_post, 1)], ["OFS", pct(d.ofs_pct)], ["Anchor", none(d.anchor_cr) ? "–" : `₹${num(d.anchor_cr)} Cr`],
    ["Smallest application", inr(i.min_amount), i.min_shares ? `${num(i.min_shares, 0)} shares` : undefined],
    ["Open to close", `${day(i.open_date)} – ${day(i.close_date)}`],
    ["Price source", i.result_source ?? "–", [i.exchange, i.symbol].filter(Boolean).join(": ") || undefined],
  ];
  return (
    <div style={{ textAlign: "left", whiteSpace: "normal", maxWidth: 760 }}>
      <div className="facts">
        {facts.map(([k, v, sub]) => <div key={k}><span>{k}</span>{v}{sub && <small>{sub}</small>}</div>)}
      </div>
      <div className="muted small">
        {i.sent_at && <>Figures are as sent on {fmtDT(i.sent_at)}{i.final_figures ? "." : ", from before the 14:15 refresh."}</>}
        {(i.notes || []).map((n) => <div key={n}>{n}</div>)}
        {i.result_check && <div className="neg">{i.result_check}</div>}
      </div>
    </div>
  );
}

function OpenNow({ updated, items }: Overview["open"]) {
  const [open, setOpen] = useState<string | null>(null);
  return (
    <div className="card">
      <h3>Open now</h3>
      <p className="muted small">Verdicts so far{updated ? `, updated ${fmtDT(updated)}` : ""}. They can change until about 14:15 on the closing day, when institutional (QIB) bids are in and the Telegram message goes out.</p>
      {items.length === 0 ? <p className="muted small">No open or upcoming IPOs in the latest pipeline run.</p> : (
        <div className="table-wrap">
          <table>
            <thead><tr><th>IPO</th><th>Verdict so far</th><th>Open to close</th><th>GMP</th><th>QIB so far</th><th>Total</th>
              <th>Fundamentals</th><th>Price</th><th>Smallest application</th></tr></thead>
            <tbody>
              {items.map((i) => (
                <Fragment key={i.key}>
                  <tr className="clickable" onClick={() => setOpen(open === i.key ? null : i.key)}>
                    <td><b>{i.name}</b><div className="muted small">{kind(i.type)}</div></td>
                    <td><span className={pill(i.verdict)}>{i.verdict}</span></td>
                    <td>{day(i.open_date)} – {day(i.close_date)}</td>
                    <td>{pct(i.gmp_pct)}</td><td>{times(i.qib)}</td><td>{times(i.total_sub)}</td>
                    <td>{i.quality ?? "–"}{i.quality_known ? <div className="muted small">{i.quality_passed}/{i.quality_known}</div> : null}</td>
                    <td>{num(i.issue_price)}</td><td>{inr(i.min_amount)}</td>
                  </tr>
                  {open === i.key && <tr><td colSpan={9}><Details i={i} /></td></tr>}
                </Fragment>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </div>
  );
}

export default function Ipo() {
  const [data, setData] = useState<Overview | null>(null);
  const [view, setView] = useState("recommended");
  const [open, setOpen] = useState<string | null>(null);
  const [err, setErr] = useState("");
  useEffect(() => { api<Overview>("/ipo/recommendations").then(setData).catch((e) => setErr(e.message)); }, []);

  const o = data?.overall;
  const items = (data?.items ?? []).filter(VIEWS[view].show);
  return (
    <div className="page">
      <p className="muted small">IPOs you can still apply for, then the track record: those sent on Telegram on their last day, with the figures at that moment and how they listed. Gain is listing price against issue price; ₹ gain assumes you were allotted the smallest application.</p>
      {err && <div className="error">{err}</div>}
      {data && <OpenNow {...data.open} />}
      {o && (
        <div className="kpis">
          <div className="kpi"><div className="kpi-label">Recommended</div><div className="kpi-value">{o.count}</div><div className="kpi-sub">{o.listed} listed</div></div>
          <div className="kpi"><div className="kpi-label">Above issue price</div><div className="kpi-value">{rate(o.up_rate)}</div><div className="kpi-sub">of those listed</div></div>
          <div className="kpi"><div className="kpi-label">Median gain</div><div className={`kpi-value ${gainClass(o.median_gain)}`}>{gain(o.median_gain)}</div><div className="kpi-sub">worst {gain(o.worst_gain)}</div></div>
          <div className="kpi"><div className="kpi-label">GMP off by</div><div className="kpi-value">{none(o.gmp_miss) ? "–" : `${num(o.gmp_miss, 1)} pts`}</div>
            <div className="kpi-sub">{none(o.gmp_bias) ? "average" : `listings ${num(Math.abs(o.gmp_bias!), 1)} pts ${o.gmp_bias! < 0 ? "below" : "above"} GMP`}</div></div>
        </div>
      )}

      <div className="card">
        <h3>Sent on Telegram</h3>
        <div className="filters">
          <select aria-label="Which IPOs to show" value={view} onChange={(e) => setView(e.target.value)}>
            {Object.entries(VIEWS).map(([k, v]) => <option key={k} value={k}>{v.label}</option>)}
          </select>
        </div>
        <div className="table-wrap">
          <table>
            <thead><tr><th>IPO</th><th>Recommended</th><th>Verdict</th><th>GMP</th><th>QIB</th><th>Fundamentals</th>
              <th>Issue price</th><th>Listing price</th><th>Gain</th><th>₹ gain</th><th>Day 1 close</th></tr></thead>
            <tbody>
              {items.map((i) => (
                <Fragment key={i.key}>
                  <tr className="clickable" onClick={() => setOpen(open === i.key ? null : i.key)}>
                    <td><b>{i.name}</b><div className="muted small">{kind(i.type)}{i.symbol ? ` · ${i.symbol}` : ""}</div></td>
                    <td>{day(i.sent_at)}</td>
                    <td><span className={pill(i.verdict)}>{i.verdict}</span></td>
                    <td>{pct(i.gmp_pct)}</td>
                    <td>{times(i.qib)}<div className="muted small">{i.qib_signal}</div></td>
                    <td>{i.quality ?? "–"}{i.quality_known ? <div className="muted small">{i.quality_passed}/{i.quality_known}</div> : null}</td>
                    <td>{num(i.issue_price)}</td>
                    <td>{i.status === "LISTED" ? num(i.listing_price) : <span className="muted">{i.status === "WAITING" ? "waiting" : "not found"}</span>}
                      <div className="muted small">{i.status === "WAITING" && i.listing_date ? "due " : ""}{i.listing_date ? day(i.listing_date) : ""}{i.result_check ? " · check" : ""}</div></td>
                    <td className={gainClass(i.listing_gain_pct)}>{gain(i.listing_gain_pct)}</td>
                    <td className={pnlClass(i.min_gain)}>{inr(i.min_gain)}</td>
                    <td>{num(i.day_close)}<div className={`small ${gainClass(i.day_close_gain_pct)}`}>{none(i.day_close) ? "" : gain(i.day_close_gain_pct)}</div></td>
                  </tr>
                  {open === i.key && <tr><td colSpan={11}><Details i={i} /></td></tr>}
                </Fragment>
              ))}
            </tbody>
          </table>
        </div>
        {data && items.length === 0 && <p className="muted small">{data.items.length ? "Nothing here." : "No IPO has been sent yet. The first ones appear after the next last-day Telegram message."}</p>}
      </div>

      {data && <Quality title="By verdict" rows={data.by_verdict} past />}
      {data && <Quality title="By institutional demand (all verdicts)" rows={data.by_qib} past />}
      {data && <Quality title="Recommended, by board" rows={data.by_type} />}
      {data && data.items.length > 0 && <p className="muted small">Past listings are this year's IPOs put through the same rule afterwards. They used final figures, so expect live results to be weaker. A few IPOs are too few to judge by.</p>}
    </div>
  );
}
