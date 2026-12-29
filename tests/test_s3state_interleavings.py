"""Fine-grained schedules drive real methods, not a duplicate lease algorithm.

Queue, snapshot, send, answer, check and spawn have separate scheduling points.
The five directed schedules are regression oracles for the reviewed draft. A
random mode below changes clocks, switch order and failure points; failures
include their seed and trace. Threads use events, never shared SQLite handles.
"""
import sqlite3
import threading

import pytest

import ferry.s3state as module
from test_s3state import Clock, S3State, add, database, setup, successor, values


class Worker:
    def __init__(self, function):
        self.done = threading.Event()
        self.error = None
        def run():
            try:
                function()
            except Exception as error:
                self.error = error
            finally:
                self.done.set()
        self.thread = threading.Thread(target=run)
        self.thread.start()

    def join(self):
        self.thread.join(5)
        assert not self.thread.is_alive(), "scheduler left a thread blocked"
        if self.error:
            raise self.error


def test_known_clock_drift_check_and_spawn():
    store, slow, db, first = setup()
    fast = Clock()
    second = S3State(store, clock=fast)
    target = database()
    assert not second.acquire(target)
    # Slow owner at 90%, fast observer at 110%. These are independent clocks.
    real = 54.54
    slow.now, fast.now = real * .9, real * 1.1
    receipt = first.save(db)
    checked = first.may_start_apply(receipt)
    # Check and spawn are distinct: one real second is within the supported
    # four-second pause. A successor can claim during that pause.
    spawn = real + 1
    slow.now, fast.now = spawn * .9, spawn * 1.1
    assert second.acquire(target)
    other_receipt = second.save(target)
    assert not (checked and second.may_start_apply(other_receipt)), (
        "delayed old spawn overlaps successor", real, spawn)


def test_known_snapshot_reverse_queue(monkeypatch):
    store, clock, db, first = setup()
    add(db, 1)
    captured, answer = threading.Event(), threading.Event()
    original = module._snapshot
    calls = 0
    def snapshot(source):
        nonlocal calls
        raw = original(source)
        calls += 1
        if calls == 1:
            captured.set()
            assert answer.wait(5)
        return raw
    monkeypatch.setattr(module, "_snapshot", snapshot)
    older = Worker(lambda: first.save(db))
    assert captured.wait(5)
    add(db, 2)
    newer = Worker(lambda: first.save(db))
    # On the broken draft newer answers before older has enqueued. The repaired
    # module instead queues newer behind the in-progress ordered snapshot.
    newer.done.wait(.2)
    answer.set()
    older.join()
    newer.join()
    loaded, _ = successor(store, clock)
    assert values(loaded) == {1, 2}, "confirmed second fact disappeared"


def test_known_restore_failure_is_terminal(tmp_path):
    store, clock, db, first = setup()
    add(db, 42)
    first.save(db)
    first.release()
    path = tmp_path / "readonly.sqlite"
    sqlite3.connect(path).close()
    def readonly():
        return sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)
    second = S3State(store, clock=clock)
    with pytest.raises(module.InvalidState):
        second.acquire(readonly)
    before = len(store.writes)
    with pytest.raises(module.Fenced):
        second.renew()
    assert len(store.writes) == before
    assert not second.may_start()
    with pytest.raises(module.Fenced):
        second.acquire(database())


def test_known_renewal_does_not_wait_for_state(monkeypatch):
    store, clock, db, first = setup()
    sent, answer = threading.Event(), threading.Event()
    original = store.replace
    def replace(key, body, etag):
        if key == "state":
            sent.set()
            assert answer.wait(5)
        return original(key, body, etag)
    monkeypatch.setattr(store, "replace", replace)
    saving = Worker(lambda: first.save(db))
    assert sent.wait(5)
    renewing = Worker(first.renew)
    completed = renewing.done.wait(.2)
    answer.set()
    saving.join()
    renewing.join()
    assert completed, "lease renewal waited behind a state save"


def test_known_unresolved_state_stays_closed_after_renewal():
    store, clock, db, first = setup()
    store.fault = "before"
    with pytest.raises(module.Away):
        first.save(db)
    assert not first.may_start()
    first.renew()
    assert not first.may_start(), "renewal reopened unresolved state"


def test_renewal_retry_uses_first_send():
    store, clock, db, first = setup()
    clock.now = 10
    store.fault = "after"  # sent, landed, answer lost
    with pytest.raises(module.Away):
        first.renew()
    clock.now = 49
    first.renew()  # answer recovered for that same save, not a new send
    assert first.may_start()
    clock.now = 50
    assert not first.may_start(), "retry confirmation restarted owner validity"


