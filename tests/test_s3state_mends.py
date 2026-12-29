"""Regression oracles for lease, snapshot, queue and immutable-result failures."""
from contextlib import closing
import json
import sqlite3
import threading
import zlib

import pytest

from ferry.s3state import Away, Fenced, InvalidState, S3State
from ferry.s3store import LOST, Object, StoreError
from test_s3state import Clock, FakeS3, add, database, setup, values
from test_s3state_interleavings import Worker


def test_failed_release_never_reopens_old_owner():
    store, clock, db, first = setup()
    store.fault = "before"
    with pytest.raises(Away):
        first.release()
    try:
        first.renew()
    except Away:
        pass
    receipt = first.save(db)
    second, target = S3State(store, clock=clock), database()
    if not second.acquire(target):
        clock.now += 60
        assert second.acquire(target)
    assert not (first.may_start_apply(receipt) and second.may_start_apply(second.save(target)))


@pytest.mark.parametrize("operation", ["save", "initialize"])
def test_missing_database_never_created_or_saved(tmp_path, operation):
    store, clock, db, first = setup()
    node = first if operation == "save" else S3State(FakeS3(), clock=clock)
    missing = tmp_path / "missing.sqlite"
    with pytest.raises(InvalidState):
        getattr(node, operation)(missing)
    assert not missing.exists(), "a mistyped input must not create a database"


def test_incompatible_state_does_not_claim_lease():
    store, clock, db, first = setup()
    first.release()
    before = store.objects["lease"]
    value = json.loads(zlib.decompress(store.objects["state"].body))
    value["version"] = 2
    store.objects["state"] = Object(zlib.compress(json.dumps(value).encode()), "future-state")
    with pytest.raises(InvalidState):
        S3State(store, clock=clock).acquire(database())
    assert store.objects["lease"] == before


def test_save_returns_after_own_snapshot_not_later_queued_save(monkeypatch):
    store, clock, db, first = setup()
    add(db, 1)
    entered_first, allow_first = threading.Event(), threading.Event()
    entered_second, allow_second = threading.Event(), threading.Event()
    original = store.replace
    count = 0
    def replace(key, body, etag):
        nonlocal count
        if key == "state":
            count += 1
            if count == 1:
                entered_first.set()
                assert allow_first.wait(5)
            elif count == 2:
                entered_second.set()
                assert allow_second.wait(5)
        return original(key, body, etag)
    monkeypatch.setattr(store, "replace", replace)
    older = Worker(lambda: first.save(db))
    newer = None
    try:
        assert entered_first.wait(5)
        add(db, 2)
        newer = Worker(lambda: first.save(db))
        with first._condition:
            assert first._condition.wait_for(lambda: first._sequence == 2, 5)
        allow_first.set()
        assert entered_second.wait(5)
        assert older.done.wait(.3), "confirmed caller waited for a newer save"
    finally:
        allow_first.set()
        allow_second.set()
        older.join()
        if newer:
            newer.join()


def test_flush_results_continues_after_conflicting_record():
    store, clock, db, first = setup()
    first.write_run("bad", b"original")
    first._records["runs/bad"] = b"conflicting"
    first._records["runs/good"] = b"good"
    with pytest.raises(InvalidState):
        first.flush_results()
    record = first.read_run("good")
    assert record is not None and record.body == b"good"
    assert first._records["runs/bad"] == b"conflicting"


def test_renewal_does_not_reclassify_already_settled_fence_race(monkeypatch):
    store, clock, source, old = setup()
    target, candidate = database(), S3State(store, clock=clock)
    assert not candidate.acquire(target)
    clock.now = 60
    fence_lost, renewal_read, state_fenced = threading.Event(), threading.Event(), threading.Event()
    allow_renewal_read = threading.Event()
    original_replace, original_get = store.replace, store.get
    state_puts = 0
    def replace(key, body, etag):
        nonlocal state_puts
        if key == "state":
            state_puts += 1
            if state_puts == 1:
                return LOST
            result = original_replace(key, body, etag)
            state_fenced.set()
            return result
        return original_replace(key, body, etag)
    def get(key):
        if key == "state" and getattr(threading.current_thread(), "renewal_probe", False):
            renewal_read.set()
            assert allow_renewal_read.wait(5)
        return original_get(key)
    original_classify = candidate._classify_lost
    def classify(key):
        if not getattr(threading.current_thread(), "renewal_probe", False):
            fence_lost.set()
            assert renewal_read.wait(5)
        return original_classify(key)
    monkeypatch.setattr(store, "replace", replace)
    monkeypatch.setattr(store, "get", get)
    monkeypatch.setattr(candidate, "_classify_lost", classify)
    acquired = []
    taking = Worker(lambda: acquired.append(candidate.acquire(target)))
    renewing = None
    try:
        assert fence_lost.wait(5)
        def renew():
            threading.current_thread().renewal_probe = True
            candidate.renew()  # Deliberately no renew_due guard.
        renewing = Worker(renew)
        assert state_fenced.wait(5)
        allow_renewal_read.set()
    finally:
        allow_renewal_read.set()
        taking.thread.join(5)
        if renewing:
            renewing.thread.join(5)
    assert not taking.thread.is_alive()
    assert renewing is not None and not renewing.thread.is_alive()
    assert taking.error is None
    assert renewing.error is None
    assert acquired == [True]
    assert candidate.may_start()


