"""The first start on empty buckets sets up the state; a state that is lost is never replaced by an empty one."""
import base64
import json
import sqlite3
import threading
import zlib

import pytest

from ferry.s3serve import Persistence, PrefixedStore
from ferry.s3state import Away, S3State, UnsafeStateBucket
from ferry.s3store import AccessDenied, StoreError
from test_s3serve_audit import AuditS3
from test_s3state import Clock


def bucket(name, store=None):
    store = store or AuditS3()
    store.endpoint, store.bucket = "https://s3.example.net", name
    return store


def owner(store, run_store=None, clock=None):
    return Persistence(S3State(store, run_store, clock=clock))


def epoch(store):
    return json.loads(zlib.decompress(store.objects["state"].body))["epoch"]


def tables(store):
    body = json.loads(zlib.decompress(store.objects["state"].body))
    with sqlite3.connect(":memory:") as db:
        db.deserialize(base64.b64decode(body["database"]))
        return {name for name, in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}


def claim(copy, tries=5):
    """As serve() does: ask again after "not yet" and after an outage."""
    for _ in range(tries):
        try:
            if copy.claim():
                return True
        except Away:
            pass
    return False


class Steps(AuditS3):
    """Calls `at` before request number `step`, once."""
    step = at = None

    def __init__(self):
        super().__init__()
        self.requests = 0

    def _count(self):
        self.requests += 1
        if self.requests == self.step and self.at:
            at, self.at = self.at, None
            at()

    def get(self, key):
        self._count()
        return super().get(key)

    def list(self, prefix):
        self._count()
        return super().list(prefix)

    def _send(self, save):
        self._count()
        return super()._send(save)


def test_first_start_sets_up_and_owns(caplog):
    store = AuditS3()
    current = owner(store)
    assert current.claim() and current.ready()
    assert epoch(store) == 1 and {"jobs", "inventory_safety"} <= tables(store)
    assert "set up a new, empty S3 state" in caplog.text
    current.release()
    caplog.clear()
    second = owner(store)
    assert second.claim() and epoch(store) == 2
    assert "set up a new" not in caplog.text
    second.release()


def test_the_log_says_where_it_set_up(caplog):
    state, audit = bucket("the-state"), bucket("the-audit")
    current = owner(PrefixedStore(state, "production"), PrefixedStore(audit, "production"))
    assert current.claim()
    assert "https://s3.example.net/the-state/production/" in caplog.text
    assert "https://s3.example.net/the-audit/production/" in caplog.text
    assert {"production/state", "production/lease", "production/owned"} == set(state.objects)
    current.release()


@pytest.mark.parametrize("right, wrong", [("production", ""), ("", "production"), ("production", "prodution")])
def test_a_wrong_prefix_does_not_make_a_second_owner(right, wrong):
    store = bucket("the-state")
    first, second = owner(PrefixedStore(store, right)), owner(PrefixedStore(store, wrong))
    assert first.claim()
    before = set(store.objects)
    with pytest.raises(ValueError, match="found: .*lease"):
        second.claim()
    assert set(store.objects) == before
    owner(PrefixedStore(store, wrong)).initialize()  # by hand: a second installation in one bucket
    third = owner(PrefixedStore(store, wrong))
    assert third.claim() and first.ready()
    for copy in (first, second, third):
        copy.release()


@pytest.mark.parametrize("key", ["lease", "state", "owned", "switches"])
def test_a_refused_read_never_counts_as_empty(key, caplog):
    """Without s3:ListBucket, S3 answers 403 for an object that isn't there."""
    store = AuditS3()
    get = store.get
    def refuse(name):
        if name == key:
            raise AccessDenied(status=403, code="AccessDenied")
        return get(name)
    store.get = refuse
    current = owner(store)
    for _ in range(3):
        with pytest.raises(Away, match="refused the key"):
            current.claim()
    assert not store.objects
    assert caplog.text.count("needs s3:ListBucket") == 1
    current.release()


@pytest.mark.parametrize("left", ["runs/r1", "followups/r1/0", "switches", "owned"])
@pytest.mark.parametrize("unowned", [False, True])
def test_a_lost_state_is_not_set_up_again(left, unowned):
    state, audit = AuditS3(), AuditS3()
    if unowned:
        owner(state).initialize()
        del state.objects["lease"]
    (audit if "/" in left else state).add(left, b"{}")
    before = dict(state.objects)
    current = owner(state, audit)
    with pytest.raises(ValueError, match=left.split("/")[0]):
        current.claim()
    assert current.failure and state.objects == before
    current.release()
    assert state.objects == before


