"""Callers can bound local unsaved audit bodies without deleting remote data."""
from collections import deque

import pytest

from ferry.s3state import Away, InvalidState
from ferry.s3store import Undecided
from test_s3state import setup


def test_ten_thousand_failed_records_with_fifty_retained_stay_bounded(monkeypatch):
    store, clock, db, state = setup()
    def failed(save):
        raise Undecided(save)
    monkeypatch.setattr(store, "_send", failed)
    retained = deque()
    for number in range(10000):
        run_id = f"run-{number}"
        with pytest.raises(Away):
            state.write_run(run_id, f"{run_id}:".encode() + b"x" * 1024)
        retained.append("runs/" + run_id)
        if len(retained) > 50:
            state.forget_record(retained.popleft())
        assert len(state._records) <= 50
        assert len(state._ops) <= 50
        assert len(state._locks) <= 2
        assert not state._lock_users
    assert set(state._records) == set(retained)
    assert set(state._ops) == set(retained)
    monkeypatch.undo()
    state.flush_results()
    assert not state._records and not state._ops
    assert len(state._locks) <= 2


def test_forgetting_unresolved_write_may_still_land():
    store, clock, db, state = setup()
    store.fault = "late"
    with pytest.raises(Away):
        state.write_run("late-run", b"late-run:result")
    state.forget_record("runs/late-run")
    state.forget_record("runs/late-run")  # Idempotent, including unknown keys.
    assert not state._records and not state._ops
    store.land()
    assert state.read_run("late-run").body == b"late-run:result"
    state.write_run("late-run", b"late-run:result")


def test_forget_followup_and_preserve_other_records():
    store, clock, db, state = setup()
    for number in (0, 1):
        store.fault = "before"
        with pytest.raises(Away):
            state.write_followup("run", number, f"run:{number}".encode())
    state.forget_record("followups/run/0")
    assert set(state._records) == {"followups/run/1"}
    assert set(state._ops) == {"followups/run/1"}
    state.flush_results()
    assert store.get("followups/run/0") is None
    assert store.get("followups/run/1").body == b"run:1"


@pytest.mark.parametrize("key", ["lease", "state", "runs/", "runs/a/b", "followups/a/-1", "followups/a/b!", None])
def test_forget_cannot_discard_ownership_or_invalid_keys(key):
    store, clock, db, state = setup()
    store.fault = "before"
    with pytest.raises(Away):
        state.renew()
    before = dict(state._ops)
    with pytest.raises(InvalidState):
        state.forget_record(key)
    assert state._ops == before


def test_flush_cannot_resurrect_a_forgotten_record(monkeypatch):
    import threading
    from test_s3state_interleavings import Worker
    store, clock, db, state = setup()
    for run_id in ("a", "b"):
        store.fault = "before"
        with pytest.raises(Away):
            state.write_run(run_id, run_id.encode())
    entered, answer = threading.Event(), threading.Event()
    original_versions, original_send = store.versions, store._send
    calls = []
    def versions(key):
        if key == "runs/a":
            entered.set()
            assert answer.wait(5)
        return original_versions(key)
    def send(save):
        calls.append(save.key)
        if save.key == "runs/b":
            raise Undecided(save)
        return original_send(save)
    monkeypatch.setattr(store, "versions", versions)
    monkeypatch.setattr(store, "_send", send)
    flushing = Worker(state.flush_results)
    try:
        assert entered.wait(5)
        state.forget_record("runs/b")
        assert "runs/b" not in state._records
        assert "runs/b" not in state._ops
    finally:
        answer.set()
        flushing.thread.join(5)
    assert not flushing.thread.is_alive()
    assert "runs/b" not in calls, "flush sent a record after forgetting won its lock"
    assert "runs/b" not in state._records and "runs/b" not in state._ops
    assert flushing.error is None


def test_forget_independently_identified_service_followup():
    store, clock, db, state = setup()
    store.fault = "before"
    with pytest.raises(Away):
        state.write_followup("run", "01SERVICE", b"pending")
    state.forget_record("followups/run/01SERVICE")
    assert not state._records and not state._ops
    state.flush_results()
    assert store.get("followups/run/01SERVICE") is None
