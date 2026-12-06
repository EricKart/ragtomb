"""events.py: append-only JSONL, both clocks, torn-tail tolerance."""

from __future__ import annotations

from ragtomb.events import EventLog, new_run_id, read_events
from ragtomb.probes import ProbeClass


def test_event_log_roundtrip_and_torn_tail(tmp_path):
    rid = new_run_id()
    with EventLog.for_run(tmp_path, rid) as log:
        log.write("trial_state", trial=0, state="SETUP")
        log.write("probe", mono_ns=123, probe_class=ProbeClass.P3, sources=("d1",))
    path = tmp_path / rid / "events.jsonl"
    with path.open("a") as f:
        f.write('{"kind": "probe", "torn')  # crash mid-write
    evs = list(read_events(path))
    assert [e["kind"] for e in evs] == ["trial_state", "probe"]
    assert evs[1]["mono_ns"] == 123 and evs[1]["probe_class"] == "P3" and evs[1]["sources"] == ["d1"]
    assert all(e["run_id"] == rid and "wall" in e for e in evs)
    assert [e["state"] for e in read_events(path, kind="trial_state")] == ["SETUP"]
