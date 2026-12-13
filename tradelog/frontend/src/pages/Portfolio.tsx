import { useEffect, useState } from "react";
import { api, inr, num, pnlClass } from "../api";

export default function Portfolio() {
  const [p, setP] = useState<any>(null);
  useEffect(() => { api("/portfolio").then(setP); }, []);
  if (!p) return <div className="page"><p className="muted">Loading…</p></div>;
  return (
    <div className="page">
      <p className="muted small">Snapshot from last sync: {p.as_of ?? "never"}</p>
      <div className="kpis">
        <div className="kpi"><div className="kpi-label">Invested</div><div className="kpi-value">{inr(p.totals.invested)}</div></div>
        <div className="kpi"><div className="kpi-label">Current</div><div className="kpi-value">{inr(p.totals.current)}</div></div>
        <div className="kpi"><div className="kpi-label">Unrealised P&L</div><div className={`kpi-value ${pnlClass(p.totals.pnl)}`}>{inr(p.totals.pnl)}</div><div className="kpi-sub">{p.totals.pnl_pct}%</div></div>
        {p.funds && <div className="kpi"><div className="kpi-label">Cash available</div><div className="kpi-value">{inr(p.funds.available_cash)}</div><div className="kpi-sub">margin used {inr(p.funds.utilised)}</div></div>}
      </div>

      <div className="card">
        <h3>Holdings</h3>
        <div className="table-wrap">
          <table>
            <thead><tr><th>Symbol</th><th>Qty</th><th>Avg</th><th>LTP</th><th>Value</th><th>P&L</th><th>Day %</th></tr></thead>
            <tbody>
              {p.holdings.sort((a: any, b: any) => b.value - a.value).map((h: any) => (
                <tr key={h.tradingsymbol}>
                  <td>{h.tradingsymbol}</td><td>{num(h.quantity, 0)}</td><td>{num(h.average_price)}</td><td>{num(h.last_price)}</td>
                  <td>{inr(h.value)}</td><td className={pnlClass(h.pnl)}>{inr(h.pnl)}</td>
                  <td className={pnlClass(h.day_change_pct)}>{num(h.day_change_pct)}%</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </div>

      {p.positions.length > 0 && (
        <div className="card">
          <h3>Positions</h3>
          <div className="table-wrap">
            <table>
              <thead><tr><th>Symbol</th><th>Product</th><th>Qty</th><th>Avg</th><th>LTP</th><th>P&L</th></tr></thead>
              <tbody>
                {p.positions.map((x: any) => (
                  <tr key={x.tradingsymbol + x.product}>
                    <td>{x.tradingsymbol}</td><td>{x.product}</td><td>{num(x.quantity, 0)}</td><td>{num(x.average_price)}</td>
                    <td>{num(x.last_price)}</td><td className={pnlClass(x.pnl)}>{inr(x.pnl)}</td>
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
