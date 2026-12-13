import { Fragment, useEffect, useState } from "react";
import { api, fmtDT, inr, num, pnlClass, qs } from "../api";

type Plan = {
  plan_id: string; strategy: string; kind: string; source: string; list: string; symbol: string; name: string | null;
  status: string; status_reason: string | null; order_type: string; entry: number; max_buy: number | null; sl: number;
  t1: number; t2: number; qty: number; qty_t1: number; after_t1: string; p_t1: number | null; regime: string | null;
  entry_price: number | null; entry_time: string | null; open_qty: number; current_sl: number | null;
  exit_time: string | null; exit_reason: string | null; first_hit: string | null; sessions_held: number;
  last_ltp: number | null; realised: number | null; unrealised: number | null; R_net: number | null;
  shadow_R: Record<string, number | null>; run_date: string;
};
type Stat = {
  name: string; plans: number; filled: number; t1_rate: number | null; pred_t1: number | null; win_rate: number | null;
  avg_R: number | null; days_t1: number | null; pred_days_t1: number | null; pnl: number;
  shadow: Record<string, number | null>;
};

const pct = (v: number | null | undefined) => (v === null || v === undefined ? "–" : `${Math.round(v * 100)}%`);
const r = (v: number | null | undefined) => (v === null || v === undefined ? "–" : `${v > 0 ? "+" : ""}${v.toFixed(2)}R`);

