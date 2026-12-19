"""Report helpers: markdown tables and Excel output (FR-OUT-03/05)."""
from __future__ import annotations

import numpy as np
import pandas as pd


def md_table(df: pd.DataFrame, floatfmt: str = "{:.3f}") -> str:
    def f(v):
        if isinstance(v, (float, np.floating)):
            return "" if np.isnan(v) else floatfmt.format(v)
        return str(v)
    cols = [str(c) for c in df.columns]
    lines = ["| " + " | ".join(cols) + " |", "|" + "---|" * len(cols)]
    lines += ["| " + " | ".join(f(v) for v in row) + " |" for row in df.itertuples(index=False)]
    return "\n".join(lines)


def metric_row(name: str, m: dict) -> dict:
    return {"period": name, "trades": m["trades"], "fill %": 100 * m["fill_rate"], "exp R": m["exp_R"],
            "exp R gross": m["exp_R_gross"], "cost R": m["cost_R"], "win %": 100 * m["win_rate"],
            "PF": m["profit_factor"], "return %": 100 * m["total_return"], "Sharpe": m["sharpe"],
            "max DD %": 100 * m["max_drawdown"], "days in mkt %": 100 * m["pct_days_in_market"]}


def to_excel(path, sheets: dict[str, pd.DataFrame]) -> None:
    with pd.ExcelWriter(path, engine="openpyxl") as xw:
        for name, df in sheets.items():
            df.to_excel(xw, sheet_name=name[:31], index=False)
