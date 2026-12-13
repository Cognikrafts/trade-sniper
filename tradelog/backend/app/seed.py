from sqlalchemy.orm import Session

from .models import Strategy, Tag

MISTAKES = ["No stop loss", "Moved stop loss", "Early exit", "Late exit", "Revenge trade",
            "Overtrading", "FOMO entry", "Oversized position", "Broke trading plan",
            "Averaged a loser", "Traded against trend"]

STRATEGIES = [
    ("Opening Range Breakout", "Break of first 15-min range with volume",
     ["Waited for 15-min range to form", "Volume above average on breakout", "SL below range", "Risk <= 1% of capital"]),
    ("VWAP Pullback", "Trend day pullback to VWAP",
     ["Clear trend since open", "Entry near VWAP", "SL beyond swing", "Risk <= 1% of capital"]),
]


def seed(db: Session):
    if db.query(Tag).count() == 0:
        for m in MISTAKES:
            db.add(Tag(name=m, kind="MISTAKE"))
    if db.query(Strategy).count() == 0:
        for name, desc, rules in STRATEGIES:
            db.add(Strategy(name=name, description=desc, rules=rules, active=True))
    db.commit()