def test_partial_setup_has_safe_operator_guidance(monkeypatch):
    store = FakeS3()
    original_create = store.create
    def create(key, body):
        if key == "lease":
            raise StoreError("simulated failed lease setup")
        return original_create(key, body)
    monkeypatch.setattr(store, "create", create)
    with pytest.raises(Away):
        S3State(store, clock=Clock()).initialize(database())
    monkeypatch.setattr(store, "create", original_create)
    before = store.objects["state"]
    with pytest.raises((Fenced, InvalidState), match="new.*bucket"):
        S3State(store, clock=Clock()).initialize(database())
    assert store.objects["state"] == before
    assert store.get("lease") is None


def test_wal_confirmed_snapshot_is_restorable(tmp_path):
    store, clock, db, first = setup()
    path = tmp_path / "wal.sqlite"
    with closing(sqlite3.connect(path)) as source:
        assert source.execute("pragma journal_mode=wal").fetchone() == ("wal",)
        source.execute("create table facts (value integer primary key)")
        source.execute("insert into facts values (42)")
        source.commit()
        first.save(path)
        first.release()
        successor, target = S3State(store, clock=clock), database()
        assert successor.acquire(target), "a confirmed snapshot must restore"
        assert values(target) == {42}


def test_retained_snapshot_is_not_a_receipt_for_new_changes():
    store, clock, db, first = setup()
    add(db, 1)
    store.fault = "before"
    with pytest.raises(Away):
        first.save(db)
    add(db, 2)
    receipt = first.save(db)
    first.renew()
    assert first.may_start_apply(receipt)
    first.release()
    target = database()
    assert S3State(store, clock=clock).acquire(target)
    assert values(target) == {1, 2}, "confirmed new changes were not in S3"


def test_waiting_save_requires_its_entire_sequence(monkeypatch):
    store, clock, db, first = setup()
    add(db, 1)
    entered, answer = threading.Event(), threading.Event()
    original = store.replace
    calls = 0
    def replace(key, body, etag):
        nonlocal calls
        if key == "state":
            calls += 1
            if calls == 1:
                entered.set()
                assert answer.wait(5)
        return original(key, body, etag)
    monkeypatch.setattr(store, "replace", replace)
    older = Worker(lambda: first.save(db))
    newer = None
    try:
        assert entered.wait(5)
        add(db, 2)
        newer = Worker(lambda: first.save(db))
        with first._condition:
            assert first._condition.wait_for(lambda: first._sequence == 2, 5)
        answer.set()
        older.join()
        newer.join()
    finally:
        answer.set()
        older.join()
        if newer:
            newer.join()
    first.release()
    target = database()
    assert S3State(store, clock=clock).acquire(target)
    assert values(target) == {1, 2}, "waiting caller acknowledged one sequence early"


def test_successful_release_is_permanently_fenced():
    store, clock, db, first = setup()
    first.release()
    before = len(store.writes)
    for action in (first.renew, lambda: first.save(db), lambda: first.acquire(db)):
        with pytest.raises(Fenced):
            action()
    assert len(store.writes) == before


def test_existing_owned_setup_never_recommends_unqualified_reinitialization():
    store, clock, db, first = setup()
    add(db, 42)
    first.save(db)
    before = dict(store.objects)
    with pytest.raises(Fenced) as error:
        S3State(store, clock=clock).initialize(database())
    message = str(error.value)
    assert "only if" in message and "never owned" in message
    assert "otherwise" in message and "trusted-state recovery" in message
    assert store.objects == before

def test_a_record_refused_for_good_does_not_hold_up_the_others(monkeypatch):
    store, clock, db, first = setup()
    first._records["runs/too-large"], first._records["runs/good"] = b"large", b"good"
    record = first._record

    def refused(key, body):
        if key == "runs/too-large":
            raise Away("refused")
        return record(key, body)

    monkeypatch.setattr(first, "_record", refused)
    for _ in range(2):
        with pytest.raises(Away):
            first.flush_results()
    assert first.read_run("good").body == b"good"
    assert list(first._records) == ["runs/too-large"]  # kept, and tried again


def test_wal_snapshot_needs_no_file(tmp_path, monkeypatch):
    """The state never lies readable in a temp folder, and an unwritable one doesn't stop saves."""
    source = tmp_path / "source.sqlite"
    with closing(sqlite3.connect(source)) as connection:
        connection.execute("pragma journal_mode=wal")
        connection.execute("create table kept (value)")
        connection.execute("insert into kept values (7)")
        connection.commit()
        store, clock, db, first = setup()

        def unwritable(*args, **kwargs):
            raise PermissionError("no temporary directory")

        with monkeypatch.context() as patch:
            patch.setattr("tempfile.mkdtemp", unwritable)
            first.save(source)
        assert connection.execute("pragma journal_mode").fetchone() == ("wal",)  # the live file is untouched
    target = tmp_path / "restored.sqlite"
    clock.now += 60
    second = S3State(store, clock=clock)
    assert not second.acquire(target)
    clock.now += 60
    assert second.acquire(target)
    with closing(sqlite3.connect(target)) as connection:
        assert connection.execute("select value from kept").fetchall() == [(7,)]
