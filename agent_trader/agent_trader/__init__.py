"""agent_trader - RULEBOOK-IN v1.0 dip-recovery engine (NSE cash, CNC, LIMIT DAY) via OpenAlgo.

Modular monolith: every "agent" is a module with a strict boundary; one loop, one SQLite DB.
Only agents/execution.py may hold the order-capable broker (see broker/base.py ReadOnlyBroker).
"""
__version__ = "0.1.0"
RULEBOOK_VERSION = "RULEBOOK-IN v1.0"
SCHEMA_VERSION = "IN-1.0"
