"""Pre-start certainty, human recovery, release follow-ups, and bounded safety evidence."""
from contextlib import contextmanager
import json
from pathlib import Path
import socket
import threading
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from ferry.audit import AuditSink, AuditStore, new_run_id
from ferry.executor import Executor, ExecutorRunner
from ferry.engine import Engine
from ferry.inventory_blocks import InventoryBlocks
from ferry.results import RunResult
from ferry.runner import AnsibleRunner, RunRequest
from ferry.state import MemoryState, SQLiteState
from test_inventory_blocks import world, cutoff
from test_service import NOW


@contextmanager
def one_executor(tmp_path, *, binary="/missing-ansible-playbook", reply=None):
    path = str(tmp_path / "executor.sock")
    server = socket.socket(socket.AF_UNIX)
    server.bind(path)
    server.listen(1)
    executor = Executor(path, [str(tmp_path)], ansible_playbook=binary, reap_all=False)

    def serve():
        conn, _ = server.accept()
        with conn:
            if reply is None:
                executor.handle(conn)
            else:
                conn.recv(65536)
                if reply:
                    conn.sendall(json.dumps(reply).encode() + b"\n")

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    try:
        yield path
    finally:
        server.close()
        thread.join(timeout=5)
        assert not thread.is_alive()


@pytest.mark.parametrize("kind", ["socket", "connect", "prepare", "directory", "bad-request", "missing-executable", "local"])
def test_certainly_not_started_never_blocks(world, tmp_path, monkeypatch, kind):
    from ferry.runner import RunNotStarted
    monkeypatch.setattr("ferry.executor.CONNECT_TRIES", 1)
    request = RunRequest("site.yml", "inventory", check=False)
    if kind == "local":
        runner = AnsibleRunner(tmp_path, "BUSY", ansible_playbook="/missing-ansible-playbook")
        with pytest.raises(RunNotStarted):
            with world.svc.inventory_blocks.execution("homelab", world.sha, 1, []):
                runner.run(request)
    elif kind in ("socket", "connect", "prepare"):
        runner = ExecutorRunner(str(tmp_path / "absent.sock"), tmp_path, "BUSY")
        if kind == "socket":
            monkeypatch.setattr("ferry.executor.socket.socket", Mock(side_effect=OSError("no file descriptors")))
        if kind == "prepare":
            request.extra_vars_file = str(tmp_path / "absent.json")
        with pytest.raises(RunNotStarted):
            with world.svc.inventory_blocks.execution("homelab", world.sha, 1, []):
                runner.run(request)
    else:
        with one_executor(tmp_path) as path:
            runner = ExecutorRunner(path, Path("/") if kind == "directory" else tmp_path, "BUSY")
            if kind == "bad-request":
                runner.request = lambda _: {"v": 0, "args": []}
            with pytest.raises(RunNotStarted):
                with world.svc.inventory_blocks.execution("homelab", world.sha, 1, []):
                    runner.run(request)
    assert world.svc.state.blocks() == []
    assert world.svc.state.safety_rows("running") == []


@pytest.mark.parametrize("reply", [{}, {"error": "unknown executor failure"}, {"error": "failed", "not_started": "yes"}])
def test_post_send_unknown_still_blocks(world, tmp_path, reply):
    with one_executor(tmp_path, reply=reply) as path:
        runner = ExecutorRunner(path, tmp_path, "BUSY")
        with pytest.raises(Exception):
            with world.svc.inventory_blocks.execution("homelab", world.sha, 1, []):
                runner.run(RunRequest("site.yml", "inventory", check=False))
    assert len(world.svc.state.blocks()) == 1


@pytest.mark.parametrize("idle,override", [(True, False), (False, False), (False, True)])
def test_no_limit_release_uses_idle_or_explicit_unverified(world, monkeypatch, idle, override):
    cutoff(world, deadline=None)
    world.svc.vcs.is_human = Mock(return_value=True)
    world.svc.settings.executor_socket = "/example/executor.sock"
    probe = Mock(return_value=idle)
    monkeypatch.setattr("ferry.executor.idle_barrier", probe)
    world.command("/ferry release homelab b10c0001 " + ("--unverified " if override else "") + "checked hosts")
    world.drain()
    assert bool(world.svc.state.blocks()) == (not idle and not override)
    if idle or override:
        [entry] = world.svc.state.block_audit()
        assert entry["verified"] is (not override)
        assert entry["reason"] == "checked hosts"


