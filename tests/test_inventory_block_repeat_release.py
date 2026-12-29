"""A repeated quarantine keeps every release, including unarchived explanations."""
from unittest.mock import Mock
import pytest
from ferry.audit import AuditSink, AuditStore, new_run_id
from ferry.state import MemoryState, SQLiteState
from test_inventory_blocks import world, cutoff
from test_service import NOW


@pytest.mark.parametrize("persistent", [False, True])
def test_same_run_released_twice_preserves_pending_audits(world, tmp_path, monkeypatch, persistent):
    world.svc.state = SQLiteState(tmp_path / "state.db") if persistent else MemoryState()
    store = AuditStore(tmp_path / "audit.db")
    world.svc.audit = AuditSink(store, "https://example.test", "example/repo")
    manager = world.svc.inventory_blocks
    row = cutoff(world, audit_id=new_run_id(NOW))
    add = store.add_followup
    monkeypatch.setattr(store, "add_followup", Mock(side_effect=OSError("away")))
    manager.release(row, "first-example", "checked first")
    manager.put(row, "blocked again")
    [again] = world.svc.state.blocks()
    manager.release(again, "second-example", "checked second")
    assert world.svc.state.blocks() == []
    assert len(world.svc.state.block_audit()) == 2
    assert not any(entry.get("audit_saved") for entry in world.svc.state.block_audit())
    monkeypatch.setattr(store, "add_followup", add)
    manager.maintain()
    entries = store.followups(row["audit_id"])
    assert {entry["who"] for entry in entries} == {"first-example", "second-example"}
    assert len({entry["event_id"] for entry in entries}) == 2
    assert all(entry["cutoff_run"] == row["run_id"] for entry in entries)
    assert all(entry["audit_saved"] for entry in world.svc.state.block_audit())
