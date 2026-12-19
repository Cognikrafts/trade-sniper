"""Config loading and the study calendar (spec section 8.2: years Y1..Y10 and the walk-forward folds)."""
from __future__ import annotations

import copy
import hashlib
import json
from pathlib import Path

import pandas as pd
import yaml

ROOT = Path(__file__).resolve().parents[1]          # cpr_markov_rl_pipeline/
DEFAULT = ROOT / "config" / "strategy.yaml"


def load(path: str | Path | None = None, overrides: dict | None = None) -> dict:
    with open(path or DEFAULT, encoding="utf-8") as f:
        cfg = yaml.safe_load(f)
    if overrides:
        cfg = merge(cfg, overrides)
    return cfg


def merge(base: dict, extra: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in extra.items():
        out[k] = merge(out[k], v) if isinstance(v, dict) and isinstance(out.get(k), dict) else v
    return out


def path(cfg: dict, key: str) -> Path:
    return ROOT / cfg["paths"][key]


def config_hash(cfg: dict) -> str:
    return hashlib.sha256(json.dumps(cfg, sort_keys=True, default=str).encode()).hexdigest()[:12]


def year_bounds(cfg: dict, k: int) -> tuple[pd.Timestamp, pd.Timestamp]:
    """Yk = 19-Dec of (2015+k) .. 18-Dec of (2016+k), inclusive."""
    s0 = pd.Timestamp(cfg["years"]["y1_start"])
    start = s0 + pd.DateOffset(years=k - 1)
    return start, start + pd.DateOffset(years=1) - pd.Timedelta(days=1)


def year_of(cfg: dict, dates) -> pd.Series:
    """Year number (1..count) for each date; 0 before Y1."""
    d = pd.to_datetime(pd.Series(dates))
    y = pd.Series(0, index=d.index)
    for k in range(1, cfg["years"]["count"] + 1):
        s, e = year_bounds(cfg, k)
        y[(d >= s) & (d <= e)] = k
    return y


def span(cfg: dict, first: int, last: int) -> tuple[pd.Timestamp, pd.Timestamp]:
    return year_bounds(cfg, first)[0], year_bounds(cfg, last)[1]


def folds(cfg: dict, include_holdout: bool = False) -> list[dict]:
    out = []
    for f in cfg["folds"]:
        if f.get("holdout") and not include_holdout:
            continue
        out.append({**f, "train_span": span(cfg, *f["train"]), "validate_span": year_bounds(cfg, f["validate"]),
                    "test_span": year_bounds(cfg, f["test"])})
    return out
