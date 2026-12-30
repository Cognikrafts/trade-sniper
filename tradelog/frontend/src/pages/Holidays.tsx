import { useEffect, useState } from "react";
import { Link } from "react-router-dom";
import { api } from "../api";

type Holiday = {
  date: string; weekday: string; name: string; special: boolean; evening: boolean; weekend: boolean; past: boolean; in_days: number;
};
type Status = {
  state: "open" | "before" | "closed"; reason: string | null; next_session: string; today: string; time: string; next_holiday: Holiday | null;
};
type Overview = { year: number; years: number[]; missing: boolean; status: Status; items: Holiday[] };

const day = (s: string, year = false) =>
  new Date(`${s}T00:00:00`).toLocaleDateString("en-IN", { weekday: "short", day: "2-digit", month: "short", ...(year && { year: "numeric" }) });
const inDays = (n: number) => (n === 0 ? "today" : n === 1 ? "tomorrow" : `in ${n} days`);
const LABEL = { open: "Market open", before: "Opens 09:15", closed: "Market closed" };

/** Market state in the top bar of every page, refreshed each minute. */
export function MarketChip() {
  const [s, setS] = useState<Status | null>(null);
  useEffect(() => {
    const load = () => { api<Status>("/holidays/status").then(setS).catch(() => setS(null)); };
    load();
    const t = setInterval(load, 60_000);
    return () => clearInterval(t);
  }, []);
  if (!s) return null;
  return <Link to="/holidays" className={s.state === "open" ? "pill long" : "pill"} title={s.reason ?? undefined}>{LABEL[s.state]}</Link>;
}

export default function Holidays() {
  const [d, setD] = useState<Overview | null>(null);
  const [year, setYear] = useState<number | null>(null);
  const [err, setErr] = useState("");
  useEffect(() => {
    let current = true;
    api<Overview>(`/holidays${year ? `?year=${year}` : ""}`).then((r) => { if (current) { setD(r); setErr(""); } }).catch((e) => current && setErr(e.message));
    return () => { current = false; };
  }, [year]);
  if (err) return <div className="error">{err}</div>;
  if (!d) return <p className="muted">Loading…</p>;
  const { status: s } = d;
  const now = Number(s.today.slice(0, 4));
  const years = [...new Set([...d.years.filter((y) => y >= now), now, now + 1, d.year])].sort();
  const next = d.items.find((h) => !h.past && !h.weekend && !h.special);
  return (
    <>
      <div className="card">
        <h3>{LABEL[s.state]}{s.reason && <span className="muted"> · {s.reason}</span>}</h3>
        <div className="facts">
          <div><span>{s.state === "open" ? "Closes" : "Next session"}</span>{s.state === "open" ? "Today 15:30" : `${day(s.next_session)}, 09:15`}</div>
          <div><span>Next holiday</span>{s.next_holiday ? <>{day(s.next_holiday.date)}<small>{s.next_holiday.name}, {inDays(s.next_holiday.in_days)}</small></> : "–"}</div>
        </div>
      </div>
      <div className="card">
        <div className="row between gap">
          <h3>Market holidays {d.year}</h3>
          <select aria-label="Year" style={{ width: "auto" }} value={d.year} onChange={(e) => setYear(Number(e.target.value))}>
            {years.map((y) => <option key={y}>{y}</option>)}
          </select>
        </div>
        {d.missing ? <div className="error">There is no NSE holiday file for {d.year} yet, so every weekday counts as a trading day.</div> : (
          <div className="table-wrap">
            <table>
              <thead><tr><th>Date</th><th style={{ textAlign: "left" }}>Holiday</th><th></th></tr></thead>
              <tbody>
                {d.items.map((h) => (
                  <tr key={h.date} style={h.past ? { opacity: 0.5 } : undefined}>
                    <td>{h === next ? <b>{day(h.date)}</b> : day(h.date)}</td>
                    <td style={{ textAlign: "left", whiteSpace: "normal" }}>{h.name}{h.evening && <div className="muted small">NSE usually holds a short evening session; it announces the time</div>}</td>
                    <td className="muted">{h.special ? "special session" : h.weekend ? "weekend" : h.past ? "" : inDays(h.in_days)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </div>
    </>
  );
}
