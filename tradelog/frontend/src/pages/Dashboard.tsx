import { useEffect, useMemo, useState } from "react";
import { Area, AreaChart, Bar, BarChart, CartesianGrid, Cell, Legend, Line, LineChart, ResponsiveContainer, Tooltip, XAxis, YAxis } from "recharts";
import { api, inr, num, pnlClass, qs, todayISO, Strategy } from "../api";

type Group = { name: string; pnl: number; count: number; win_rate: number };

function rangeFor(preset: string): { start?: string; end?: string } {
  const now = new Date();
  const iso = (d: Date) => new Date(d.getTime() - d.getTimezoneOffset() * 60000).toISOString().slice(0, 10);
  if (preset === "month") return { start: iso(new Date(now.getFullYear(), now.getMonth(), 1)), end: todayISO() };
  if (preset === "30d") return { start: iso(new Date(now.getTime() - 29 * 864e5)), end: todayISO() };
  if (preset === "fy") {
    const y = now.getMonth() >= 3 ? now.getFullYear() : now.getFullYear() - 1; // Indian FY starts 1 April
    return { start: `${y}-04-01`, end: todayISO() };
  }
  return {};
}

function Kpi({ label, value, cls = "", sub }: { label: string; value: string; cls?: string; sub?: string }) {
  return (
    <div className="kpi">
      <div className="kpi-label">{label}</div>
      <div className={`kpi-value ${cls}`}>{value}</div>
      {sub && <div className="kpi-sub">{sub}</div>}
    </div>
  );
}

function GroupBars({ title, data, hint }: { title: string; data: Group[]; hint?: string }) {
  if (!data?.length) return null;
  return (
    <div className="card">
      <h3>{title}</h3>
      {hint && <p className="muted small">{hint}</p>}
      <ResponsiveContainer width="100%" height={Math.max(160, data.length * 34)}>
        <BarChart data={data} layout="vertical" margin={{ left: 10, right: 16 }}>
          <XAxis type="number" tickFormatter={(v) => `₹${(v / 1000).toFixed(0)}k`} fontSize={11} />
          <YAxis type="category" dataKey="name" width={120} fontSize={11} />
          <Tooltip formatter={(v: number, _n, p: any) => [`${inr(v)} · ${p.payload.count} trades · ${p.payload.win_rate}% win`, "Net P&L"]} />
          <Bar dataKey="pnl" radius={[0, 4, 4, 0]}>
            {data.map((d, i) => <Cell key={i} fill={d.pnl >= 0 ? "#16a34a" : "#dc2626"} />)}
          </Bar>
        </BarChart>
      </ResponsiveContainer>
    </div>
  );
}

type StratRow = {
  name: string; trades: number; net_pnl: number; win_rate: number; expectancy: number;
  profit_factor: number | null; avg_r: number | null; r_trades: number; max_drawdown: number;
  plan_followed_pct: number | null; last_trade: string;
  recent: { trades: number; net_pnl: number; win_rate: number; expectancy: number };
};

const LINE_COLORS = ["#2563eb", "#16a34a", "#d97706", "#9333ea", "#dc2626", "#0891b2", "#db2777", "#65a30d", "#64748b"];

