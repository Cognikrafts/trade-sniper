import { useEffect, useState } from "react";
import { api, inr, pnlClass, todayISO, Trade } from "../api";

const MOODS = ["Focused", "Calm", "Tired", "Stressed", "Overconfident", "Distracted"];

export default function DailyReview() {
  const [day, setDay] = useState(todayISO());
  const [data, setData] = useState<any>(null);
  const [form, setForm] = useState<any>({});
  const [recent, setRecent] = useState<any[]>([]);
  const [msg, setMsg] = useState("");

  const load = () => {
    api(`/daily-reviews/${day}`).then((d) => { setData(d); setForm(d.review); });
    api<any[]>("/daily-reviews").then(setRecent);
  };
  useEffect(load, [day]);

  const set = (k: string, v: any) => setForm((p: any) => ({ ...p, [k]: v }));
  const save = async () => {
    setMsg("");
    const body = { ...form };
    delete body.date;
    if (body.nifty_change_pct === "") body.nifty_change_pct = null;
    if (body.nifty_change_pct != null) body.nifty_change_pct = Number(body.nifty_change_pct);
    await api(`/daily-reviews/${day}`, { method: "PUT", body: JSON.stringify(body) });
    setMsg("Saved ✓");
    load();
  };

  const k = data?.kpis;
  return (
    <div className="page narrow">
      <div className="row between">
        <h2>Daily review</h2>
        <input type="date" value={day} onChange={(e) => setDay(e.target.value)} />
      </div>

      {k && (
        <div className="card">
          <div className="row between">
            <span>{k.trades} closed trades · {k.win_rate}% win</span>
            <b className={pnlClass(k.net_pnl)}>{inr(k.net_pnl)}</b>
          </div>
          <ul className="mini-list">
            {data.trades.map((t: Trade) => (
              <li key={t.key}>
                <span>{t.tradingsymbol} <small className="muted">{t.direction} · {t.strategy ?? "no strategy"}</small></span>
                <span className={pnlClass(t.net_pnl)}>{inr(t.net_pnl)}</span>
              </li>
            ))}
          </ul>
        </div>
      )}

      <div className="card form">
        <label>Pre-market plan
          <textarea rows={3} value={form.premarket_plan ?? ""} onChange={(e) => set("premarket_plan", e.target.value)}
            placeholder="Key levels, watchlist, max trades, max loss for the day" />
        </label>
        <div className="grid2">
          <label>Market bias
            <select value={form.market_bias ?? ""} onChange={(e) => set("market_bias", e.target.value || null)}>
              <option value="">—</option><option>BULLISH</option><option>BEARISH</option><option>RANGE</option><option>VOLATILE</option>
            </select>
          </label>
          <label>Nifty change %
            <input inputMode="decimal" value={form.nifty_change_pct ?? ""} onChange={(e) => set("nifty_change_pct", e.target.value)} />
          </label>
        </div>
        <div className="field">
          <div className="lbl">Mood</div>
          <div className="chips">
            {MOODS.map((m) => <button key={m} className={`chip ${form.mood === m ? "on" : ""}`} onClick={() => set("mood", form.mood === m ? null : m)}>{m}</button>)}
          </div>
        </div>
        <label>Rule discipline (1–10): <b>{form.rules_score ?? "–"}</b>
          <input type="range" min={1} max={10} value={form.rules_score ?? 5} onChange={(e) => set("rules_score", Number(e.target.value))} />
        </label>
        <label>Lessons / what to do tomorrow
          <textarea rows={4} value={form.lessons ?? ""} onChange={(e) => set("lessons", e.target.value)} />
        </label>
        <label>Other notes
          <textarea rows={3} value={form.notes ?? ""} onChange={(e) => set("notes", e.target.value)} />
        </label>
        <button className="primary block" onClick={save}>Save day</button>
        {msg && <div className="ok">{msg}</div>}
      </div>

      {recent.length > 0 && (
        <div className="card">
          <h3>Recent reviews</h3>
          <ul className="mini-list">
            {recent.map((r) => (
              <li key={r.date} onClick={() => setDay(r.date)} className="clickable">
                <span>{r.date} <small className="muted">{r.market_bias ?? ""} {r.mood ?? ""}</small></span>
                <span className="muted small">{r.rules_score ? `discipline ${r.rules_score}/10` : ""}</span>
              </li>
            ))}
          </ul>
        </div>
      )}
    </div>
  );
}
