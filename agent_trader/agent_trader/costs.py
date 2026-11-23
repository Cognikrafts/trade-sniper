"""P31 charges model (delivery, NSE). VERIFY against your Zerodha contract notes and update params.yaml.

STT 0.1% each side, stamp duty 0.015% on buys, exchange + SEBI fees with 18% GST on them
(brokerage on Zerodha delivery = 0), DP charge per ISIN per sell day.
"""
from __future__ import annotations


def charges(side: str, value: float, c: dict, dp_already_charged: bool = False) -> float:
    value = float(value)
    stt = c["stt"] * value
    stamp = c["stamp_buy"] * value if side == "BUY" else 0.0
    fees = (c["exch"] + c["sebi"]) * value
    gst = c["gst"] * fees
    dp = c["dp_per_sell"] if side == "SELL" and not dp_already_charged else 0.0
    return round(stt + stamp + fees + gst + dp, 2)


def roundtrip_pct(value: float, c: dict) -> float:
    if value <= 0:
        return float("inf")
    return (charges("BUY", value, c) + charges("SELL", value, c)) / value
