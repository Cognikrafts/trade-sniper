import { useEffect, useState } from "react";
import { api, fmtDT, inr, num, pnlClass } from "../api";

type Holding = {
  symbol: string; industry: string | null; units: number; cost: number; value: number | null; avg_cost: number; price: number | null;
  dividends: number; received_pct: number; year_income: number | null; yield_on_cost_pct: number | null; first_day: string;
  next_ex: string | null; next_ex_announced: boolean; share_pct: number; target_pct: number | null; why: string | null; check: string | null;
};
type Payment = { symbol: string; ex: string; amount: number };
type Buy = {
  id: number; day: string; pot: string; symbol: string; qty: number; limit_price: number; status: string; filled_qty: number;
  avg_price: number | null; reason: string | null;
};
type Entry = { day: string; what: string; amount: number; left: number; symbol?: string; qty?: number; price?: number; from?: string; charges?: number };
type Money = {
  added: number; spent: number; charges: number; left: number; reserved: number; entries: Entry[];
  months: { month: string; added: number; spent: number; charges: number; left: number }[];
};
type Data = {
  live: boolean; enabled: boolean; paused: boolean; daily_amount: number; monthly_budget: number; added_month: number; waiting: number; days_left: number; until: string; pot: number; dip_fund: number;
  blocked: string | null; invested: number; charges: number; dividends: number; received_pct: number | null; year_income: number | null;
  yield_on_cost_pct: number | null; value: number | null; holdings: Holding[]; payments: Payment[];
  money: Money; next: { symbol: string; target_pct: number }[]; orders: Buy[];
};

const fmt = (s: string, o: Intl.DateTimeFormatOptions) => new Date(`${s}T00:00:00`).toLocaleDateString("en-IN", o);
const day = (s: string) => fmt(s, { day: "2-digit", month: "short", year: "2-digit" });
const pct = (v: number | null) => (v === null ? "–" : `${num(v, 1)}%`);
const result = (o: Buy) =>
  o.status === "FILLED" ? `bought ${o.filled_qty} at ₹${num(o.avg_price)}`
    : ["NEW", "OPEN", "UNCLEAR"].includes(o.status) ? "waiting for the result" : `not bought: ${o.reason ?? o.status.toLowerCase()}`;

/** Payments grouped by month of the ex-date, latest first. */
function byMonth(payments: Payment[]) {
  const months = new Map<string, Payment[]>();
  for (const p of payments) months.set(p.ex.slice(0, 7), [...(months.get(p.ex.slice(0, 7)) ?? []), p]);
  return [...months.entries()];
}

type Cash = { free: number | null; at: string | null; current: boolean; why: string | null; short: number };
type Funds = { free: number; counted: number; can_add: number };

/** Adds free Kite cash for the buyer. The server checks the amount against Kite again. */
function AddMoney({ done }: { done: () => void }) {
  const [funds, setFunds] = useState<Funds | null>(null);
  const [amount, setAmount] = useState("");
  const [busy, setBusy] = useState(false);
  const [msg, setMsg] = useState("");
  const [err, setErr] = useState("");
  const check = () => api<Funds>("/dividends/funds").then(setFunds);
  const run = async (what: () => Promise<unknown>) => {
    setBusy(true); setErr("");
    try { await what(); } catch (e: any) { setErr(e.message); } finally { setBusy(false); }
  };
  const value = Number(amount);
  const valid = Number.isInteger(value) && value !== 0 && amount.trim() !== "";
  const add = () => run(async () => {
    setMsg("");
    const r = await api<{ message: string }>("/dividends/money", { method: "POST", body: JSON.stringify({ amount: value }) });
    setMsg(r.message); setAmount(""); done(); await check();
  });
  if (!funds) return <><button disabled={busy} onClick={() => run(check)}>Add money</button>{err && <div className="error">{err}</div>}</>;
  return (
    <form onSubmit={(e) => { e.preventDefault(); if (valid && !busy) add(); }}>
      <div className="row gap wrap">
        <input type="number" step={1} max={funds.can_add} inputMode="numeric" style={{ width: 160 }} aria-label="Amount in rupees" placeholder="Amount in ₹"
          value={amount} onChange={(e) => setAmount(e.target.value)} />
        <button className="primary" type="submit" disabled={!valid || busy || value > funds.can_add}>{busy ? "Checking…" : value < 0 ? "Take out" : "Add money"}</button>
        <span className="muted small">
          Up to {inr(funds.can_add)} can be added; {inr(funds.free)} is free in Kite.
          {" "}A minus amount takes money out again.
        </span>
      </div>
      {msg && <p className="small" style={{ whiteSpace: "pre-line" }}>{msg}</p>}
      {err && <div className="error">{err}</div>}
    </form>
  );
}