function StrategyTable({ rows, recentDays, recentFrom }: { rows: StratRow[]; recentDays: number; recentFrom?: string }) {
  if (!rows?.length) return null;
  return (
    <div className="card">
      <h3>Strategy comparison</h3>
      <p className="muted small">
        Closed trades in the selected range. "Last {recentDays}d" counts from {recentFrom ?? "–"} to the latest exit, so you can see if a strategy is fading.
      </p>
      <div className="table-wrap">
        <table>
          <thead>
            <tr>
              <th>Strategy</th><th>Trades</th><th>Net P&amp;L</th><th>Win %</th><th>Expectancy</th>
              <th>Profit factor</th><th>Avg R</th><th>Max DD</th><th>Plan followed</th>
              <th>Last {recentDays}d P&amp;L</th><th>Last {recentDays}d win %</th><th>Last trade</th>
            </tr>
          </thead>
          <tbody>
            {rows.map((r) => (
              <tr key={r.name}>
                <td><strong>{r.name}</strong></td>
                <td>{r.trades}</td>
                <td className={pnlClass(r.net_pnl)}>{inr(r.net_pnl)}</td>
                <td>{r.win_rate}%</td>
                <td className={pnlClass(r.expectancy)}>{inr(r.expectancy)}</td>
                <td>{r.profit_factor === null ? "–" : num(r.profit_factor)}</td>
                <td className={pnlClass(r.avg_r)} title={`${r.r_trades} trades with a stop loss`}>{r.avg_r === null ? "–" : `${r.avg_r}R`}</td>
                <td className="neg">{inr(r.max_drawdown)}</td>
                <td>{r.plan_followed_pct === null ? "–" : `${r.plan_followed_pct}%`}</td>
                <td className={pnlClass(r.recent.net_pnl)}>{r.recent.trades ? `${inr(r.recent.net_pnl)} (${r.recent.trades})` : "–"}</td>
                <td>{r.recent.trades ? `${r.recent.win_rate}%` : "–"}</td>
                <td>{r.last_trade}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </div>
  );
}

function StrategyCurves({ data, names }: { data: Record<string, any>[]; names: string[] }) {
  if (data.length < 2 || names.length < 1) return null;
  return (
    <div className="card">
      <h3>Equity curve by strategy</h3>
      <p className="muted small">Cumulative net P&amp;L of each strategy over time.</p>
      <ResponsiveContainer width="100%" height={260}>
        <LineChart data={data} margin={{ left: 0, right: 8 }}>
          <CartesianGrid strokeDasharray="3 3" stroke="var(--line)" />
          <XAxis dataKey="date" fontSize={11} tickFormatter={(d) => d.slice(5)} />
          <YAxis fontSize={11} tickFormatter={(v) => `${(v / 1000).toFixed(0)}k`} width={40} />
          <Tooltip formatter={(v: number) => inr(v)} />
          <Legend wrapperStyle={{ fontSize: 12 }} />
          {names.map((n, i) => (
            <Line key={n} type="stepAfter" dataKey={n} stroke={LINE_COLORS[i % LINE_COLORS.length]} strokeWidth={2} dot={false} />
          ))}
        </LineChart>
      </ResponsiveContainer>
    </div>
  );
}

function Calendar({ daily }: { daily: { date: string; pnl: number; count: number }[] }) {
  const [month, setMonth] = useState(() => todayISO().slice(0, 7));
  const map = useMemo(() => Object.fromEntries(daily.map((d) => [d.date, d])), [daily]);
  const [y, m] = month.split("-").map(Number);
  const first = new Date(y, m - 1, 1);
  const days = new Date(y, m, 0).getDate();
  const offset = (first.getDay() + 6) % 7; // Monday first
  const cells = [...Array(offset).fill(null), ...Array.from({ length: days }, (_, i) => i + 1)];
  const max = Math.max(1, ...daily.filter((d) => d.date.startsWith(month)).map((d) => Math.abs(d.pnl)));
  const shift = (k: number) => {
    const d = new Date(y, m - 1 + k, 1);
    setMonth(`${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}`);
  };
  return (
    <div className="card">
      <div className="row between">
        <h3>P&L calendar</h3>
        <div className="row gap">
          <button className="ghost" onClick={() => shift(-1)}>‹</button>
          <strong>{first.toLocaleString("en-IN", { month: "short", year: "numeric" })}</strong>
          <button className="ghost" onClick={() => shift(1)}>›</button>
        </div>
      </div>
      <div className="cal">
        {["M", "T", "W", "T", "F", "S", "S"].map((d, i) => <div key={i} className="cal-h">{d}</div>)}
        {cells.map((d, i) => {
          if (!d) return <div key={i} />;
          const key = `${month}-${String(d).padStart(2, "0")}`;
          const v = map[key];
          const a = v ? 0.15 + 0.85 * (Math.abs(v.pnl) / max) : 0;
          const bg = v ? (v.pnl >= 0 ? `rgba(22,163,74,${a})` : `rgba(220,38,38,${a})`) : undefined;
          return (
            <div key={i} className="cal-d" style={{ background: bg }} title={v ? `${inr(v.pnl)} · ${v.count} trades` : ""}>
              <span>{d}</span>
              {v && <small>{Math.abs(v.pnl) >= 1000 ? `${(v.pnl / 1000).toFixed(1)}k` : v.pnl.toFixed(0)}</small>}
            </div>
          );
        })}
      </div>
    </div>
  );
}

export default function Dashboard() {
  const [preset, setPreset] = useState("month");
  const [segment, setSegment] = useState("");
  const [strategyId, setStrategyId] = useState("");
  const [account, setAccount] = useState("live");
  const [strategies, setStrategies] = useState<Strategy[]>([]);
  const [data, setData] = useState<any>(null);
  const [err, setErr] = useState("");

  useEffect(() => { api<Strategy[]>("/strategies").then(setStrategies).catch(() => {}); }, []);
  useEffect(() => {
    setErr("");
    api(`/dashboard${qs({ ...rangeFor(preset), segment, strategy_id: strategyId, account })}`).then(setData).catch((e) => setErr(e.message));
  }, [preset, segment, strategyId, account]);

  const k = data?.kpis;
  return (
    <div className="page">
      <div className="filters">
        <select value={preset} onChange={(e) => setPreset(e.target.value)}>
          <option value="month">This month</option>
          <option value="30d">Last 30 days</option>
          <option value="fy">This FY</option>
          <option value="all">All time</option>
        </select>
        <select value={account} onChange={(e) => setAccount(e.target.value)}>
          <option value="live">Real trades</option>
          <option value="paper">Paper trades</option>
          <option value="">Real + paper</option>
        </select>
        <select value={segment} onChange={(e) => setSegment(e.target.value)}>
          <option value="">All segments</option>
          <option value="EQUITY">Equity</option>
          <option value="FNO">F&amp;O</option>
          <option value="COMMODITY">Commodity</option>
          <option value="CURRENCY">Currency</option>
        </select>
        <select value={strategyId} onChange={(e) => setStrategyId(e.target.value)}>
          <option value="">All strategies</option>
          {strategies.map((s) => <option key={s.id} value={s.id}>{s.name}</option>)}
        </select>
      </div>
      {err && <div className="error">{err}</div>}
      {k && (
        <>
          <div className="kpis">
            <Kpi label="Net P&L" value={inr(k.net_pnl)} cls={pnlClass(k.net_pnl)} sub={`charges ${inr(k.charges)}`} />
            <Kpi label="Trades" value={String(k.trades)} sub={`${k.wins}W / ${k.losses}L`} />
            <Kpi label="Win rate" value={`${k.win_rate}%`} />
            <Kpi label="Expectancy" value={inr(k.expectancy)} cls={pnlClass(k.expectancy)} sub="per trade" />
            <Kpi label="Profit factor" value={k.profit_factor === null ? "–" : num(k.profit_factor)} />
            <Kpi label="Avg R" value={k.avg_r === null ? "–" : `${k.avg_r}R`} cls={pnlClass(k.avg_r)} sub="needs stop loss" />
            <Kpi label="Avg win / loss" value={`${inr(k.avg_win)} / ${inr(k.avg_loss)}`} />
            <Kpi label="Max drawdown" value={inr(k.max_drawdown)} cls="neg" />
            <Kpi label="Best / worst" value={`${inr(k.best)} / ${inr(k.worst)}`} />
            <Kpi label="To review" value={String(k.unreviewed)} sub={`${k.open_trades} open`} />
          </div>

          <div className="card">
            <h3>Equity curve</h3>
            {data.equity_curve.length < 2 ? <p className="muted">Needs at least two trading days.</p> : (
              <ResponsiveContainer width="100%" height={240}>
                <AreaChart data={data.equity_curve} margin={{ left: 0, right: 8 }}>
                  <defs>
                    <linearGradient id="eq" x1="0" y1="0" x2="0" y2="1">
                      <stop offset="0%" stopColor="#2563eb" stopOpacity={0.35} />
                      <stop offset="100%" stopColor="#2563eb" stopOpacity={0} />
                    </linearGradient>
                  </defs>
                  <CartesianGrid strokeDasharray="3 3" stroke="var(--line)" />
                  <XAxis dataKey="date" fontSize={11} tickFormatter={(d) => d.slice(5)} />
                  <YAxis fontSize={11} tickFormatter={(v) => `${(v / 1000).toFixed(0)}k`} width={40} />
                  <Tooltip formatter={(v: number) => inr(v)} />
                  <Area type="monotone" dataKey="equity" stroke="#2563eb" fill="url(#eq)" strokeWidth={2} />
                </AreaChart>
              </ResponsiveContainer>
            )}
          </div>

          {!strategyId && (
            <>
              <StrategyTable rows={data.strategy_table} recentDays={data.recent_days} recentFrom={data.recent_from} />
              <StrategyCurves data={data.strategy_curves} names={(data.strategy_table as StratRow[]).map((r) => r.name)} />
            </>
          )}

          <Calendar daily={data.daily} />

          <div className="grid2">
            <GroupBars title="By strategy" data={data.by_strategy} hint="Which setups actually make money" />
            <GroupBars title="Cost of mistakes" data={data.by_mistake} hint="Net P&L of trades tagged with each mistake" />
            <GroupBars title="By time of day" data={data.by_time_bucket} />
            <GroupBars title="By weekday" data={data.by_weekday} />
            <GroupBars title="By emotion" data={data.by_emotion} />
            <GroupBars title="Intraday vs positional" data={data.by_holding} />
            <GroupBars title="By segment" data={data.by_segment} />
            <GroupBars title="By symbol" data={data.by_symbol} />
          </div>
        </>
      )}
    </div>
  );
}
