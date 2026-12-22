"""model.drift_locked: locked drift weights stay at the prior, both when plans load them and when feedback refits."""
import sys
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
import yaml

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE / "steps"))
import trade_engine as TE  # noqa: E402
import trade_feedback as TF  # noqa: E402


def config(tmp_path, locked):
    c = yaml.safe_load((BASE / "config" / "trade_plan.yaml").read_text(encoding="utf-8"))
    c["paths"] = {k: str(tmp_path / Path(v).name) for k, v in c["paths"].items()}
    c["model"]["drift_locked"] = locked
    f = tmp_path / "trade_plan.yaml"
    f.write_text(yaml.safe_dump(c), encoding="utf-8")
    return f


def test_shipped_config_locks_momentum_at_zero():
    m = yaml.safe_load((BASE / "config" / "trade_plan.yaml").read_text(encoding="utf-8"))["model"]
    assert "momentum" in m["drift_locked"] and m["drift_coef_prior"]["momentum"] == 0


def test_loader_ignores_a_learned_value_for_a_locked_weight(tmp_path):
    f = config(tmp_path, ["momentum"])
    (tmp_path / "calibration.yaml").write_text(yaml.safe_dump({"drift_coef": {"momentum": 0.02, "technical": 0.01}}))
    coef = TE.load_cfg(f)["calib"]["drift_coef"]
    assert coef["momentum"] == 0 and coef["technical"] == 0.01


@pytest.mark.parametrize("locked", [["momentum"], []])
def test_refit(tmp_path, locked):
    """Returns driven by momentum: the refit picks that up only when momentum is not locked."""
    rng = np.random.default_rng(0)
    n = 3000
    d = pd.DataFrame({f"x_{k}": rng.uniform(-1, 1, n) for k in TE.FEATURES})
    d["fwd_logret"] = 0.02 * 20 * (0.1 * d["x_momentum"] + 0.05 * d["x_technical"]) + rng.normal(0, 0.05, n)
    d["run_date"] = np.repeat(pd.date_range("2025-01-01", periods=30).strftime("%Y-%m-%d"), 100)
    d = d.assign(sigma_used=0.02, vol_mult=1.0, fwd_complete=True, filled=True, t1_known=True, complete=True,
                 hit_t1=rng.random(n) < 0.4, p_t1_raw=0.4, p_sl_raw=0.5, p_t1=0.4, R_net=0.0, action="WATCH",
                 days_to_t1=3, exp_days_t1=3, source="backtest", order="LIMIT", edge_p_t1=0.01, be_p_t1=0.4)
    d["hit_sl"] = ~d["hit_t1"]
    for m in TE.MODES:
        d[f"R_net_{m}"], d[f"exit_{m}"] = 0.0, "time"
    f = config(tmp_path, locked)
    d.to_csv(tmp_path / "trade_backtest.csv", index=False)
    TF.calibrate(TE.load_cfg(f))
    coef = yaml.safe_load((tmp_path / "calibration.yaml").read_text(encoding="utf-8"))["drift_coef"]
    assert coef["technical"] > 0.03
    assert coef["momentum"] == 0 if locked else coef["momentum"] > 0.02
