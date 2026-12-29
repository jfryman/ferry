"""Operator leases never acquire the service executor's job-limit evidence."""
from contextlib import closing
import json
from unittest.mock import Mock

import pytest

from test_inventory_blocks import cutoff, world
from test_runs import api, signer, NOW


def test_operator_limit_is_not_an_enforced_service_deadline(api):
    api.svc.settings.job_timeout_minutes = 0.01
    status, answer = api.request()
    assert status == 201, answer
    assert "job_deadline" not in answer and "timeout" not in answer
    with closing(api.svc.runs.db()) as db:
        [(data,)] = db.execute("SELECT data FROM runs").fetchall()
    assert "job_deadline" not in json.loads(data)
    api.now = NOW + 61
    api.svc.runs.expire()
    [block] = api.svc.state.blocks()
    assert block["deadline"] is None
    assert block["pr"] is None
    if api.svc.settings.mode != "run-only":
        return  # Both code-host release paths are exercised below.
    payload = dict(inventory="homelab", code=block["code"], reason="checked hosts")
    status, refused = api.request("/api/runs/release", payload)
    assert status == 409, refused
    assert "operator run has no job limit" in refused["error"]
    assert api.svc.state.blocks() == [block]
    assert api.svc.state.block_audit() == []
    status, released = api.request("/api/runs/release", {**payload, "unverified": True})
    assert status == 200, released
    assert "not checked by ferry" in released["evidence"]
    assert "job limit passed" not in released["evidence"]
    assert api.svc.state.block_audit()[0]["verified"] is False


@pytest.mark.parametrize("deadline", [NOW + 0.6, NOW + 120])
def test_expiring_legacy_operator_run_discards_service_deadline(api, deadline):
    status, answer = api.request()
    assert status == 201, answer
    with closing(api.svc.runs.db()) as db:
        [(data,)] = db.execute("SELECT data FROM runs").fetchall()
    legacy_run = {**json.loads(data), "job_deadline": deadline}
    api.svc.runs.save(legacy_run)
    api.now = NOW + 61
    api.svc.runs.expire()
    [block] = api.svc.state.blocks()
    assert block["deadline"] is None


@pytest.mark.parametrize("deadline", [NOW - 1, NOW + 120, None])
@pytest.mark.parametrize("pr_present", [True, False], ids=["null-pr", "missing-pr"])
def test_existing_operator_block_requires_unverified_on_both_hosts(world, monkeypatch, deadline, pr_present):
    row = cutoff(world, job=None, pr=None, deadline=deadline)
    if not pr_present:
        row.pop("pr")
        world.svc.state.block_put(row)
    world.svc.vcs.is_human = Mock(return_value=True)
    world.svc.settings.executor_socket = "/example/executor.sock"
    probe = Mock(return_value=True)
    monkeypatch.setattr("ferry.executor.idle_barrier", probe)
    world.command("/ferry release homelab b10c0001 inspected execution and hosts")
    world.drain()
    assert world.svc.state.blocks() == [row]
    assert world.svc.state.block_audit() == []
    probe.assert_not_called()
    bodies = world.comments if world.svc.vcs_kind == "github" else world.notes
    assert "operator run has no job limit" in bodies[-1]["body"]
    world.command("/ferry release homelab b10c0001 --unverified inspected execution and hosts",
                  **({"cid": 901} if world.svc.vcs_kind == "github" else {"nid": 901}))
    world.drain()
    assert world.svc.state.blocks() == []
    [entry] = world.svc.state.block_audit()
    assert entry["verified"] is False
    assert entry["evidence"] == "not checked by ferry"
    assert "tasks are still running on hosts" in bodies[-1]["body"]
    probe.assert_not_called()


def test_unexpired_service_deadline_still_blocks_mixed_release(world):
    operator = cutoff(world, job=None, pr=None, deadline=NOW - 1)
    service = {**operator, "run_id": "service-run", "job": 23, "pr": 1, "deadline": NOW + 120}
    manager = world.svc.inventory_blocks
    assert manager.release_refusal([operator, service], unverified=True) == (
        "the cut-off run's job limit has not passed yet")
    assert manager.release_refusal([operator, service]) == (
        "the cut-off run's job limit has not passed yet")


def test_direct_release_never_labels_legacy_operator_deadline_verified(world):
    row = cutoff(world, job=None, pr=None)
    entry = world.svc.inventory_blocks.release(row, "example-human", "checked hosts")
    assert entry["verified"] is False
    assert entry["evidence"] == "not checked by ferry"