def test_observation_starts_at_read_answer(monkeypatch):
    store, clock, db, first = setup()
    observer = Clock()
    other = S3State(store, clock=observer)
    target = database()
    original = store.get
    trace = []
    def delayed_read(key):
        trace.append("read")
        value = original(key)
        if key == "lease" and len(trace) == 1:
            observer.now += 60
        trace.append("answered")
        return value
    monkeypatch.setattr(store, "get", delayed_read)
    assert not other.acquire(target), trace
    observer.now = 119.99
    assert not other.acquire(target), trace
    observer.now = 120
    assert other.acquire(target), trace


def test_running_save_retry_does_not_refresh_receipt():
    store, clock, db, first = setup()
    store.fault = "after"
    with pytest.raises(module.Away):
        first.save(db)
    clock.now += 4
    first.renew()  # Keep lease validity from masking a stale receipt.
    # The implementation resolves the old save, then takes another snapshot;
    # only that NEW save may grant a fresh receipt. Its send is forced slow too.
    original = store.replace
    def delayed(key, body, etag):
        answer = original(key, body, etag)
        if key == "state":
            clock.now += 4
        return answer
    store.replace = delayed
    receipt = first.save(db)
    assert not first.may_start_apply(receipt)


def test_linux_clock_includes_suspend(monkeypatch):
    calls = []
    monkeypatch.setattr(module.time, "CLOCK_BOOTTIME", 7, raising=False)
    monkeypatch.setattr(module.time, "clock_gettime", lambda kind: calls.append(kind) or 100)
    clock = module.continuous_clock()
    assert clock() == 100
    assert calls == [7]


def test_new_instance_never_recovers_owner_id():
    store, clock, db, first = setup()
    second = S3State(store, clock=clock)
    third = S3State(store, clock=clock)
    assert len({first.owner, second.owner, third.owner}) == 3


@pytest.mark.parametrize("operation", ["initialize", "acquire"])
def test_garage_conditions_ignored_are_refused(operation):
    from test_s3state import FakeS3
    store = FakeS3()
    store.ignore_conditions = True
    owner = S3State(store, clock=Clock())
    with pytest.raises(module.Away, match="conditional-write"):
        getattr(owner, operation)(database())
    assert not store.objects
    assert not owner.may_start()


def test_ten_second_pause_requires_forty_second_validity():
    store, slow, db, first = setup()
    fast = Clock()
    second = S3State(store, clock=fast)
    target = database()
    assert not second.acquire(target)
    slow.now, fast.now = 49.9 * .9, 49.9 * 1.1
    receipt = first.save(db)
    checked = first.may_start_apply(receipt)
    # A ten-second-delayed spawn would occur at 59.9, after this successor.
    slow.now, fast.now = 55 * .9, 55 * 1.1
    assert second.acquire(target)
    assert not checked, "45s owner validity does not leave a ten-second gap"


def test_snapshot_factory_errors_are_sanitized():
    store, clock, db, first = setup()
    def bad_source():
        raise RuntimeError("private connection text")
    with pytest.raises(module.InvalidState) as error:
        first.save(bad_source)
    assert "private" not in str(error.value)
    assert not first.may_start()


def test_guard_samples_lease_and_receipt_at_one_instant():
    store, clock, db, first = setup()
    clock.now = 39.99
    receipt = first.save(db)
    calls = []
    def preempted_clock():
        calls.append("sample")
        return 39.99 if len(calls) == 1 else 42.69
    first.clock = preempted_clock
    assert first.may_start_apply(receipt)
    assert calls == ["sample"], "guard preemption must not add a second timing origin"


@pytest.mark.parametrize("key", ["state", "lease"])
def test_lost_rereads_before_terminal_classification(monkeypatch, key):
    from ferry.s3store import LOST
    store, clock, db, first = setup()
    original = store.replace
    reads = []
    original_get = store.get
    def get(name):
        reads.append(name)
        return original_get(name)
    def lost(name, body, etag):
        if name == key:
            original(name, body, etag)  # It landed, but a later own save won.
            return LOST
        return original(name, body, etag)
    monkeypatch.setattr(store, "get", get)
    monkeypatch.setattr(store, "replace", lost)
    with pytest.raises(module.Fenced) as error:
        first.save(db) if key == "state" else first.renew()
    assert key in reads
    assert error.value.reason == "self-conflict"
    assert not first.may_start()