def test_no_executor_can_only_release_unverified(world):
    cutoff(world, deadline=None)
    world.svc.vcs.is_human = Mock(return_value=True)
    world.command("/ferry release homelab b10c0001 checked hosts")
    world.drain()
    assert world.svc.state.blocks()
    world.command("/ferry release homelab b10c0001 --unverified checked the old controller",
                  **({"cid": 901} if world.svc.vcs_kind == "github" else {"nid": 901}))
    world.drain()
    assert world.svc.state.blocks() == []
    assert world.svc.state.block_audit()[0]["verified"] is False


def test_certificate_end_is_warning_not_release_gate(world):
    cutoff(world, deadline=NOW-1, certificate_expires_at=NOW+600)
    world.svc.vcs.is_human = Mock(return_value=True)
    world.command("/ferry release homelab b10c0001 inspected all hosts")
    world.drain()
    assert world.svc.state.blocks() == []
    bodies = world.comments if hasattr(world, "comments") else world.notes
    assert "the run's certificate is valid until" in bodies[-1]["body"]


def test_audit_followup_failure_keeps_release_and_retries(world, tmp_path, monkeypatch):
    store = AuditStore(tmp_path / "audit.db")
    world.svc.audit = AuditSink(store, "https://example.test", "example/repo")
    audit_id = new_run_id(NOW)
    cutoff(world, audit_id=audit_id)
    world.svc.vcs.is_human = Mock(return_value=True)
    original = store.add_followup
    monkeypatch.setattr(store, "add_followup", Mock(side_effect=OSError("temporarily unavailable")))
    world.command("/ferry release homelab b10c0001 inspected hosts")
    world.drain()
    assert world.svc.state.blocks() == []
    assert not world.svc.state.block_audit()[0].get("audit_saved")
    monkeypatch.setattr(store, "add_followup", original)
    world.svc.inventory_blocks.maintain()
    [entry] = store.followups(audit_id)
    assert entry["who"] and entry["reason"] == "inspected hosts" and entry["verified"] is True
    world.svc.inventory_blocks.maintain()
    assert len(store.followups(audit_id)) == 1
    assert world.svc.state.block_audit()[0]["audit_saved"] is True


@pytest.mark.parametrize("persistent", [False, True])
def test_a_thousand_completed_applies_leave_bounded_evidence(tmp_path, persistent):
    state = SQLiteState(tmp_path / "state.db") if persistent else MemoryState()
    service = SimpleNamespace(state=state, clock=lambda: NOW,
                              settings=SimpleNamespace(job_timeout_minutes=1, executor_socket=None), audit=None)
    manager = InventoryBlocks(service)
    for index in range(1000):
        with manager.execution("example", "a"*40, None, []) as execution:
            execution["result"] = RunResult(0)
    assert state.safety_rows("running") == []
    assert state.safety_rows("result") == []
    assert state.blocks() == []


def test_release_retention_only_drops_archived_entries(world, tmp_path):
    store = AuditStore(tmp_path / "audit.db")
    world.svc.audit = AuditSink(store, "https://example.test", "example/repo")
    for index in range(1000):
        row = dict(run_id=f"run-{index}", inventory="homelab", pr=None, job=None, sha=world.sha,
                   audit_id=new_run_id(NOW+index), started=NOW, at=NOW+index, reason="checked", who="example-user",
                   verified=True)
        world.svc.state.safety_put("release", row["run_id"], row)
    world.svc.inventory_blocks.maintain()
    assert len(world.svc.state.block_audit()) == 200
    assert len(store.followups(row["audit_id"])) == 1
    world.svc.audit = None
    for index in range(5):
        world.svc.state.safety_put("release", f"unarchived-{index}", {**row, "run_id": f"unarchived-{index}"})
    world.svc.inventory_blocks.maintain()
    assert len(world.svc.state.block_audit()) == 205


