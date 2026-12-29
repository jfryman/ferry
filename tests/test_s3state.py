"""Executable safety rules for the real S3 state module (written before it).

R1: takeover observes an unchanged lease for 60 local, suspend-aware seconds;
    renewal is due at 10 seconds and uncertainty immediately forbids starts.
R2: the SQLite backup is consistent, carries epoch/counter/writer, and takeover
    conditionally rewrites it before work is allowed. Old versions never win.
R3: a confirmed save is in the next owner's database; uncertain saves retain
    their transport identity; a fenced copy never writes state again. Waiting
    saves may coalesce, but their callers cannot be acknowledged prematurely.
R4: immutable results precede state and remain deliverable after fencing.
R5: starting requires a fresh confirmed running save from this owner/epoch.
R6: missing, corrupt and future-format state fail closed; setup is explicit.

The scheduler treats the final freshness check and local process start as one
step. It cannot prove safety across a pause between those two operations (the
explicit design limitation). It models starts, not remote task termination:
cut-off inventory blocking belongs to the separate integration change.
"""
from contextlib import closing
import hashlib
import itertools
import json
import os
import random
import sqlite3
import zlib
import uuid

import pytest

from ferry.s3store import ConditionsNotEnforced, LOST, Object, Save, StoreError, Undecided, Unreachable, Version, Written
from ferry.s3state import Away, Fenced, InvalidState, S3State


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


class FakeS3:
    """Atomic conditional objects, body etags, per-save metadata, late replies."""
    def __init__(self):
        self.objects = {}
        self.ids = {}
        self.away = False
        self.fault = None
        self.late = []
        self.writes = []
        self.sequence = 0
        self.versioned = False
        self.modern_versions = False
        self.history = {}
        self.ignore_conditions = False

    def probe(self):
        if self.away or (self.versioned and not self.modern_versions) or self.ignore_conditions:
            raise StoreError("conditional-write probe failed")

    def versioning(self):
        if self.away:
            raise Unreachable("unavailable")
        return "enabled" if self.versioned else "off"

    def versions(self, key):
        if self.away:
            raise StoreError("unavailable")
        return self.history.get(key, [])

    def object_lock(self):
        return "retained" if self.versioned else "none"

    def list(self, prefix):
        if self.away:
            raise Unreachable("unavailable")
        return [key for key in self.objects if key.startswith(prefix)]

    def other_leases(self):
        return []

    def place(self):
        return "the test's store"

    def get(self, key):
        if self.away:
            raise StoreError("unavailable")
        return self.objects.get(key)

    def add(self, key, body):
        return self._new(key, body, ("create", None))

    def create(self, key, body):
        return self._new(key, body, ("create", None))

    def replace(self, key, body, etag):
        return self._new(key, body, ("replace", etag))

    def _new(self, key, body, condition):
        self.sequence += 1
        return self._send(Save(key, body, condition, str(self.sequence)))

    def retry(self, save):
        if self.away:
            raise Undecided(save)
        if self.ids.get(save.key) == save.save_id:
            return Written(self.objects[save.key].etag)
        return self._send(save)

    def _send(self, save):
        self.writes.append(save)
        if self.away:
            raise Undecided(save)
        fault, self.fault = self.fault, None
        if fault == "late":
            self.late.append(save)
            raise Undecided(save)
        if fault == "before":
            raise Undecided(save)
        old = self.objects.get(save.key)
        if self.versioned and not self.modern_versions and save.condition[0] == "replace":
            raise Undecided(save, rejected_match=True)
        if not self.ignore_conditions and ((save.condition[0] == "create" and old is not None and (not self.versioned or self.modern_versions))
                or (save.condition[0] == "replace"
                    and (old is None or old.etag != save.condition[1]))):
            return LOST
        etag = hashlib.md5(save.body).hexdigest()
        self.objects[save.key] = Object(save.body, etag)
        self.ids[save.key] = save.save_id
        version = Version(str(self.sequence) if self.versioned else "null", save.body, save.save_id, False)
        if self.versioned:
            self.history.setdefault(save.key, []).append(version)
        else:
            self.history[save.key] = [version]
        if fault == "after":
            raise Undecided(save)
        return Written(etag)

    def land(self):
        if self.away:
            return
        pending, self.late = self.late, []
        fault, self.fault = self.fault, None
        for save in pending:
            try:
                self._send(save)
            except StoreError:
                pass  # No client is waiting for this already-lost response.
        self.fault = fault


