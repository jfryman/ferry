"""Post-write policy look with split versioned PUTs and delayed duplicates.

Configuration answers are authoritative/monotone. Off-era conditions are atomic
through commitment; only enabled-era checks split from commit. Gateway caching
and requests that violate atomic-off serialization are NOT proven by this model.
"""
import os
import random
import threading

import pytest

from ferry.s3state import Away, Fenced, InvalidState, S3State, UnsafeStateBucket
from ferry.s3store import LOST, StoreError
from s3_form_backend import FormS3
from test_s3state import FakeS3, database, setup
from test_s3state_scheduler import SaveThread, checkpoint


class SplitBackend(FakeS3):
    def __init__(self):
        super().__init__()
        self.modern_versions = True
        self.commit_lock = threading.Lock()
        self.late_requests = []
        self.duplicate_once = False
        self.duplicates = 0

    def versioning(self):
        checkpoint("configuration-send")
        status = "enabled" if self.versioned else "off"
        checkpoint("configuration-answer")
        return status

    def accepted(self, save):
        old = self.objects.get(save.key)
        return ((save.condition[0] == "create" and old is None) or
                (save.condition[0] == "replace" and old and old.etag == save.condition[1]))

    def commit(self, save):
        self.ignore_conditions = True
        try:
            return super()._send(save)
        finally:
            self.ignore_conditions = False

    def _send(self, save):
        checkpoint("condition-" + save.key)
        with self.commit_lock:
            if self.duplicate_once and save.key in ("state", "lease"):
                self.duplicate_once = False
                self.duplicates += 1
                self.late_requests.append([save, False])
                raise StoreError("simulated response loss with request still open")
            if not self.accepted(save):
                return LOST
            split = self.versioned
            if not split:
                result = self.commit(save)
        if split:
            checkpoint("commit-" + save.key)
            with self.commit_lock:
                result = self.commit(save)
        checkpoint("answer-" + save.key)
        return result

    def late_step(self):
        """One server step of a timed-out duplicate, independent of its caller."""
        with self.commit_lock:
            if not self.late_requests:
                return
            save, admitted = self.late_requests[0]
            if admitted:
                self.commit(save)
                self.late_requests.pop(0)
            elif not self.accepted(save):
                self.late_requests.pop(0)
            elif self.versioned:
                self.late_requests[0][1] = True
            else:
                self.commit(save)  # Off-era check and commitment are atomic.
                self.late_requests.pop(0)


class SplitStore(FormS3):
    def __init__(self):
        super().__init__()
        self.backend = SplitBackend()

    def _request(self, method, *args, **kwargs):
        if method != "GET":
            return super()._request(method, *args, **kwargs)
        checkpoint("read")
        answer = super()._request(method, *args, **kwargs)
        checkpoint("read-answer")
        return answer


