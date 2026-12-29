"""Lease observations never wait for transport or infer unconfirmed ownership."""
import threading

import pytest

from ferry.s3state import Away, S3State
from test_s3state import Clock, database, setup
from test_s3state_interleavings import Worker


def test_long_standby_observation_starts_at_claim():
    store, clock, db, first = setup()
    candidate = S3State(store, clock=clock)
    target = database()
    clock.now = 5000
    assert candidate.confirmed_at is None
    assert not candidate.lease_over()
    assert not candidate.acquire(target)
    clock.now = 5060
    assert candidate.acquire(target)
    assert candidate.confirmed_at == 5060
    with pytest.raises(AttributeError):
        candidate.confirmed_at = 0
    clock.now = 5119.99
    assert not candidate.lease_over()
    clock.now = 5120
    assert candidate.lease_over()


def test_uncertain_renewal_preserves_last_confirmation_and_first_send():
    store, clock, db, first = setup()
    assert first.confirmed_at == 0
    clock.now = 10
    store.fault = "before"
    with pytest.raises(Away):
        first.renew()
    assert first.confirmed_at == 0
    clock.now = 15
    first.renew()
    assert first.confirmed_at == 10
    clock.now = 70
    assert first.lease_over()


def test_failed_release_and_closed_gate_preserve_confirmation():
    store, clock, db, first = setup()
    clock.now = 10
    first.renew()
    clock.now = 11
    store.fault = "before"
    with pytest.raises(Away):
        first.release()
    assert not first.may_start()
    assert first.confirmed_at == 10
    clock.now = 70
    assert first.lease_over()


def test_hanging_lease_put_never_blocks_observation(monkeypatch):
    store, clock, db, first = setup()
    entered, answer = threading.Event(), threading.Event()
    original = store.replace
    def replace(key, body, etag):
        if key == "lease":
            entered.set()
            assert answer.wait(5)
        return original(key, body, etag)
    monkeypatch.setattr(store, "replace", replace)
    clock.now = 10
    renewing = Worker(first.renew)
    observer = None
    seen = []
    try:
        assert entered.wait(5)
        clock.now = 60
        observer = Worker(lambda: seen.append((first.confirmed_at, first.lease_over())))
        assert observer.done.wait(.5), "observation waited for gateway I/O"
        assert seen == [(0, True)]
    finally:
        answer.set()
        renewing.join()
        if observer:
            observer.join()
    assert first.confirmed_at == 10
    assert not first.lease_over()