class Database:
    """Shared in-memory database, never a shared SQLite connection."""
    def __init__(self):
        self.uri = f"file:{uuid.uuid4().hex}?mode=memory&cache=shared"
        self.anchor = self()
        self.anchor.execute("create table facts (value integer primary key)")
        self.anchor.commit()

    def __call__(self):
        return sqlite3.connect(self.uri, uri=True)

    def close(self):
        self.anchor.close()


def database():
    return Database()


def add(db, value):
    with closing(db()) as connection:
        connection.execute("insert or ignore into facts values (?)", (value,))
        connection.commit()


def values(db):
    with closing(db()) as connection:
        return {row[0] for row in connection.execute("select value from facts")}


def setup(store=None):
    store, clock, db = store if store is not None else FakeS3(), Clock(), database()
    first = S3State(store, clock=clock)
    first.initialize(db)
    assert first.acquire(db)
    return store, clock, db, first


def successor(store, clock):
    db = database()
    copy = S3State(store, clock=clock)
    assert not copy.acquire(db)
    clock.now += 60
    assert copy.acquire(db)
    return db, copy


def test_r1_observation_renewal_release_and_uncertainty():
    store, clock, db, first = setup()
    other = S3State(store, clock=clock)
    target = database()
    assert not other.acquire(target)
    clock.now = 10
    assert first.renew_due()
    first.renew()
    clock.now = 60
    assert not other.acquire(target), "changed lease restarts the observation"
    clock.now = 119.99
    assert not other.acquire(target)
    first.release()
    assert not first.may_start()
    assert other.acquire(target)
    store.away = True
    with pytest.raises(Away):
        other.renew()
    assert not other.may_start()


def test_r2_r3_fence_and_confirmed_snapshot():
    store, clock, db, first = setup()
    add(db, 42)
    first.save(db)
    target, second = successor(store, clock)
    assert values(target) == {42}
    assert second.epoch == first.epoch + 1
    with pytest.raises(Fenced):
        first.save(db)
    before = len(store.writes)
    with pytest.raises(Fenced):
        first.save(db)
    assert len(store.writes) == before
    assert not first.may_start()


@pytest.mark.parametrize("fault", ["before", "after", "late"])
def test_r3_retains_exact_uncertain_save(fault):
    store, clock, db, first = setup()
    add(db, 7)
    store.fault = fault
    with pytest.raises(Away):
        first.save(db)
    pending = store.writes[-1]
    assert not first.may_start()
    store.land()
    first.save(db)
    assert any(write is pending for write in store.writes)
    target, _ = successor(store, clock)
    assert values(target) == {7}


def test_r4_results_precede_state_and_survive_fencing():
    store, clock, db, first = setup()
    first.save_result("job", b"finished", db)
    keys = [save.key for save in store.writes]
    assert keys.index("runs/job") < len(keys) - 1
    assert keys[-1] == "state"
    _, second = successor(store, clock)
    with pytest.raises(Fenced):
        first.save(db)
    store.away = True
    with pytest.raises(Away):
        first.write_run("late", b"clean")
    store.away = False
    first.flush_results()
    first.write_followup("late", "unique-followup", b"observed")
    assert second.read_run("late").body == b"clean"
    first.write_run("late", b"clean")
    with pytest.raises(InvalidState):
        first.write_run("late", b"different")


def test_r5_receipt_expires_and_cannot_cross_owners():
    store, clock, db, first = setup()
    receipt = first.save(db)
    assert first.may_start_apply(receipt)
    clock.now += 3.01
    assert not first.may_start_apply(receipt)
    fresh = first.save(db)
    assert first.may_start_apply(fresh)
    _, second = successor(store, clock)
    assert not second.may_start_apply(fresh)
    assert not first.may_start_apply(fresh)


@pytest.mark.parametrize("damage", ["missing", "garbage", "future"])
def test_r6_fail_closed(damage):
    store, clock, db, first = setup()
    if damage == "missing":
        del store.objects["state"]
    elif damage == "garbage":
        store.objects["state"] = Object(b"private body", "changed")
    else:
        body = json.loads(zlib.decompress(store.objects["state"].body))
        body["version"] = 999
        store.objects["state"] = Object(zlib.compress(json.dumps(body).encode()), "changed")
    other = S3State(store, clock=clock)
    assert not other.acquire(database())
    clock.now += 60
    with pytest.raises(InvalidState) as error:
        other.acquire(database())
    assert "private" not in str(error.value)
    assert not other.may_start()