def test_an_owned_state_without_its_lease_is_refused():
    store = AuditS3()
    current = owner(store)
    assert current.claim()
    current.release()
    del store.objects["lease"]
    before = dict(store.objects)
    second = owner(store)
    with pytest.raises(ValueError, match="found: state, owned\\."):
        second.claim()
    assert store.objects == before
    second.release()


def test_a_lease_without_its_state_is_refused():
    store = AuditS3()
    owner(store).initialize()
    del store.objects["state"]
    current = owner(store)
    with pytest.raises(ValueError, match="missing or invalid"):
        current.claim()
    assert "state" not in store.objects
    current.release()


def test_an_unreadable_state_is_refused():
    store = AuditS3()
    store.add("state", b"not a state")
    current = owner(store)
    with pytest.raises(ValueError, match="invalid"):
        current.claim()
    assert store.objects["state"].body == b"not a state" and "lease" not in store.objects
    current.release()


def test_a_bucket_with_versions_gets_nothing():
    store = AuditS3()
    store.versioned = store.modern_versions = True
    current = owner(store)
    with pytest.raises(UnsafeStateBucket):
        current.claim()
    assert not store.objects
    current.release()


@pytest.mark.parametrize("status, code, error, words", [
    (404, "NoSuchBucket", ValueError, "audit bucket missing"),
    (403, "AccessDenied", Away, "refused the key"),
    (503, "SlowDown", Away, "unavailable"),
    (200, None, Away, "unavailable")])  # a list that is cut short
def test_no_setup_while_the_audit_records_cannot_be_read(status, code, error, words):
    state, audit = AuditS3(), AuditS3()
    def refuse(prefix):
        raise StoreError("S3 list failed", status, code)
    audit.list = refuse
    current = owner(state, audit)
    with pytest.raises(error, match=words):
        current.claim()
    assert not state.objects
    del audit.list
    if error is Away:
        assert claim(current)
    current.release()


@pytest.mark.parametrize("which", [1, 2])
@pytest.mark.parametrize("fault", ["before", "after", "late"])
def test_a_lost_answer_during_setup_is_settled_by_the_next_try(which, fault):
    """The first or the second create: not taken, taken without an answer, or taken after the retry."""
    store = AuditS3()
    send, count = store._send, [0]
    def faulty(save):
        count[0] += 1
        if count[0] == which:
            store.fault = fault
        return send(save)
    store._send = faulty
    current = owner(store)
    with pytest.raises(Away):
        current.claim()
    assert claim(current) and epoch(store) == 1
    store.land()
    current.persist()
    current.release()


@pytest.mark.parametrize("which", [1, 2])
def test_a_copy_that_dies_during_setup_leaves_nothing_to_repair(which):
    store = AuditS3()
    send, count = store._send, [0]
    class Killed(BaseException):
        pass
    def dying(save):
        count[0] += 1
        if count[0] == which:
            raise Killed
        return send(save)
    store._send = dying
    with pytest.raises(Killed):
        owner(store).claim()
    del store._send
    assert set(store.objects) == ({"state"} if which == 2 else set())
    second = owner(store)
    assert claim(second) and epoch(store) == 1
    second.release()


@pytest.mark.parametrize("lost", [{"state"}, {"state", "lease"}])
@pytest.mark.parametrize("where", ["state", "lease"])
def test_a_setup_that_lands_late_does_not_replace_a_lost_state(lost, where):
    """One copy sleeps before a create while another one sets up, works and stops, and then the state is lost."""
    store, clock = AuditS3(), Clock()
    slow, fast = owner(store, clock=clock), owner(store, clock=clock)
    create, asleep = store.create, [True]
    def sleepy(key, body):
        if key == where and asleep[0]:
            asleep[0] = False
            assert claim(fast)
            fast.state.safety_put("block", "homelab", {"why": "cut off"})  # and no audit record of it
            fast.release()
            for name in lost:
                del store.objects[name]
        return create(key, body)
    store.create = sleepy
    with pytest.raises(ValueError):
        claim(slow)
    assert not asleep[0] and not slow.claimed
    third = owner(store, clock=clock)
    with pytest.raises(ValueError):
        claim(third)
    assert not third.claimed
    slow.release()
    third.release()


def test_a_state_lost_and_set_up_late_during_a_takeover_is_refused():
    store, clock = AuditS3(), Clock()
    first = owner(store, clock=clock)
    assert claim(first)
    first.release()
    other = AuditS3()
    owner(other).initialize()
    replace = store.replace
    def swap(key, body, etag):
        result = replace(key, body, etag)
        if key == "lease":
            store.objects["state"] = other.objects["state"]  # after the look at the state, before its fence
        return result
    store.replace = swap
    second = owner(store, clock=clock)
    with pytest.raises(ValueError, match="missing or invalid"):
        claim(second)
    assert not second.claimed
    second.release()