function StatTable({ title, rows, shadow }: { title: string; rows: Stat[]; shadow?: boolean }) {
  if (!rows.length) return null;
  return (
    <div className="card">
      <h3>{title}</h3>
      <div className="table-wrap">
        <table>
          <thead><tr><th>Name</th><th>Trades</th><th>T1 hit</th><th>Predicted</th><th>Win</th><th>Avg R</th>
            <th>Sessions to T1</th><th>P&L</th>{shadow && <><th>breakeven</th><th>t1</th><th>trail</th></>}</tr></thead>
          <tbody>
            {rows.map((s) => (
              <tr key={s.name}>
                <td>{s.name}</td><td>{s.filled}{s.plans > s.filled ? ` (+${s.plans - s.filled} unfilled)` : ""}</td>
                <td>{pct(s.t1_rate)}</td><td>{pct(s.pred_t1)}</td><td>{pct(s.win_rate)}</td>
                <td className={pnlClass(s.avg_R)}>{r(s.avg_R)}</td>
                <td>{num(s.days_t1, 1)}{s.pred_days_t1 !== null ? ` (pred ${num(s.pred_days_t1, 1)})` : ""}</td>
                <td className={pnlClass(s.pnl)}>{inr(s.pnl)}</td>
                {shadow && ["breakeven", "t1", "trail"].map((m) => <td key={m}>{r(s.shadow[m])}</td>)}
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </div>
  );
}

export default function Paper() {
  const [view, setView] = useState("active");
  const [plans, setPlans] = useState<Plan[]>([]);
  const [sum, setSum] = useState<any>(null);
  const [ext, setExt] = useState<any[]>([]);
  const [open, setOpen] = useState<string | null>(null);
  const [events, setEvents] = useState<any[]>([]);
  const [err, setErr] = useState("");

  useEffect(() => {
    api("/paper/summary").then(setSum).catch((e) => setErr(e.message));
    api("/paper/external").then(setExt).catch(() => {});
  }, []);
  useEffect(() => {
    api<Plan[]>(`/paper/plans${qs({ status: view === "all" ? "" : view })}`).then(setPlans).catch((e) => setErr(e.message));
  }, [view]);
  useEffect(() => {
    if (open) api(`/paper/plans/${encodeURIComponent(open)}/events`).then(setEvents).catch(() => setEvents([]));
  }, [open]);

  const o = sum?.overall;
  return (
    <div className="page">
      <p className="muted small">Paper trades in OpenAlgo's sandbox: watchlist plans load automatically; external calls trade only after you approve them on Telegram. P&amp;L includes slippage and charges.</p>
      {err && <div className="error">{err}</div>}
      {o && (
        <div className="kpis">
          <div className="kpi"><div className="kpi-label">Finished trades</div><div className="kpi-value">{o.filled}</div><div className="kpi-sub">{o.unfilled} not filled</div></div>
          <div className="kpi"><div className="kpi-label">T1 hit</div><div className="kpi-value">{pct(o.t1_rate)}</div><div className="kpi-sub">predicted {pct(o.pred_t1)}</div></div>
          <div className="kpi"><div className="kpi-label">Avg R (net)</div><div className={`kpi-value ${pnlClass(o.avg_R)}`}>{r(o.avg_R)}</div><div className="kpi-sub">win {pct(o.win_rate)}</div></div>
          <div className="kpi"><div className="kpi-label">P&amp;L</div><div className={`kpi-value ${pnlClass(o.pnl)}`}>{inr(o.pnl)}</div><div className="kpi-sub">open {sum.counts.OPEN + sum.counts.T1_DONE} · waiting {sum.counts.PENDING}</div></div>
        </div>
      )}
      {sum && <StatTable title="By strategy (after-T1 rule columns: same trades replayed with each rule)" rows={sum.by_strategy} shadow />}
      {sum && <StatTable title="By market regime" rows={sum.by_regime} />}
      {sum && <StatTable title="Watchlist vs external" rows={sum.by_source} />}

      <div className="card">
        <div className="filters">
          <select value={view} onChange={(e) => setView(e.target.value)}>
            <option value="active">Active (waiting, open, awaiting approval)</option>
            <option value="CLOSED">Closed</option>
            <option value="EXPIRED">Expired</option>
            <option value="CANCELLED">Cancelled</option>
            <option value="all">All</option>
          </select>
        </div>
        <div className="table-wrap">
          <table>
            <thead><tr><th>Symbol</th><th>Strategy</th><th>Status</th><th>Entry</th><th>SL / stop</th><th>T1</th><th>T2</th>
              <th>Qty</th><th>P(T1)</th><th>Filled</th><th>LTP</th><th>P&L</th><th>R</th></tr></thead>
            <tbody>
              {plans.map((p) => (
                <Fragment key={p.plan_id}>
                  <tr onClick={() => setOpen(open === p.plan_id ? null : p.plan_id)} style={{ cursor: "pointer" }}>
                    <td><b>{p.symbol}</b><div className="muted small">{p.name}</div></td>
                    <td>{p.strategy}<div className="muted small">{p.run_date}</div></td>
                    <td>{p.status}{p.exit_reason ? ` · ${p.exit_reason}` : ""}<div className="muted small">{p.status_reason}</div></td>
                    <td>{p.order_type} {num(p.entry)}{p.max_buy ? <div className="muted small">max {num(p.max_buy)}</div> : null}</td>
                    <td>{num(p.sl)}{p.current_sl && p.current_sl !== p.sl ? <div className="muted small">now {num(p.current_sl)}</div> : null}</td>
                    <td>{num(p.t1)}</td><td>{num(p.t2)}</td>
                    <td>{p.open_qty || p.qty}</td><td>{pct(p.p_t1)}</td>
                    <td>{p.entry_price ? `${num(p.entry_price)} · ${fmtDT(p.entry_time)}` : "–"}</td>
                    <td>{num(p.last_ltp)}</td>
                    <td className={pnlClass((p.realised ?? 0) + (p.unrealised ?? 0))}>{inr((p.realised ?? 0) + (p.unrealised ?? 0))}</td>
                    <td className={pnlClass(p.R_net)}>{r(p.R_net)}</td>
                  </tr>
                  {open === p.plan_id && (
                    <tr><td colSpan={13}>
                      {events.length === 0 ? <span className="muted small">No events.</span> : (
                        <ul className="small">
                          {events.map((e, i) => (
                            <li key={i}>{fmtDT(e.time)} · <b>{e.kind}</b>{e.side ? ` ${e.side} ${e.qty} @ ${num(e.price)}` : ""}
                              {e.ltp ? ` (LTP ${num(e.ltp)})` : ""}{e.message ? ` · ${e.message}` : ""}{e.order_id ? ` · #${e.order_id}` : ""}</li>
                          ))}
                        </ul>
                      )}
                    </td></tr>
                  )}
                </Fragment>
              ))}
            </tbody>
          </table>
        </div>
        {plans.length === 0 && <p className="muted small">Nothing here.</p>}
      </div>

      {ext.length > 0 && (
        <div className="card">
          <h3>External files</h3>
          <div className="table-wrap">
            <table>
              <thead><tr><th>#</th><th>Source</th><th>File</th><th>Via</th><th>Received</th><th>Status</th><th>Rows</th></tr></thead>
              <tbody>
                {ext.map((f) => (
                  <tr key={f.id} title={(f.errors || []).join("\n")}>
                    <td>{f.id}</td><td>{f.source}</td><td>{f.filename}</td><td>{f.via}</td><td>{fmtDT(f.received_at)}</td>
                    <td>{f.status}</td><td>{f.n_valid} ok / {f.n_rejected} rejected</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </div>
      )}
    </div>
  );
}