def schedule(seed, copies, switch_at, duplicate=False):
    rng = random.Random(seed)
    store, clock, source, old = setup(SplitStore())
    nodes = [old] + [S3State(store, clock=clock) for _ in range(copies)]
    databases = [source] + [database() for _ in range(copies)]
    for node, db in zip(nodes[1:], databases[1:]):
        node._probed = True  # Transport proof has independent concurrent tests.
        assert not node.acquire(db)
    clock.now = 60
    store.backend.duplicate_once = duplicate
    workers = {}
    attempts = {}
    receipts = {}
    trace = []

    def launch(index, operation):
        node, db = nodes[index], databases[index]
        action = (lambda: node.acquire(db)) if operation == "acquire" else (
            node.renew if operation == "renew" else lambda: node.save(db))
        worker = SaveThread(node, db, operation=action, kind=operation)
        workers[(index, operation)] = worker
        attempts[(index, operation)] = attempts.get((index, operation), 0) + 1

    for index in range(1, copies + 1):
        launch(index, "acquire")
    launch(0, "save")  # An old owner's result may still be saved after expiry.
    launch(0, "renew")
    try:
        for step in range(500):
            if step == switch_at:
                store.versioned = True
                trace.append("enable")
            for key, worker in list(workers.items()):
                if not worker.done:
                    continue
                worker.close()
                del workers[key]
                index, operation = key
                if isinstance(worker.error, Away) and attempts[key] < 3:
                    launch(index, operation)
                elif worker.error is not None:
                    assert isinstance(worker.error, (Fenced, UnsafeStateBucket, Away, InvalidState)), (seed, trace, worker.error)
                elif operation == "acquire" and worker.receipt:
                    launch(index, "save")
                elif operation == "save":
                    receipts[index] = worker.receipt
            admitted = [index for index, receipt in receipts.items()
                        if nodes[index].may_start_apply(receipt)]
            assert len(admitted) <= 1, (seed, copies, switch_at, duplicate, trace, admitted)
            if not workers and not store.backend.late_requests:
                return len(trace)
            choices = list(workers)
            if store.backend.late_requests:
                choices.append("late-request")
            selected = rng.choice(choices)
            if selected == "late-request":
                trace.append(selected)
                store.backend.late_step()
            else:
                worker = workers[selected]
                trace.append((selected, worker.phase))
                worker.step()
        raise AssertionError(("scheduler did not drain", seed, trace))
    finally:
        for worker in workers.values():
            worker.close()
        for db in databases:
            db.close()


def test_switch_at_every_step_of_directed_schedules():
    for copies in (2, 3):
        for duplicate in (False, True):
            # Fixed orders are replayed with enablement at every scheduling
            # boundary; the random model below explores different write orders.
            length = schedule(28601228, copies, -1, duplicate)
            for switch_at in range(length + 1):
                schedule(28601228, copies, switch_at, duplicate)


@pytest.mark.parametrize("copies", [2, 3])
def test_every_candidate_write_wins_but_post_look_rejects_all(copies):
    store, clock, source, old = setup(SplitStore())
    nodes = [S3State(store, clock=clock) for _ in range(copies)]
    databases = [database() for _ in nodes]
    for node, db in zip(nodes, databases):
        node._probed = True
        assert not node.acquire(db)
    clock.now = 60
    workers = [SaveThread(node, db, operation=lambda node=node, db=db: node.acquire(db), kind="acquire")
               for node, db in zip(nodes, databases)]
    old_save = None
    def until(worker, phase):
        for _ in range(100):
            if worker.phase == phase:
                return
            assert not worker.done, (phase, worker.error)
            worker.step()
        raise AssertionError(("phase not reached", phase))
    try:
        # Both pre-write answers captured off, but every actual write below is
        # admitted under the non-atomic enabled-versioning path.
        for worker in workers:
            until(worker, "configuration-answer")
        store.versioned = True
        for worker in workers:
            until(worker, "commit-lease")
        for worker in workers:
            worker.step()
        for worker in workers:
            until(worker, "commit-state")
        old_save = SaveThread(old, source)
        until(old_save, "commit-state")
        for worker in workers:
            worker.step()
        old_save.step()  # Rejected candidates can still leave a late rollback.
        for worker in workers:
            worker.close()
            assert isinstance(worker.error, Fenced)
            assert worker.error.reason == "versioning"
        old_save.close()
        assert all(not node.may_start() for node in nodes)
        assert not old.may_start_apply(old_save.receipt)
    finally:
        for worker in workers:
            worker.close()
        if old_save:
            old_save.close()
        source.close()
        for db in databases:
            db.close()


def test_split_write_switch_model_random():
    seed = int(os.environ.get("FERRY_VERSIONING_SEED", "28601228"))
    count = int(os.environ.get("FERRY_VERSIONING_SCHEDULES", "100"))
    print(f"versioning model seed={seed} schedules={count} copies=2,3 atomic-off=true authoritative-config=true")
    for number in range(count):
        schedule(seed + number, 2 + number % 2, random.Random(seed + number).randrange(120), bool(number % 3))
