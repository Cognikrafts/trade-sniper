"""Detect silent API changes: fail loudly when expected fields disappear."""
from __future__ import annotations


class SchemaDrift(Exception):
    pass


def records_from(payload, list_keys=("data", "Table", "rows", "result")) -> list:
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict):
        for k in list_keys:
            if isinstance(payload.get(k), list):
                return payload[k]
        if not payload:
            return []
        raise SchemaDrift(f"Unexpected payload: dict keys={list(payload)[:15]}")
    raise SchemaDrift(f"Unexpected payload type: {type(payload).__name__}")


def resolve_fields(endpoint: str, records: list, required: dict, optional: dict | None = None) -> dict:
    """Map logical field -> actual key. Each logical field lists candidate keys (APIs rename fields)."""
    if not records:
        return {}
    keys = set()
    for r in records[:25]:
        if isinstance(r, dict):
            keys.update(r.keys())
    resolved, missing = {}, []
    for logical, cands in required.items():
        hit = next((c for c in cands if c in keys), None)
        if hit is None:
            missing.append(logical)
        else:
            resolved[logical] = hit
    if missing:
        raise SchemaDrift(f"{endpoint}: required fields {missing} not found. Keys now: {sorted(keys)[:40]}")
    for logical, cands in (optional or {}).items():
        resolved[logical] = next((c for c in cands if c in keys), None)
    return resolved