def test_closed_cleanup_never_loses_a_block_or_revives_an_old_plan(world):
    manager = world.svc.inventory_blocks
    world.command("/ferry plan homelab")
    world.drain()
    engine = Engine(world.svc._default_config(), Path('.'), world.runner, world.svc.vcs, world.locks,
                    marker_key=world.svc.marker_key())
    assert engine.latest_plan(1, "homelab") is not None
    row = cutoff(world)
    manager.put(row, "ferry ended while it ran")
    manager.planned("homelab", world.sha, 1, ["example-host"])
    original_get = world.svc.vcs.get_change_request
    cr = original_get(1)
    cr.state = "closed"
    world.svc.vcs.get_change_request = Mock(return_value=cr)
    manager.maintain(closed=True)
    assert world.svc.state.blocks()
    assert world.svc.state.safety_rows("plan_hosts")
    assert world.svc.state.safety_rows("invalidated")
    world.svc.state.block_release(world.svc.state.blocks()[0], {**row, "who": "example-user", "at": NOW})
    manager.maintain(closed=True)
    assert world.svc.state.safety_rows("plan_hosts") == []
    assert world.svc.state.safety_rows("invalidated") == []
    assert engine.latest_plan(1, "homelab") is None
    cr.state = "opened" if world.svc.vcs_kind == "gitlab" else "open"
    world.svc.vcs.get_change_request = original_get
    world.svc.vcs.approvers = Mock(return_value=["example-reviewer"])
    before = len(world.runner.requests)
    world.command("/ferry apply homelab", **({"cid": 902} if world.svc.vcs_kind == "github" else {"nid": 902}))
    world.drain()
    assert len(world.runner.requests) == before
    world.command("/ferry plan homelab", **({"cid": 903} if world.svc.vcs_kind == "github" else {"nid": 903}))
    world.drain()
    assert len(world.runner.requests) == before + 1
    assert engine.latest_plan(1, "homelab") is not None


def test_automatic_clearing_writes_the_original_run_followup(world, tmp_path):
    from ferry import render
    from ferry.vcs.base import Note
    store = AuditStore(tmp_path / "audit.db")
    world.svc.audit = AuditSink(store, "https://example.test", "example/repo")
    row = cutoff(world, audit_id=new_run_id(NOW))
    marker = {k: row[k] for k in ("run_id", "job", "sha", "inventory")}
    marker.update(ok=True, killed_at_limit=False)
    world.svc._own_notes = Mock(return_value=[Note(1, world.svc.vcs.bot_username(),
        render.marker("apply", marker, world.svc.marker_key()))])
    world.svc.inventory_blocks.reconcile()
    assert world.svc.state.blocks() == []
    [followup] = store.followups(row["audit_id"])
    assert followup["who"] == "ferry" and followup["verified"] is True
    assert followup["reason"] == "clean trusted late result"


def test_result_is_retained_while_running_or_blocked(world):
    manager = world.svc.inventory_blocks
    row = cutoff(world)
    world.svc.state.safety_put("result", row["run_id"], {**row, "ok": True})
    world.svc.state.safety_put("running", row["run_id"], row)
    manager.maintain()
    assert world.svc.state.safety_rows("result")
    world.svc.state.safety_drop("running", row["run_id"])
    manager.maintain()
    assert world.svc.state.safety_rows("result") and world.svc.state.blocks()
    world.svc.state.block_release(row, {**row, "who": "example-user", "at": NOW})
    manager.maintain()
    assert world.svc.state.safety_rows("result") == []


def test_failed_close_marker_never_discards_plan_evidence(world):
    manager = world.svc.inventory_blocks
    manager.planned("homelab", world.sha, 1, ["example-host"])
    world.svc.state.safety_put("invalidated", "homelab:1:cut-off-run", dict(inventory="homelab", pr=1, job=23, started=NOW))
    cr = world.svc.vcs.get_change_request(1)
    cr.state = "closed"
    world.svc.vcs.get_change_request = Mock(return_value=cr)
    world.svc.vcs.post_note = Mock(side_effect=OSError("unavailable"))
    manager.maintain(closed=True)
    assert world.svc.state.safety_rows("plan_hosts")
    assert world.svc.state.safety_rows("invalidated")


def test_an_ordinary_closed_change_gets_no_comment(world):
    manager = world.svc.inventory_blocks
    manager.planned("homelab", world.sha, 1, ["example-host"])
    cr = world.svc.vcs.get_change_request(1)
    cr.state = "closed"
    world.svc.vcs.get_change_request = Mock(return_value=cr)
    world.svc.vcs.post_note = Mock()
    manager.maintain(closed=True)
    assert world.svc.state.safety_rows("plan_hosts") == []
    world.svc.vcs.post_note.assert_not_called()