def run_schedule(seed, steps=35, copies=3, actions=None):
    """Oracle stores acknowledged facts independently of the implementation."""
    rng = random.Random(seed)
    from s3_form_backend import FormS3
    store, world, db, owner = setup(FormS3())
    clocks = [world] + [Clock() for _ in range(copies - 1)]
    nodes = [(owner, db)] + [(S3State(store, clock=clock), database()) for clock in clocks[1:]]
    confirmed, finished = set(), set()
    receipts = {}
    active = None
    trace = []
    for step in range(steps if actions is None else len(actions)):
        index, action = (rng.randrange(copies), rng.randrange(11)) if actions is None else actions[step]
        node, local = nodes[index]
        trace.append((index, action))
        try:
            if action == 0:
                if node.acquire(local):
                    assert confirmed <= values(local), (seed, trace, "lost acknowledged state")
                    for run in finished:
                        assert node.read_run(run).body == b"finished", (seed, trace)
            elif action == 1:
                node.renew()
            elif action == 2 and node.may_start():
                add(local, seed * 100 + step)
                receipt = node.save(local)
                receipts[index] = receipt
                confirmed |= values(local)
            elif action == 3:
                # Independent origins and small rate differences; suspension is
                # represented by not scheduling a node while its clock advances.
                delta = rng.choice([1, 10, 61])
                for position, clock in enumerate(clocks):
                    clock.now += delta * (1 + position * 0.00001)
                active = None
            elif action == 4:
                store.away = not store.away
            elif action == 5:
                store.fault = rng.choice(["before", "after", "late"])
            elif action == 6:
                store.land()
            elif action == 7:
                # Crash discards local memory; durable facts remain in the oracle.
                nodes[index] = (S3State(store, clock=clocks[index]), database())
                receipts.pop(index, None)
            elif action == 8 and index in receipts:
                if node.may_start_apply(receipts[index]):
                    assert active in (None, index), (seed, trace, "overlapping starts")
                    active = index
            elif action == 10:
                store.form = not store.form
            elif action == 9:
                run = f"{seed}-{index}-{step}"
                node.write_run(run, b"finished")
                finished.add(run)
        except (Away, Fenced):
            pass
        # Check every step, including failures, with no state mutation in oracle.
        starters = [i for i, (copy, _) in enumerate(nodes)
                    if i in receipts and copy.may_start_apply(receipts[i])]
        assert len(starters) <= 1, (seed, trace, starters)
        if store.away:
            # A copy cannot know an outage before trying I/O. The rule is that
            # an observed uncertainty closes its gate, not clairvoyance.
            continue
        for run in finished:
            assert store.get("runs/" + run).body == b"finished", (seed, trace)
    for _, local in nodes:
        local.close()


def test_model_random():
    seed = int(os.environ.get("FERRY_MODEL_SEED", "20261228"))
    count = int(os.environ.get("FERRY_MODEL_SCHEDULES", "100"))
    print(f"S3 state model seed={seed} schedules={count} steps=35 copies=2,3 gateway-form=random")
    for offset in range(count):
        run_schedule(seed + offset, copies=2 + offset % 2)


def test_model_all_small_orders():
    events = [(0, 2), (1, 0), (0, 3), (1, 0), (0, 8)]
    orders = set(itertools.permutations(events))
    print(f"S3 state model exhaustive schedules={len(orders)} steps=5 copies=2")
    for order in orders:
        run_schedule(11, copies=2, actions=order)


@pytest.mark.parametrize("fault", ["before", "after", "late"])
def test_takeover_resumes_uncertain_fence(fault):
    store, clock, db, first = setup()
    first.release()
    second = S3State(store, clock=clock)
    original = store.replace

    def fault_state(key, body, etag):
        if key == "state":
            store.fault = fault
            store.replace = original
        return original(key, body, etag)

    store.replace = fault_state
    with pytest.raises(Away):
        second.acquire(database())
    assert not second.may_start()
    store.land()
    # Renew the confirmed lease after an uncertain response invalidated timing.
    second.renew()
    assert second.acquire(database())
    assert second.may_start()


def test_r5_slow_write_reply_is_not_fresh():
    store, clock, db, first = setup()
    original = store.replace

    def slow(key, body, etag):
        result = original(key, body, etag)
        clock.now += 4
        return result

    store.replace = slow
    receipt = first.save(db)
    assert not first.may_start_apply(receipt)


def test_r6_missing_installation_does_not_create_objects():
    store = FakeS3()
    with pytest.raises(InvalidState):
        S3State(store, clock=Clock()).acquire(database())
    assert not store.objects


