import { useEffect, useState } from "react";
import { useSearchParams } from "react-router-dom";
import { api, auth, fmtDT, Strategy, Tag } from "../api";

export default function Settings() {
  const [params] = useSearchParams();
  const [status, setStatus] = useState<any>(null);
  const [logs, setLogs] = useState<any[]>([]);
  const [strategies, setStrategies] = useState<Strategy[]>([]);
  const [tags, setTags] = useState<Tag[]>([]);
  const [msg, setMsg] = useState(params.get("kite") === "connected" ? "Kite connected and first sync done ✓" : params.get("kite") === "failed" ? "Kite login failed. Check API key/secret and redirect URL." : "");
  const [busy, setBusy] = useState(false);
  const [newStrat, setNewStrat] = useState({ name: "", description: "", rules: "" });
  const [newTag, setNewTag] = useState({ name: "", kind: "MISTAKE" });

  const load = () => {
    api("/kite/status").then(setStatus);
    api<any[]>("/sync/logs").then(setLogs);
    api<Strategy[]>("/strategies").then(setStrategies);
    api<Tag[]>("/tags").then(setTags);
  };
  useEffect(load, []);

  const connect = async () => {
    const r = await api<{ url: string }>("/kite/login-url");
    window.location.href = r.url;
  };
  const run = async (fn: () => Promise<any>, ok: (r: any) => string) => {
    setBusy(true); setMsg("");
    try { setMsg(ok(await fn())); } catch (e: any) { setMsg(`Error: ${e.message}`); } finally { setBusy(false); load(); }
  };
  const importCsv = (file: File) => {
    const fd = new FormData();
    fd.append("file", file);
    run(() => api("/import/tradebook", { method: "POST", body: fd }),
      (r) => `Imported ${r.inserted} fills (${r.skipped_duplicates} duplicates skipped, ${r.bad_rows} bad rows). Journal now has ${r.journal_trades} trades.`);
  };
  const addStrategy = () => run(() => api("/strategies", { method: "POST", body: JSON.stringify({
      name: newStrat.name, description: newStrat.description,
      rules: newStrat.rules.split("\n").map((s) => s.trim()).filter(Boolean) }) }),
    () => { setNewStrat({ name: "", description: "", rules: "" }); return "Strategy added"; });
  const toggleStrategy = (s: Strategy) => run(() => api(`/strategies/${s.id}`, { method: "PUT", body: JSON.stringify({ ...s, active: !s.active }) }), () => "Updated");
  const addTag = () => run(() => api("/tags", { method: "POST", body: JSON.stringify(newTag) }), () => { setNewTag({ ...newTag, name: "" }); return "Tag added"; });

  return (
    <div className="page narrow">
      {msg && <div className={msg.startsWith("Error") || msg.includes("failed") ? "error" : "ok"}>{msg}</div>}

      <div className="card">
        <h3>Kite connection</h3>
        {status?.connected ? (
          <p>Connected as <b>{status.user_name ?? status.user_id}</b>. Valid until {fmtDT(status.expires_at)}.</p>
        ) : <p className="muted">Not connected today. Kite sessions end around 6 AM every day, so connect once each trading day.</p>}
        <div className="row gap wrap">
          <button className="primary" onClick={connect}>{status?.connected ? "Reconnect Kite" : "Connect Kite"}</button>
          <button disabled={busy || !status?.connected} onClick={() => run(() => api("/sync", { method: "POST" }), (r) => `Synced: ${r.fills} fills, ${r.orders} orders, ${r.holdings} holdings`)}>Sync now</button>
          {status?.connected && <button className="ghost" onClick={() => run(() => api("/kite/disconnect", { method: "POST" }), () => "Disconnected")}>Disconnect</button>}
        </div>
        <p className="muted small">Automatic sync runs Mon–Fri at 15:45 and 20:00 IST while connected.</p>
      </div>

      <div className="card">
        <h3>Backfill history</h3>
        <p className="muted small">Zerodha Console → Reports → Tradebook → pick segment and date range → Download CSV. Import each file here. Duplicates are skipped automatically.</p>
        <input type="file" accept=".csv" disabled={busy} onChange={(e) => e.target.files?.[0] && importCsv(e.target.files[0])} />
        <button className="ghost" disabled={busy} onClick={() => run(() => api("/journal/rebuild", { method: "POST" }), (r) => `Rebuilt ${r.journal_trades} trades`)}>Rebuild journal</button>
      </div>

      <div className="card">
        <h3>Strategies</h3>
        <ul className="mini-list">
          {strategies.map((s) => (
            <li key={s.id}>
              <span><b>{s.name}</b> <small className="muted">{s.rules.length} rules</small></span>
              <button className="ghost small" onClick={() => toggleStrategy(s)}>{s.active ? "Archive" : "Activate"}</button>
            </li>
          ))}
        </ul>
        <input placeholder="New strategy name" value={newStrat.name} onChange={(e) => setNewStrat({ ...newStrat, name: e.target.value })} />
        <input placeholder="Short description" value={newStrat.description} onChange={(e) => setNewStrat({ ...newStrat, description: e.target.value })} />
        <textarea rows={3} placeholder={"Rules checklist, one per line\ne.g. Risk <= 1% of capital"} value={newStrat.rules} onChange={(e) => setNewStrat({ ...newStrat, rules: e.target.value })} />
        <button disabled={!newStrat.name || busy} onClick={addStrategy}>Add strategy</button>
      </div>

      <div className="card">
        <h3>Tags</h3>
        <div className="chips">
          {tags.map((t) => <span key={t.id} className={`chip ${t.kind === "MISTAKE" ? "bad" : ""}`}>{t.name}
            <button className="x" onClick={() => run(() => api(`/tags/${t.id}`, { method: "DELETE" }), () => "Tag removed")}>×</button></span>)}
        </div>
        <div className="row gap">
          <input placeholder="New tag" value={newTag.name} onChange={(e) => setNewTag({ ...newTag, name: e.target.value })} />
          <select value={newTag.kind} onChange={(e) => setNewTag({ ...newTag, kind: e.target.value })}>
            <option>MISTAKE</option><option>SETUP</option><option>CONTEXT</option>
          </select>
          <button disabled={!newTag.name} onClick={addTag}>Add</button>
        </div>
      </div>

      <div className="card">
        <h3>Sync log</h3>
        <ul className="mini-list">
          {logs.map((l, i) => (
            <li key={i}>
              <span>{fmtDT(l.run_at)} <small className="muted">{l.kind}</small></span>
              <span className={l.status === "ok" ? "pos small" : "neg small"}>{l.status === "ok" ? JSON.stringify(l.records) : l.message}</span>
            </li>
          ))}
        </ul>
      </div>

      <button className="ghost block" onClick={() => { auth.clear(); window.location.href = "/login"; }}>Log out</button>
    </div>
  );
}
