import { useEffect, useState } from "react";
import { Link, NavLink, Navigate, Route, Routes, useLocation } from "react-router-dom";
import { api, auth } from "./api";
import Login from "./pages/Login";
import Dashboard from "./pages/Dashboard";
import Trades from "./pages/Trades";
import DailyReview from "./pages/DailyReview";
import Portfolio from "./pages/Portfolio";
import Settings from "./pages/Settings";
import Paper from "./pages/Paper";
import Ipo from "./pages/Ipo";
import Dividends from "./pages/Dividends";
import Holidays, { MarketChip } from "./pages/Holidays";

const NAV = [
  { to: "/", label: "Dashboard", icon: "📊" },
  { to: "/trades", label: "Trades", icon: "📒" },
  { to: "/review", label: "Review", icon: "📝" },
  { to: "/paper", label: "Paper", icon: "🧪" },
  { to: "/ipo", label: "IPO", icon: "🏷️" },
  { to: "/dividends", label: "Dividends", icon: "💰" },
  { to: "/portfolio", label: "Portfolio", icon: "💼" },
  { to: "/holidays", label: "Holidays", icon: "📅" },
  { to: "/settings", label: "Settings", icon: "⚙️" },
];

function KiteBanner() {
  const [status, setStatus] = useState<any>(null);
  const loc = useLocation();
  useEffect(() => { api("/kite/status").then(setStatus).catch(() => {}); }, [loc.pathname]);
  if (!status || status.connected || loc.pathname === "/settings") return null;
  return (
    <div className="banner">
      Kite not connected today. <Link to="/settings">Connect Kite</Link> to sync trades.
    </div>
  );
}

export default function App() {
  const loc = useLocation();
  if (!auth.get() && loc.pathname !== "/login") return <Navigate to="/login" replace />;
  if (loc.pathname === "/login") return <Login />;

  return (
    <div className="shell">
      <header className="topbar">
        <div className="row gap"><div className="brand">TradeLog <span>India</span></div><MarketChip /></div>
        <nav className="topnav">
          {NAV.map((n) => <NavLink key={n.to} to={n.to} end={n.to === "/"}>{n.label}</NavLink>)}
        </nav>
      </header>
      <KiteBanner />
      <main className="content">
        <Routes>
          <Route path="/" element={<Dashboard />} />
          <Route path="/trades" element={<Trades />} />
          <Route path="/review" element={<DailyReview />} />
          <Route path="/paper" element={<Paper />} />
          <Route path="/ipo" element={<Ipo />} />
          <Route path="/dividends" element={<Dividends />} />
          <Route path="/portfolio" element={<Portfolio />} />
          <Route path="/holidays" element={<Holidays />} />
          <Route path="/settings" element={<Settings />} />
          <Route path="*" element={<Navigate to="/" />} />
        </Routes>
      </main>
      <nav className="bottomnav">
        {NAV.map((n) => (
          <NavLink key={n.to} to={n.to} end={n.to === "/"}>
            <span className="ico">{n.icon}</span><span>{n.label}</span>
          </NavLink>
        ))}
      </nav>
    </div>
  );
}
