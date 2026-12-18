import json
from types import MappingProxyType

from streamrip.db import CsvResolverTelemetryLog


def test_telemetry_encodes_read_only_signal_mappings(tmp_path):
    path = tmp_path / "tel.jsonl"
    CsvResolverTelemetryLog(str(path)).log(
        {"row": 1, "candidates": [{"signals": MappingProxyType({"isrc_match": True, "tags": frozenset({"b", "a"})})}]}
    )
    rec = json.loads(path.read_text())
    assert rec["candidates"][0]["signals"] == {"isrc_match": True, "tags": ["a", "b"]}


def test_unencodable_telemetry_never_raises(tmp_path):
    path = tmp_path / "tel.jsonl"
    CsvResolverTelemetryLog(str(path)).log({"bad": object()})
    assert not path.exists() or path.read_text() == ""