@pytest.mark.parametrize("fault", ["before", "after"])
def test_no_work_before_the_mark_is_there(fault):
    store = AuditS3()
    create = store.create
    def faulty(key, body):
        if key == "owned" and faulty.once:
            faulty.once = False
            store.fault = fault
        return create(key, body)
    faulty.once, store.create = True, faulty
    current = owner(store)
    with pytest.raises(Away):
        current.claim()
    assert not current.claimed and not current.ready()
    for _ in range(100):  # a failed request closes the starts until the next renewal
        if claim(current, 1):
            break
        current.remote.renew()
    assert current.claimed and "owned" in store.objects
    current.release()


def test_a_first_owner_that_dies_before_its_first_save_leaves_nothing_to_repair():
    """Epoch 0 under a lease above 0, honestly: nobody has worked here, so there is no mark."""
    store, clock = AuditS3(), Clock()
    class Killed(BaseException):
        pass
    replace = store.replace
    def dying(key, body, etag):
        if key == "state":
            raise Killed
        return replace(key, body, etag)
    store.replace = dying
    first = owner(store, clock=clock)
    with pytest.raises(Killed):
        first.claim()
    first.stop.set()
    store.replace = replace
    assert json.loads(store.objects["lease"].body)["epoch"] == 1 and epoch(store) == 0
    assert "owned" not in store.objects
    second = owner(store, clock=clock)
    assert not claim(second, 1)
    clock.now += 61
    get = store.get
    def refuse(key):
        if key == "owned":
            raise StoreError("S3 read failed", 503, "SlowDown")
        return get(key)
    store.get = refuse  # as long as the mark can't be read, the state is not accepted
    with pytest.raises(Away):
        second.claim()
    assert not second.claimed and epoch(store) == 0
    store.get = get
    assert claim(second) and epoch(store) == 2 and "owned" in store.objects
    second.release()


def test_a_copy_that_dies_between_its_claim_and_the_mark_leaves_nothing_to_repair():
    store, clock = AuditS3(), Clock()
    class Killed(BaseException):
        pass
    create = store.create
    def dying(key, body):
        if key == "owned":
            raise Killed
        return create(key, body)
    store.create = dying
    first = owner(store, clock=clock)
    with pytest.raises(Killed):
        first.claim()
    first.stop.set()
    store.create = create
    second = owner(store, clock=clock)
    assert not claim(second, 1)
    clock.now += 61
    assert claim(second) and "owned" in store.objects
    second.release()


def requests_of_a_first_start():
    store = Steps()
    current = owner(store)
    assert current.claim()
    requests = store.requests
    current.release()
    return requests


@pytest.mark.parametrize("finishes", [True, False])
def test_another_copy_starts_at_any_point_of_the_setup(finishes):
    """At each request of one copy's first start another one starts, and works on or only sets up and hands over.

    One owner at a time, one setup, and no copy that ends with an error for having been slower."""
    total = requests_of_a_first_start()
    assert total > 8
    for step in range(1, total + 1):
        store, clock = Steps(), Clock()
        first, second = owner(store, clock=clock), owner(store, clock=clock)
        got = []
        def other():
            got.append(claim(second))
            if got[0] and finishes:
                second.state.safety_put("block", "homelab", {"why": "cut off"})
                second.release()
        store.step, store.at = step, other
        won = claim(first)
        assert got, step
        if finishes and got[0]:
            assert won, step
            assert first.state.safety_rows("block") == [{"why": "cut off"}], step  # the other one's save is still there
        else:
            assert won != got[0], (step, won, got)
        assert first.failure is None or got[0], step
        for copy in (first, second):
            if not copy.stop.is_set():
                copy.release()


def test_many_copies_start_together():
    for _ in range(20):
        store, lock = AuditS3(), threading.Lock()
        send = store._send
        def one_at_a_time(save):
            with lock:
                return send(save)
        store._send = one_at_a_time
        copies = [owner(store) for _ in range(5)]
        barrier, results, errors = threading.Barrier(5), [], []
        def start(copy):
            barrier.wait()
            try:
                results.append(claim(copy))
            except Exception as error:
                errors.append(error)
        threads = [threading.Thread(target=start, args=(copy,)) for copy in copies]
        [thread.start() for thread in threads]
        [thread.join() for thread in threads]
        assert not errors and results.count(True) == 1, (results, errors)
        assert epoch(store) == 1
        for copy in copies:
            copy.release()


def test_setup_by_hand_still_works_next_to_old_records():
    state, audit = AuditS3(), AuditS3()
    audit.add("runs/old", b"{}")
    owner(state, audit).initialize()
    current = owner(state, audit)
    assert current.claim()
    current.release()
