"""A reporting outage does not erase evidence that Ansible was not stopped or killed."""
import pytest

from ferry.results import RunResult
from test_inventory_blocks import world


def test_result_recorded_before_publication_failure(world):
    manager = world.svc.inventory_blocks
    with pytest.raises(OSError, match="publication"):
        with manager.execution("homelab", world.sha, 1, []) as execution:
            execution["record_result"](RunResult(0))
            assert world.svc.state.safety_rows("running") == []
            raise OSError("publication failed")
    manager.recover()
    assert world.svc.state.blocks() == []
    assert world.svc.state.safety_rows("running") == []


def test_failed_result_save_keeps_running_evidence(world, monkeypatch):
    manager = world.svc.inventory_blocks
    original = world.svc.state.safety_put
    def fail_result(kind, key, row):
        if kind == "result":
            raise OSError("storage unavailable")
        original(kind, key, row)
    monkeypatch.setattr(world.svc.state, "safety_put", fail_result)
    with pytest.raises(OSError, match="storage unavailable"):
        with manager.execution("homelab", world.sha, 1, []) as execution:
            execution["record_result"](RunResult(0))
    [running] = world.svc.state.safety_rows("running")
    assert running["run_id"] == execution["run_id"]