def test_lost_read_failure_retries_read_not_another_put(monkeypatch):
    from ferry.s3store import LOST, StoreError
    store, clock, db, first = setup()
    calls = []
    original_get = store.get
    def lost(name, body, etag):
        calls.append("put")
        return LOST
    def unreadable(name):
        if name == "state":
            raise StoreError("unavailable")
        return original_get(name)
    monkeypatch.setattr(store, "replace", lost)
    monkeypatch.setattr(store, "get", unreadable)
    with pytest.raises(module.Away):
        first.save(db)
    first.renew = lambda: None
    assert not first.may_start()
    monkeypatch.setattr(store, "get", original_get)
    with pytest.raises(module.Fenced):
        first.save(db)
    assert calls == ["put"]


def test_write_refusal_preserves_transport_save(monkeypatch):
    from ferry.s3store import Save, WriteRefused
    store, clock, db, first = setup()
    saves = []
    original = store.replace
    def refuse(key, body, etag):
        save = Save(key, body, ("replace", etag), "refused-id")
        saves.append(save)
        raise WriteRefused(save)
    monkeypatch.setattr(store, "replace", refuse)
    with pytest.raises(module.Away) as error:
        first.save(db)
    assert error.value.reason == "refused"
    assert "private" not in str(error.value)
    monkeypatch.setattr(store, "replace", original)
    first.save(db)
    assert any(write is saves[0] for write in store.writes)


def test_acquire_classifies_retained_lost_before_readiness(monkeypatch):
    from ferry.s3store import LOST, StoreError
    store, clock, db, first = setup()
    original = store.get
    monkeypatch.setattr(store, "replace", lambda *args: LOST)
    def failed_read(key):
        raise StoreError("unavailable")
    monkeypatch.setattr(store, "get", failed_read)
    with pytest.raises(module.Away):
        first.save(db)
    monkeypatch.setattr(store, "get", original)
    with pytest.raises(module.Fenced) as error:
        first.acquire(db)
    assert error.value.reason == "self-conflict"


@pytest.mark.parametrize("lost_key", ["state", "lease"])
def test_retained_lost_blocks_other_ownership_put(monkeypatch, lost_key):
    from ferry.s3store import LOST, StoreError
    store, clock, db, first = setup()
    calls = []
    original_get = store.get
    def lost(key, body, etag):
        calls.append(key)
        return LOST
    def unavailable(key):
        if key == lost_key:
            raise StoreError("unavailable")
        return original_get(key)
    monkeypatch.setattr(store, "replace", lost)
    monkeypatch.setattr(store, "get", unavailable)
    with pytest.raises(module.Away):
        first.save(db) if lost_key == "state" else first.renew()
    monkeypatch.setattr(store, "get", original_get)
    with pytest.raises(module.Fenced):
        first.renew() if lost_key == "state" else first.save(db)
    assert calls == [lost_key], "cross-key write skipped unresolved Lost classification"


def test_takeover_preserves_repeated_confirmed_old_owner_saves(monkeypatch):
    store, clock, db, first = setup()
    second = S3State(store, clock=clock)
    target = database()
    assert not second.acquire(target)
    clock.now += 60
    original = store.replace
    conflicts = []
    def interleave(key, body, etag):
        if key == "state" and module._decode(body)[0]["writer"] == second.owner and len(conflicts) < 4:
            fact = 100 + len(conflicts)
            conflicts.append(fact)
            add(db, fact)
            first.save(db)  # Still allowed before the new epoch fence lands.
            clock.now += 11
        return original(key, body, etag)
    monkeypatch.setattr(store, "replace", interleave)
    assert second.acquire(target)
    assert values(target) == set(conflicts) == {100, 101, 102, 103}
    assert second._deadline > clock.now, "fencing retries did not renew the lease"
    with pytest.raises(module.Fenced):
        first.save(db)


@pytest.mark.parametrize("fault", ["read", "write"])
def test_audit_failure_does_not_close_confirmed_running_receipt(monkeypatch, fault):
    from ferry.s3store import StoreError
    store, clock, db, first = setup()
    receipt = first.save(db)
    before = (first._deadline, first._state_etag, first._lease_etag)
    if fault == "read":
        monkeypatch.setattr(store, "versions", lambda key: (_ for _ in ()).throw(StoreError("away")))
    else:
        store.fault = "before"
    with pytest.raises(module.Away):
        first.write_run("result", b"result finished")
    assert (first._deadline, first._state_etag, first._lease_etag) == before
    assert first.may_start_apply(receipt)
    assert first._records == {"runs/result": b"result finished"}