def test_r3_concurrent_waiting_saves_coalesce():
    import threading
    store, clock, db, first = setup()
    entered, finish = threading.Event(), threading.Event()
    original = store.replace
    calls = []

    def wait_first(key, body, etag):
        calls.append(key)
        if len(calls) == 1:
            entered.set()
            assert finish.wait(5)
        return original(key, body, etag)

    store.replace = wait_first
    snapshots = [database() for _ in range(3)]
    for index, snapshot in enumerate(snapshots):
        for value in range(index + 1):
            add(snapshot, value)
    results, errors = [], []

    def save(snapshot):
        try:
            results.append(first.save(snapshot))
        except Exception as error:
            errors.append(error)

    threads = [threading.Thread(target=save, args=(snapshot,)) for snapshot in snapshots]
    threads[0].start()
    assert entered.wait(5)
    # The condition makes queue observation deterministic, not a sleep race.
    for sequence, thread in enumerate(threads[1:], start=2):
        thread.start()
        import time
        deadline = time.monotonic() + 5
        while first._sequence < sequence and time.monotonic() < deadline:
            time.sleep(0.001)
        assert first._sequence == sequence
    assert not results
    finish.set()
    for thread in threads:
        thread.join(5)
        assert not thread.is_alive()
    assert not errors
    assert len(results) == 3
    assert calls == ["state", "state"]
    target, _ = successor(store, clock)
    assert values(target) == {0, 1, 2}


def test_two_stores_oldest_version_and_marker():
    state_store, clock, db, first = setup()
    audit = FakeS3()
    audit.versioned = True
    first.run_store = audit
    first.write_run("result", b"original")
    audit.create("runs/result", b"forged")
    audit.history["runs/result"].append(Version("marker", None, None, True))
    del audit.objects["runs/result"]
    record = first.read_run("result")
    assert record.body == b"original"
    assert record.versions == 2
    assert record.delete_marker
    assert "runs/result" not in state_store.objects
    before = len(audit.writes)
    first.write_run("result", b"original")
    assert len(audit.writes) == before
    assert first.permanence() == "retained"
    assert first.may_start()


@pytest.mark.parametrize("fault", ["after", "late"])
def test_versioned_result_retains_own_save_id(fault):
    _, clock, db, first = setup()
    audit = FakeS3()
    audit.versioned = True
    first.run_store = audit
    audit.fault = fault
    with pytest.raises(Away):
        first.write_run("result", b"original")
    pending = audit.writes[-1]
    audit.land()
    first.flush_results()
    assert first.read_run("result").body == b"original"
    assert audit.history["runs/result"][0].save_id == pending.save_id
    assert len(audit.history["runs/result"]) == 1


def test_versioning_enabled_while_running_fails_closed_without_loss():
    store, clock, db, first = setup()
    add(db, 12)
    receipt = first.save(db)
    confirmed = store.objects["state"]
    store.versioned = True
    with pytest.raises(Away):
        first.renew()
    assert not first.may_start_apply(receipt)
    with pytest.raises(Away):
        first.save(db)
    assert store.objects["state"] == confirmed
    other = S3State(store, clock=clock)
    from ferry.s3state import UnsafeStateBucket
    with pytest.raises(UnsafeStateBucket, match="versioning"):
        other.acquire(database())
    assert not other.may_start()
    assert values(db) == {12}


def test_state_probe_names_conditions():
    store = FakeS3()
    def fail():
        raise StoreError("private upstream text")
    store.probe = fail
    with pytest.raises(Away, match="conditional-write") as error:
        S3State(store, clock=Clock()).probe()
    assert "private" not in str(error.value)


def test_followups_use_independent_ids_and_read_oldest_versions():
    store = FakeS3()
    store.versioned = True
    first = S3State(store)
    first.write_followup("run", "002", b"second")
    first.write_followup("run", "001", b"first")
    store.list = lambda prefix: [key for key in store.history if key.startswith(prefix)]
    second = S3State(store)
    assert second.read_followups("run") == [("001", b"first", 1, False), ("002", b"second", 1, False)]
    first.write_followup("run", 1, b"numeric")
    assert second.read_followups("run")[2] == ("1", b"numeric", 1, False)
    def unavailable(prefix):
        raise StoreError("bucket missing")
    store.list = unavailable
    with pytest.raises(Away):
        second.read_followups("run")


@pytest.mark.parametrize("error,reason", [
    (Unreachable("no answer"), "unavailable"), (StoreError("busy", status=503), "unavailable"),
    (StoreError("refused", status=403), "probe"), (ConditionsNotEnforced("ignores them"), "probe")])
def test_the_first_check_tells_an_outage_from_a_store_that_is_no_use(error, reason):
    """A waiting copy asks again after an outage, and ends if the store will never do."""
    store = FakeS3()

    def probe():
        raise error

    store.probe = probe
    with pytest.raises(Away) as told:
        S3State(store).probe()
    assert told.value.reason == reason
