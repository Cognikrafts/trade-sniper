import pandas as pd
from pipeline.normalize import point_in_time, quarterly, ttm


def row(sym, pe, basis, concept, ptype, value, usable, version=1):
    return dict(filing_key=f"{sym}{pe}{basis}{version}", symbol=sym, period_end=pe, basis=basis, concept=concept,
                period_type=ptype, value=value, available_at=usable, usable_from=usable, version=version, ingested_at=usable)


def test_pit_versions_and_basis():
    df = pd.DataFrame([
        row("A", "2026-09-30", "standalone", "net_profit", "Q", 5, "2026-11-09T09:15:00+05:30"),
        row("A", "2026-09-30", "consolidated", "net_profit", "Q", 10, "2026-11-09T09:15:00+05:30"),
        row("A", "2026-09-30", "consolidated", "net_profit", "Q", 11, "2026-11-23T09:15:00+05:30", 2),
    ])
    assert point_in_time(df, "2026-11-08").empty
    assert point_in_time(df, "2026-11-10")["value"].tolist() == [10]
    assert point_in_time(df, "2026-11-24")["value"].tolist() == [11]


def test_q4_derivation_and_ttm():
    u = "2026-01-01T09:15:00+05:30"
    df = pd.DataFrame([
        row("A", "2025-06-30", "consolidated", "revenue", "Q", 100, u),
        row("A", "2025-09-30", "consolidated", "revenue", "Q", 100, u),
        row("A", "2025-12-31", "consolidated", "revenue", "Q", 100, u),
        row("A", "2025-12-31", "consolidated", "revenue", "YTD", 300, u),
        row("A", "2026-03-31", "consolidated", "revenue", "FY", 420, u),
    ])
    q = quarterly(df, "revenue")
    q4 = q[q["period_end"] == "2026-03-31"].iloc[0]
    assert q4["value"] == 120 and bool(q4["derived"])
    t = ttm(q)
    assert t["ttm"].tolist() == [420]
