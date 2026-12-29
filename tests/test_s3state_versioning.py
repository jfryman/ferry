"""State-only versioning policy and renewal-independent live checks."""
import threading

import pytest

import ferry.s3state as module
from ferry.s3store import StoreError, Unreachable
from test_s3state import Clock, FakeS3, S3State, database, setup


@pytest.mark.parametrize("operation", ["initialize", "acquire"])
@pytest.mark.parametrize("status", ["enabled", "suspended"])
def test_enabled_bucket_refused_before_any_write(operation, status):
    store = FakeS3()
    store.versioning = lambda: status
    state = S3State(store, clock=Clock())
    with pytest.raises(module.UnsafeStateBucket, match="versioning/object lock"):
        getattr(state, operation)(database())
    assert store.writes == []
    assert not state.may_start()


def test_only_off_allowed():
    store = FakeS3()
    store.versioning = lambda: "off"
    state = S3State(store, clock=Clock())
    db = database()
    state.initialize(db)
    assert state.acquire(db)


def test_setup_does_not_cache_permission_for_later_claim():
    store = FakeS3()
    store.versioning = lambda: "off"
    state = S3State(store, clock=Clock())
    db = database()
    state.initialize(db)
    before = len(store.writes)
    store.versioning = lambda: "enabled"
    with pytest.raises(module.UnsafeStateBucket):
        state.acquire(db)
    assert len(store.writes) == before


def test_unknown_versioning_refused_with_permission_hint():
    store = FakeS3()
    store.versioning = lambda: (_ for _ in ()).throw(StoreError("invalid response", 403, "AccessDenied"))
    with pytest.raises(module.UnsafeStateBucket, match="s3:GetBucketVersioning"):
        S3State(store, clock=Clock()).acquire(database())
    assert not store.writes


def test_unreachable_versioning_is_away():
    store = FakeS3()
    store.versioning = lambda: (_ for _ in ()).throw(Unreachable("unreachable"))
    with pytest.raises(module.Away):
        S3State(store, clock=Clock()).initialize(database())
    assert not store.writes


def test_live_versioning_closes_permanently_without_blocking_renewal(caplog):
    store, clock, db, state = setup()
    receipt = state.save(db)
    entered, finish = threading.Event(), threading.Event()
    def hanging():
        entered.set()
        assert finish.wait(5)
        return "enabled"
    store.versioning = hanging
    clock.now = 60
    state.renew()
    assert entered.wait(2)
    assert state._deadline == 100
    # A second renewal must not wait for the configuration request.
    clock.now = 70
    state.renew()
    assert state._deadline == 110
    finish.set()
    state._versioning_thread.join(2)
    assert not state._versioning_thread.is_alive()
    assert state.versioning_status == "enabled"
    assert not state.may_start()
    assert not state.may_start_apply(receipt)
    state.save(db)  # Existing work must remain persistable.
    for now, status in ((130, "suspended"), (190, "off")):
        store.versioning = lambda: status
        clock.now = now
        state.renew()
        state._versioning_thread.join(2)
        assert state.versioning_status == status
        assert not state.may_start()
        assert not state.may_start_apply(state.save(db))
    errors = [record for record in caplog.records if record.levelname == "ERROR"]
    assert len(errors) == 3


def test_live_failed_looks_keep_last_value_and_log_once(caplog):
    store, clock, db, state = setup()
    store.versioning = lambda: (_ for _ in ()).throw(StoreError("secret-body"))
    for now in (60, 120):
        clock.now = now
        state.renew()
        state._versioning_thread.join(2)
        assert state.may_start()
    assert state.versioning_status == "off"
    assert len(caplog.records) == 1
    assert "secret-body" not in caplog.text


@pytest.mark.parametrize("status", ["enabled", "suspended"])
def test_any_non_off_answer_latches_starts_closed(status):
    store, clock, db, state = setup()
    store.versioning = lambda: status
    state._look_versioning()
    store.versioning = lambda: "off"
    state._look_versioning()
    state.renew()
    assert state.versioning_status == "off"
    assert not state.may_start()
    assert not state.may_start_apply(state.save(db))


@pytest.mark.parametrize("operation", ["initialize", "acquire"])
@pytest.mark.parametrize("answer", ["enabled", "suspended", "unreadable"])
def test_post_write_look_is_terminal_before_ownership(operation, answer):
    store = FakeS3()
    db = database()
    if operation == "acquire":
        original = S3State(store, clock=Clock())
        original.initialize(db)
        assert original.acquire(db)
        original.release()
    state = S3State(store, clock=Clock())
    original_send = store._send
    changed = False
    target = "lease" if operation == "initialize" else "state"
    def send(save):
        nonlocal changed
        result = original_send(save)
        if save.key == target:
            changed = True
        return result
    def versioning():
        if not changed:
            return "off"
        if answer == "unreadable":
            raise Unreachable("not a public response body")
        return answer
    store._send, store.versioning = send, versioning
    with pytest.raises(module.Fenced, match="never-versioned"):
        getattr(state, operation)(db)
    assert not state.may_start()
    assert not state.may_start_apply(None)
    before = len(store.writes)
    for action in (state.renew, state.release, lambda: state.save(db),
                   lambda: state.acquire(db), lambda: state.initialize(db)):
        with pytest.raises(module.Fenced):
            action()
    assert len(store.writes) == before
