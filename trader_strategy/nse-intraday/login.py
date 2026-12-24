"""Daily Kite login for the trading program. Kite ends every login at 6 AM.

    python login.py
"""
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

import kite_data
import settings

IST = timezone(timedelta(hours=5, minutes=30))


def token_file(cfg):
    return Path(os.environ.get("NSE_TOKEN_FILE") or cfg.data.data_dir / "token.json")


def save(cfg, token, day):
    path = token_file(cfg)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.unlink(missing_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)    # only this user can read it
    with os.fdopen(fd, "w") as f:
        json.dump({"day": day, "token": token}, f)


def read(cfg, day):
    """Today's access token, or None."""
    try:
        saved = json.loads(token_file(cfg).read_text())
    except (FileNotFoundError, ValueError):
        return None
    return saved["token"] if saved["day"] == day else None


if __name__ == "__main__":
    config = settings.load()
    save(config, kite_data.sign_in().token, f"{datetime.now(IST):%Y-%m-%d}")
    print("Logged in for today.")
