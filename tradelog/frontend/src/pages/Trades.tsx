import { useCallback, useEffect, useState } from "react";
import { api, fmtDT, inr, num, pnlClass, qs, Strategy, Tag, Trade } from "../api";
import TradeReview from "./TradeReview";

export default function Trades() {
  const [trades, setTrades] = useState<Trade[]>([]);
  const [strategies, setStrategies] = useState<Strategy[]>([]);
  const [tags, setTags] = useState<Tag[]>([]);
  const [sel, setSel] = useState<Trade | null>(null);
  const [loading, setLoading] = useState(true);
  const [f, setF] = useState({ account: "live", start: "", end: "", segment: "", status: "", outcome: "", strategy_id: "", tag_id: "", holding: "", symbol: "", reviewed: "" });
  const set = (k: string, v: string) => setF((p) => ({ ...p, [k]: v }));

  const load = useCallback(() => {
    setLoading(true);
    api<Trade[]>(`/trades${qs(f)}`).then(setTrades).finally(() => setLoading(false));
  }, [f]);

  useEffect(() => { load(); }, [load]);
  useEffect(() => {
    api<Strategy[]>("/strategies").then(setStrategies);
    api<Tag[]>("/tags").then(setTags);
  }, []);

  const total = trades.reduce((s, t) => s + (t.net_pnl ?? 0), 0);

  return (
    <div className="page">
      <div className="filters">
        <select value={f.account} onChange={(e) => set("account", e.target.value)}>
          <option value="live">Real trades</option><option value="paper">Paper trades</option><option value="invest">Dividend buyer</option><option value="">Real + paper</option>
        </select>
        <input type="search" placeholder="Symbol" value={f.symbol} onChange={(e) => set("symbol", e.target.value)} />
        <input type="date" value={f.start} onChange={(e) => set("start", e.target.value)} />
        <input type="date" value={f.end} onChange={(e) => set("end", e.target.value)} />
        <select value={f.outcome} onChange={(e) => set("outcome", e.target.value)}>
          <option value="">Win + loss</option><option value="win">Winners</option><option value="loss">Losers</option>
        </select>
        <select value={f.segment} onChange={(e) => set("segment", e.target.value)}>
          <option value="">All segments</option><option value="EQUITY">Equity</option><option value="FNO">F&amp;O</option>
          <option value="COMMODITY">Commodity</option><option value="CURRENCY">Currency</option>
        </select>
        <select value={f.holding} onChange={(e) => set("holding", e.target.value)}>
          <option value="">Intraday + positional</option><option value="INTRADAY">Intraday</option><option value="POSITIONAL">Positional</option>
        </select>
        <select value={f.strategy_id} onChange={(e) => set("strategy_id", e.target.value)}>
          <option value="">All strategies</option>
          {strategies.map((s) => <option key={s.id} value={s.id}>{s.name}</option>)}
        </select>
        <select value={f.tag_id} onChange={(e) => set("tag_id", e.target.value)}>
          <option value="">Any tag</option>
          {tags.map((t) => <option key={t.id} value={t.id}>{t.name}</option>)}
        </select>
        <select value={f.status} onChange={(e) => set("status", e.target.value)}>
          <option value="">Any status</option><option value="CLOSED">Closed</option><option value="OPEN">Open</option><option value="UNMATCHED">Unmatched</option>
        </select>
        <select value={f.reviewed} onChange={(e) => set("reviewed", e.target.value)}>
          <option value="">Reviewed + not</option><option value="false">Needs review</option><option value="true">Reviewed</option>
        </select>
      </div>

      <div className="row between summary-line">
        <span className="muted">{trades.length} trades</span>
        <span>Net <b className={pnlClass(total)}>{inr(total)}</b></span>
      </div>

      {loading && <p className="muted">Loading…</p>}
      {!loading && trades.length === 0 && (
        <div className="card empty">No trades yet. Connect Kite in Settings and sync, or import your Console tradebook CSV.</div>
      )}

      <div className="trade-list">
        {trades.map((t) => (
          <button key={t.key} className="trade" onClick={() => setSel(t)}>
            <div className="t-main">
              <div className="t-sym">
                {t.tradingsymbol}
                <span className={`pill ${t.direction === "LONG" ? "long" : "short"}`}>{t.direction}</span>
                {t.status !== "CLOSED" && <span className="pill">{t.status}</span>}
                {!t.reviewed && t.status === "CLOSED" && <span className="dot" title="Needs review" />}
              </div>
              <div className="muted small">
                {fmtDT(t.entry_time)} → {fmtDT(t.exit_time)} · {num(t.qty, 0)} @ {num(t.avg_entry)} → {num(t.avg_exit)}
              </div>
              <div className="t-tags">
                {t.strategy && <span className="chip mini">{t.strategy}</span>}
                {t.emotion && <span className="chip mini">{t.emotion}</span>}
                {t.tags.map((g) => <span key={g.id} className={`chip mini ${g.kind === "MISTAKE" ? "bad" : ""}`}>{g.name}</span>)}
              </div>
            </div>
            <div className="t-pnl">
              <div className={pnlClass(t.net_pnl ?? t.gross_pnl)}>{inr(t.net_pnl ?? t.gross_pnl)}</div>
              {t.r_multiple !== null && <div className="muted small">{t.r_multiple}R</div>}
            </div>
          </button>
        ))}
      </div>

      {sel && (
        <TradeReview trade={sel} strategies={strategies} tags={tags} onClose={() => setSel(null)} onSaved={() => { setSel(null); load(); }} />
      )}
    </div>
  );
}