def test_merely_queued_save_keeps_confirmed_running_receipt_usable():
    store, clock, db, first = setup()
    add(db, 31)  # The confirmed running-row stand-in must remain durable.
    receipt = first.save(db)
    add(db, 32)  # A later webhook has committed but its snapshot is not sent.
    with first._lock("state"):
        queued = Worker(lambda: first.save(db))
        with first._condition:
            assert first._condition.wait_for(lambda: first._sequence > receipt.sequence, timeout=5)
        usable = first.may_start_apply(receipt)
    queued.join()
    assert usable, "a merely queued save invalidated an already confirmed running row"


@pytest.mark.parametrize("separate", [False, True])
def test_audit_add_never_uses_strict_create_or_probe(monkeypatch, separate):
    from test_s3state import FakeS3
    store, clock, db, first = setup()
    audit = FakeS3() if separate else store
    first.run_store = audit
    def forbidden(*args):
        raise AssertionError("audit must not require strict create or probe")
    monkeypatch.setattr(audit, "create", forbidden)
    monkeypatch.setattr(audit, "probe", forbidden)
    first.write_run("add-only", b"finished add-only")
    first.write_followup("add-only", "independent-followup", b"followup add-only")
    assert first.read_run("add-only").body == b"finished add-only"


def test_sent_save_leaves_a_confirmed_running_receipt_good(monkeypatch):
    """The row is in S3 and the lease covers the start: neither depends on what comes of another save."""
    store, clock, db, first = setup()
    receipt = first.save(db)
    sent, answer = threading.Event(), threading.Event()
    original = store.replace
    def delayed(key, body, etag):
        if key == "state":
            sent.set()
            assert answer.wait(5)
        return original(key, body, etag)
    monkeypatch.setattr(store, "replace", delayed)
    saving = Worker(lambda: first.save(db))
    assert sent.wait(5)
    usable = first.may_start_apply(receipt)
    clock.now += first.VALID
    expired = first.may_start()
    answer.set()
    saving.join()
    assert usable and not expired


@pytest.mark.parametrize("key", ["state", "lease"])
def test_a_lost_write_closes_the_start_before_it_is_looked_into(monkeypatch, key):
    """Somebody else wrote it, against all clocks. Reading who it was takes time, and nothing may start meanwhile."""
    store, clock, db, first = setup()
    current = store.get(key)
    store.replace(key, current.body + b" ", current.etag)
    asked, answer = threading.Event(), threading.Event()
    original = store.get
    def slowly(name):
        asked.set()
        assert answer.wait(5)
        return original(name)
    monkeypatch.setattr(store, "get", slowly)
    writing = Worker(first.renew if key == "lease" else lambda: first.save(db))
    assert asked.wait(5)
    during = first.may_start()
    answer.set()
    writing.done.wait(5)
    assert not during and first.clock() < first._deadline


@pytest.mark.parametrize("fault", ["before", "late"])
@pytest.mark.parametrize("key", ["state", "lease"])
def test_a_write_in_doubt_closes_the_start_while_it_is_tried_again(monkeypatch, key, fault):
    store, clock, db, first = setup()
    write = first.renew if key == "lease" else lambda: first.save(db)
    store.fault = fault
    with pytest.raises(module.Away):
        write()
    if key == "state":
        first.renew()  # the lease is good again, the save isn't
    assert not first.may_start()
    asked, answer = threading.Event(), threading.Event()
    original = store.retry
    def slowly(save):
        asked.set()
        assert answer.wait(5)
        return original(save)
    monkeypatch.setattr(store, "retry", slowly)
    again = Worker(write)
    assert asked.wait(5)
    during = first.may_start()
    answer.set()
    again.join()
    assert not during and first.may_start()


def test_missing_bucket_never_looks_like_uninitialized_state(monkeypatch):
    from ferry.s3store import StoreError
    store, clock, db, first = setup()
    second = S3State(store, clock=clock)
    def missing(key):
        raise StoreError("S3 bucket missing", 404, "NoSuchBucket")
    monkeypatch.setattr(store, "get", missing)
    before = len(store.writes)
    with pytest.raises(module.Away):
        second.acquire(db)
    assert not second.may_start()
    assert len(store.writes) == before
