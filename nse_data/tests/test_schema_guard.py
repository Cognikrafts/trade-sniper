import pytest
from pipeline.schema_guard import SchemaDrift, records_from, resolve_fields


def test_resolves_renamed_fields():
    recs = [{"sm_symbol": "AAA", "xbrlFile": "u"}]
    f = resolve_fields("x", recs, {"symbol": ["symbol", "sm_symbol"], "xbrl": ["xbrl", "xbrlFile"]}, {"id": ["seq"]})
    assert f == {"symbol": "sm_symbol", "xbrl": "xbrlFile", "id": None}


def test_drift_is_loud():
    with pytest.raises(SchemaDrift):
        resolve_fields("x", [{"foo": 1}], {"symbol": ["symbol"]})
    with pytest.raises(SchemaDrift):
        records_from({"unexpected": {"a": 1}})
    assert records_from({"data": []}) == []
