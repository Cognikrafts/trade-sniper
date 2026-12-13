import { useState } from "react";
import { api, auth } from "../api";

export default function Login() {
  const [pw, setPw] = useState("");
  const [err, setErr] = useState("");
  const submit = async (e: React.FormEvent) => {
    e.preventDefault();
    setErr("");
    try {
      const r = await api<{ token: string }>("/auth/login", { method: "POST", body: JSON.stringify({ password: pw }) });
      auth.set(r.token);
      window.location.href = "/";
    } catch (e: any) { setErr(e.message); }
  };
  return (
    <div className="login">
      <form className="card" onSubmit={submit}>
        <div className="brand big">TradeLog <span>India</span></div>
        <p className="muted">Your private trading journal</p>
        <input type="password" placeholder="App password" value={pw} onChange={(e) => setPw(e.target.value)} autoFocus />
        {err && <div className="error">{err}</div>}
        <button className="primary" type="submit">Log in</button>
      </form>
    </div>
  );
}