def test_the_code_host_is_asked_about_closed_changes_once_an_hour(world, monkeypatch):
    world.svc.inventory_blocks.planned("homelab", world.sha, 1, ["example-host"])
    now = [NOW]
    monkeypatch.setattr(world.svc, "clock", lambda: now[0])
    world.svc._retire_at = 0.0
    asked = Mock(wraps=world.svc.vcs.get_change_request)
    monkeypatch.setattr(world.svc.vcs, "get_change_request", asked)
    for minute in range(59):
        now[0] = NOW + 60 * minute
        world.svc.recover_acks()
    assert asked.call_count == 1
    now[0] = NOW + 3600
    world.svc.recover_acks()
    assert asked.call_count == 2


def test_followup_retry_does_not_duplicate_an_already_written_entry(world, tmp_path, monkeypatch):
    store = AuditStore(tmp_path / "audit.db")
    world.svc.audit = AuditSink(store, "https://example.test", "example/repo")
    row = cutoff(world, audit_id=new_run_id(NOW))
    original = world.svc.state.safety_put
    def fail_ack(kind, key, value):
        if kind == "release" and value.get("audit_saved"):
            raise OSError("state unavailable after follow-up")
        return original(kind, key, value)
    monkeypatch.setattr(world.svc.state, "safety_put", fail_ack)
    world.svc.inventory_blocks.release(row, "example-user", "checked", verified=False)
    assert world.svc.state.blocks() == []
    assert len(store.followups(row["audit_id"])) == 1
    monkeypatch.setattr(world.svc.state, "safety_put", original)
    world.svc.inventory_blocks.maintain()
    assert len(store.followups(row["audit_id"])) == 1
    assert world.svc.state.block_audit()[0]["audit_saved"] is True


@pytest.mark.parametrize("persistent", [False, True])
def test_a_thousand_closed_changes_retire_host_and_invalidation_rows(tmp_path, persistent):
    from ferry.vcs.base import Note
    state = SQLiteState(tmp_path / "state.db") if persistent else MemoryState()
    store = AuditStore(tmp_path / "audit.db")
    notes = {}
    service = SimpleNamespace(state=state, clock=lambda: NOW, audit=AuditSink(store, "https://example.test", "example/repo"),
        settings=SimpleNamespace(job_timeout_minutes=1, executor_socket=None), marker_key=lambda: b"test-key",
        _own_notes=lambda change: notes.get(change, []))
    def post_note(change, body):
        notes.setdefault(change, []).append(Note(len(notes.get(change, []))+1, "ferry", body))
    service.vcs = SimpleNamespace(get_change_request=lambda change: SimpleNamespace(open=False), post_note=post_note)
    manager = InventoryBlocks(service)
    for index in range(1000):
        change = index + 1
        manager.planned("example", "a"*40, change, ["example-host"])
        with manager.execution("example", "a"*40, change, [], audit_id=new_run_id(NOW+index)) as execution:
            execution["result"] = RunResult(-9, timed_out=True) if index % 10 == 0 else RunResult(0)
        for row in state.blocks():
            manager.release(row, "example-user", "checked controller and hosts")
        manager.maintain(closed=True)
    assert state.blocks() == []
    assert state.safety_rows("result") == []
    assert state.safety_rows("running") == []
    assert state.safety_rows("plan_hosts") == []
    assert state.safety_rows("invalidated") == []
    assert len(state.block_audit()) == 100


def test_a_release_during_timeout_reporting_is_not_undone(world):
    with world.svc.inventory_blocks.execution("homelab", world.sha, 1, []) as execution:
        execution["record_result"](RunResult(-9, timed_out=True))
        [row] = world.svc.state.blocks()
        world.svc.inventory_blocks.release(row, "example-user", "checked finished execution")
        assert world.svc.state.blocks() == []
    assert world.svc.state.blocks() == []


def test_replaced_audit_store_cannot_prune_unarchived_release(world, tmp_path):
    store = AuditStore(tmp_path / "replacement-audit.db")
    world.svc.audit = AuditSink(store, "https://example.test", "example/repo")
    for index in range(201):
        row = dict(run_id=f"run-{index}", inventory="homelab", at=NOW+index, who="example-user",
                   reason="checked hosts", verified=True, audit_id=new_run_id(NOW+index), audit_saved=True)
        world.svc.state.safety_put("release", row["run_id"], row)
    world.svc.inventory_blocks.maintain()
    oldest = next(r for r in world.svc.state.block_audit() if r["run_id"] == "run-0")
    assert oldest["audit_saved"] is False
    assert len(world.svc.state.block_audit()) == 201