/** Free cash in Kite: read from Kite each time the tab opens, otherwise the last known amount. */
function KiteCash({ c }: { c: Cash | null }) {
  if (!c) return null;
  return (
    <>
      <p>
        Free in Kite: <b>{c.free === null ? "not known yet" : inr(c.free)}</b>{" "}
        <span className="muted small">{c.current ? "just now" : `${c.at ? `on ${fmtDT(c.at)}. ` : ""}Connect Kite to update it.`}</span>
      </p>
      {c.short > 0 && <div className="error">{inr(c.short)} of the money you added here is missing in Kite: returned to your bank, or used by another trade. Add {inr(c.short)} in Kite to go on as planned. It is already counted, so don't add it here again.</div>}
    </>
  );
}

/** Money in and out, like a bank passbook. */
function MoneyHistory({ m }: { m: Money }) {
  if (!m.entries.length) return null;
  return (
    <details>
      <summary className="small">Money history</summary>
      <div className="table-wrap">
        <table>
          <thead><tr><th>Month</th><th>Added</th><th>Spent</th><th>Charges</th><th>Left at the end</th></tr></thead>
          <tbody>
            {m.months.map((x) => (
              <tr key={x.month}>
                <td>{fmt(`${x.month}-01`, { month: "short", year: "numeric" })}</td><td>{inr(x.added)}</td><td>{inr(x.spent)}</td>
                <td>{inr(x.charges)}</td><td><b>{inr(x.left)}</b></td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      <div className="table-wrap">
        <table>
          <thead><tr><th>Day</th><th style={{ textAlign: "left" }}>What</th><th>Money</th><th>Left</th></tr></thead>
          <tbody>
            {m.entries.map((e, i) => (
              <tr key={i}>
                <td>{day(e.day)}</td>
                <td style={{ textAlign: "left" }}>
                  {e.what === "bought" ? <>Bought {num(e.qty)} <b>{e.symbol}</b> at ₹{num(e.price)}{e.from === "dip" && " from the dip fund"}</> : e.what === "added" ? "Money added" : "Money taken out"}
                </td>
                <td className={e.amount > 0 ? "pos" : ""}>{e.amount > 0 ? "+" : ""}{inr(e.amount)}</td><td>{inr(e.left)}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      <p className="muted small">Purchases include their charges. Left = waiting money + pot + dip fund.{m.entries.length >= 200 && " The latest 200 entries are shown."}</p>
    </details>
  );
}

/** The dividend buyer's real purchases: what they cost, what they paid and their yield. Practice orders are never shown here. */
export default function Accumulation() {
  const [d, setD] = useState<Data | null>(null);
  const [cash, setCash] = useState<Cash | null>(null);
  const [err, setErr] = useState("");
  const load = () => {
    api<Data>("/dividends/accumulation").then(setD).catch((e) => setErr(e.message));
    api<Cash>("/dividends/cash").then(setCash).catch(() => setCash(null));
  };
  useEffect(load, []);
  if (err) return <div className="error">Dividend buyer: {err}</div>;
  if (!d || (!d.enabled && !d.holdings.length)) return null;
  const gain = d.value === null ? null : d.value + d.dividends - d.invested - d.charges;
  return (
    <div className="card">
      <h3>My dividend purchases{d.paused && <> <span className="pill short">buying paused</span></>}</h3>
      {!d.live && (
        <p className="muted small">
          {d.holdings.length ? "Real buying is switched off; what you already own is still followed." : "No real purchases yet. They appear here once real orders are switched on."}
          {d.enabled && " The buyer is in practice mode; its results come on Telegram only."}
        </p>
      )}
      <KiteCash c={cash} />
      {d.live && (
        <>
          <div className="facts">
            <div><span>Pot</span>{inr(d.pot)}<small>for the next purchase</small></div>
            <div><span>Daily amount</span><b>{inr(d.daily_amount)}</b>
              <small>{d.waiting >= 1 ? `${inr(d.waiting)} waiting, ${d.days_left} trading day${d.days_left === 1 ? "" : "s"} to ${day(d.until)}` : "no money waiting"}</small></div>
            <div><span>Dip fund</span>{inr(d.dip_fund)}<small>for part 2 and 3 prices</small></div>
          </div>
          <p>
            Added <b>{inr(d.money.added)}</b> − spent <b>{inr(d.money.spent + d.money.charges)}</b> = left <b>{inr(d.money.left)}</b>
            {d.money.reserved > 0 && <span className="muted small"> ({inr(d.money.reserved)} of it held by today's order)</span>}
            <span className="muted small"> · added this month: {inr(d.added_month)} of your {inr(d.monthly_budget)} plan</span>
          </p>
          <AddMoney done={load} />
        </>
      )}
      {d.live && d.blocked && <div className="error">No buying today: {d.blocked}</div>}
      {d.holdings.length > 0 && (
        <>
          <div className="facts">
            <div><span>Invested</span>{inr(d.invested)}<small>+ {inr(d.charges)} charges</small></div>
            <div><span>Worth now</span>{inr(d.value)}</div>
            <div><span>Dividends so far</span>{inr(d.dividends)}<small>{pct(d.received_pct)} of what you paid, before tax</small></div>
            <div><span>Yearly yield on my price</span><b>{pct(d.yield_on_cost_pct)}</b><small>{d.year_income === null ? "not known for every stock" : `about ${inr(d.year_income)} in a normal year`}</small></div>
            <div><span>Total gain</span><b className={pnlClass(gain)}>{inr(gain)}</b><small>price + dividends − charges</small></div>
          </div>
          <div className="table-wrap">
            <table>
              <thead><tr><th>Stock</th><th>Shares</th><th>Average</th><th>Price</th><th>Invested</th><th>Worth</th><th>Dividends</th><th>Yield on my price</th><th>Next ex-date</th><th>Share / planned</th></tr></thead>
              <tbody>
                {d.holdings.map((h) => (
                  <tr key={h.symbol}>
                    <td><b>{h.symbol}</b><div className="muted small">since {day(h.first_day)}</div>{h.check && <div className="muted small">{h.check}</div>}</td>
                    <td>{num(h.units)}</td><td>{num(h.avg_cost)}</td><td>{num(h.price)}</td><td>{inr(h.cost)}</td>
                    <td className={h.value === null ? "" : pnlClass(h.value - h.cost)}>{inr(h.value)}</td>
                    <td>{inr(h.dividends)}<div className="muted small">{pct(h.received_pct)}</div></td>
                    <td><b>{pct(h.yield_on_cost_pct)}</b><div className="muted small">{h.year_income === null ? "" : `${inr(h.year_income)} a year`}</div></td>
                    <td>{h.next_ex ? day(h.next_ex) : "–"}{h.next_ex && !h.next_ex_announced && <div className="muted small">expected</div>}</td>
                    <td>{num(h.share_pct, 0)}% / {h.target_pct === null ? <span className="muted" title={h.why ?? ""}>not buying</span> : `${num(h.target_pct, 0)}%`}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </>
      )}
      {d.payments.length > 0 && (
        <details open>
          <summary className="small">Dividends by month</summary>
          <div className="table-wrap">
            <table>
              <thead><tr><th>Month</th><th>From</th><th>Amount</th></tr></thead>
              <tbody>
                {byMonth(d.payments).map(([m, rows]) => (
                  <tr key={m}>
                    <td>{fmt(`${m}-01`, { month: "short", year: "numeric" })}</td>
                    <td>{rows.map((p) => `${p.symbol} ${inr(p.amount)}`).join(", ")}</td>
                    <td><b>{inr(rows.reduce((s, p) => s + p.amount, 0))}</b></td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          <p className="muted small">By ex-date and before tax. The money reaches your bank some weeks later.</p>
        </details>
      )}
      {d.live && (
        <p className="muted small">
          {d.next.length === 0 && d.holdings.length === 0 && "Nothing bought yet."}
          {d.next.length > 0 && ` Planned, not owned yet: ${d.next.map((n) => `${n.symbol} ${num(n.target_pct, 0)}%`).join(", ")}.`}
        </p>
      )}
      <MoneyHistory m={d.money} />
      {d.orders.length > 0 && (
        <details>
          <summary className="small">Last orders ({d.orders.length})</summary>
          <div className="table-wrap">
            <table>
              <thead><tr><th>Day</th><th>Stock</th><th>Order</th><th>Money from</th><th>Result</th></tr></thead>
              <tbody>
                {d.orders.map((o) => (
                  <tr key={o.id}>
                    <td>{day(o.day)}</td><td><b>{o.symbol}</b></td><td>{o.qty} at ₹{num(o.limit_price)} or less</td>
                    <td>{o.pot === "dip" ? "dip fund" : "pot"}</td><td>{result(o)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </details>
      )}
    </div>
  );
}
