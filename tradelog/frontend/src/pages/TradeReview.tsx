import { useEffect, useState } from "react";
import { api, EMOTIONS, fmtDT, inr, num, pnlClass, Strategy, Tag, Trade } from "../api";

type Props = { trade: Trade; strategies: Strategy[]; tags: Tag[]; onClose: () => void; onSaved: () => void };

export default function TradeReview({ trade, strategies, tags, onClose, onSaved }: Props) {
  const [f, setF] = useState({
    strategy_id: trade.strategy_id ?? "",
    emotion: trade.emotion ?? "",
    followed_plan: trade.followed_plan,
    rules_checked: trade.rules_checked ?? [],
    rating: trade.rating ?? 0,
    stop_loss: trade.stop_loss ?? "",
    target: trade.target ?? "",
    charges: trade.charges || "",
    notes: trade.notes ?? "",
    tag_ids: trade.tags.map((t) => t.id),
  });
  const [shot, setShot] = useState(trade.screenshot);
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState("");
  const set = (k: string, v: any) => setF((p) => ({ ...p, [k]: v }));
  const strategy = strategies.find((s) => s.id === Number(f.strategy_id));
  const enc = encodeURIComponent(trade.key);

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => e.key === "Escape" && onClose();
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [onClose]);

  const toggle = (arr: any[], v: any) => (arr.includes(v) ? arr.filter((x) => x !== v) : [...arr, v]);
  const n = (v: any) => (v === "" || v === null ? null : Number(v));

  const save = async () => {
    setBusy(true); setErr("");
    try {
      await api(`/trades/${enc}/review`, {
        method: "PUT",
        body: JSON.stringify({
          strategy_id: n(f.strategy_id), emotion: f.emotion || null, followed_plan: f.followed_plan,
          rules_checked: f.rules_checked, rating: f.rating || null, stop_loss: n(f.stop_loss),
          target: n(f.target), charges: n(f.charges), notes: f.notes || null, tag_ids: f.tag_ids,
        }),
      });
      onSaved();
    } catch (e: any) { setErr(e.message); } finally { setBusy(false); }
  };

  const upload = async (file: File) => {
    const fd = new FormData();
    fd.append("file", file);
    try { const r = await api<{ screenshot: string }>(`/trades/${enc}/screenshot`, { method: "POST", body: fd }); setShot(r.screenshot); }
    catch (e: any) { setErr(e.message); }
  };

  const mistakes = tags.filter((t) => t.kind === "MISTAKE");
  const others = tags.filter((t) => t.kind !== "MISTAKE");

  return (
    <div className="drawer-bg" onClick={onClose}>
      <div className="drawer" onClick={(e) => e.stopPropagation()}>
        <div className="row between sticky-head">
          <div>
            <h2>{trade.tradingsymbol} <span className={`pill ${trade.direction === "LONG" ? "long" : "short"}`}>{trade.direction}</span></h2>
            <div className="muted small">{trade.exchange} · {trade.product ?? "–"} · {trade.holding ?? ""} · {trade.status}</div>
          </div>
          <button className="ghost" onClick={onClose}>✕</button>
        </div>

        <div className="facts">
          <div><span>Entry</span>{num(trade.avg_entry)} <small>{fmtDT(trade.entry_time)}</small></div>
          <div><span>Exit</span>{num(trade.avg_exit)} <small>{fmtDT(trade.exit_time)}</small></div>
          <div><span>Qty</span>{num(trade.qty, 0)}</div>
          <div><span>Gross P&L</span><b className={pnlClass(trade.gross_pnl)}>{inr(trade.gross_pnl)}</b></div>
          <div><span>Net P&L</span><b className={pnlClass(trade.net_pnl)}>{inr(trade.net_pnl)}</b></div>
          <div><span>R</span>{trade.r_multiple ?? "–"}</div>
        </div>

        <label>Strategy
          <select value={f.strategy_id} onChange={(e) => set("strategy_id", e.target.value)}>
            <option value="">— Select —</option>
            {strategies.filter((s) => s.active || s.id === trade.strategy_id).map((s) => <option key={s.id} value={s.id}>{s.name}</option>)}
          </select>
        </label>

        {strategy?.rules?.length ? (
          <div className="field">
            <div className="lbl">Rule checklist</div>
            {strategy.rules.map((r) => (
              <label key={r} className="check">
                <input type="checkbox" checked={f.rules_checked.includes(r)} onChange={() => set("rules_checked", toggle(f.rules_checked, r))} /> {r}
              </label>
            ))}
          </div>
        ) : null}

        <div className="grid3">
          <label>Stop loss<input inputMode="decimal" value={f.stop_loss} onChange={(e) => set("stop_loss", e.target.value)} /></label>
          <label>Target<input inputMode="decimal" value={f.target} onChange={(e) => set("target", e.target.value)} /></label>
          <label>Charges ₹<input inputMode="decimal" value={f.charges} onChange={(e) => set("charges", e.target.value)} /></label>
        </div>

        <div className="field">
          <div className="lbl">Followed plan?</div>
          <div className="seg">
            <button className={f.followed_plan === true ? "on" : ""} onClick={() => set("followed_plan", true)}>Yes</button>
            <button className={f.followed_plan === false ? "on bad" : ""} onClick={() => set("followed_plan", false)}>No</button>
          </div>
        </div>

        <div className="field">
          <div className="lbl">Emotion</div>
          <div className="chips">
            {EMOTIONS.map((em) => <button key={em} className={`chip ${f.emotion === em ? "on" : ""}`} onClick={() => set("emotion", f.emotion === em ? "" : em)}>{em}</button>)}
          </div>
        </div>

        <div className="field">
          <div className="lbl">Mistakes</div>
          <div className="chips">
            {mistakes.map((t) => <button key={t.id} className={`chip ${f.tag_ids.includes(t.id) ? "on bad" : ""}`} onClick={() => set("tag_ids", toggle(f.tag_ids, t.id))}>{t.name}</button>)}
          </div>
        </div>

        {others.length > 0 && (
          <div className="field">
            <div className="lbl">Other tags</div>
            <div className="chips">
              {others.map((t) => <button key={t.id} className={`chip ${f.tag_ids.includes(t.id) ? "on" : ""}`} onClick={() => set("tag_ids", toggle(f.tag_ids, t.id))}>{t.name}</button>)}
            </div>
          </div>
        )}

        <div className="field">
          <div className="lbl">Execution rating</div>
          <div className="stars">
            {[1, 2, 3, 4, 5].map((i) => <button key={i} className={i <= f.rating ? "on" : ""} onClick={() => set("rating", i === f.rating ? 0 : i)}>★</button>)}
          </div>
        </div>

        <label>Notes
          <textarea rows={4} value={f.notes} onChange={(e) => set("notes", e.target.value)} placeholder="Why did you take it? What did you see? What would you do differently?" />
        </label>

        <div className="field">
          <div className="lbl">Chart screenshot</div>
          {shot && <a href={`/api/uploads/${shot}`} target="_blank" rel="noreferrer"><img className="shot" src={`/api/uploads/${shot}`} alt="chart" /></a>}
          <input type="file" accept="image/*" onChange={(e) => e.target.files?.[0] && upload(e.target.files[0])} />
        </div>

        {err && <div className="error">{err}</div>}
        <div className="sticky-foot">
          <button className="primary block" disabled={busy} onClick={save}>{busy ? "Saving…" : "Save review"}</button>
        </div>
      </div>
    </div>
  );
}
