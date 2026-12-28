"""Use IPv4 for this pipeline's plain downloads. Importing the module is enough:  import net  # noqa: F401

On a network whose IPv6 route is broken, Python waits for every IPv6 address of a site to time out before it tries
IPv4 (20 s or more per connection; browsers and curl hide this). Every source used here answers on IPv4.
"""
import os
from zoneinfo import ZoneInfo

import urllib3.util.connection

urllib3.util.connection.HAS_IPV6 = False
IST = ZoneInfo("Asia/Kolkata")


def browser_allowed() -> bool:
    """False on the VM (CPR_BROWSER=0 in the Dockerfile): no Chrome there, and www.nseindia.com refuses it anyway."""
    return os.environ.get("CPR_BROWSER", "1") != "0"
