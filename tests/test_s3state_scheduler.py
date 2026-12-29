"""Real-method scheduler: thread saves stop at snapshot, send and answer.

This is an oracle over actual S3State calls, not a second implementation. Queue
happens before snapshot; another copy may take over or renew between any two
stages. Clock rates include both extremes. Check and spawn are separate events;
a spawn delayed beyond ten real seconds is aborted by the modeled caller.
Unknown remote job lifetime is deliberately outside the module's start contract.
"""
import itertools
import os
import random
import sqlite3
import threading

import pytest

import ferry.s3state as module
from test_s3state import Clock, S3State, add, database, values
from s3_form_backend import FormS3


class SimulatedCrash(BaseException):
    pass


class SaveThread:
    def __init__(self, node, database, *, operation=None, kind="save"):
        self.condition = threading.Condition()
        self.phase = None
        self.resume = threading.Event()
        self.done = False
        self.error = None
        self.receipt = None
        self.kind = kind
        self.crashed = False
        self.facts = values(database)
        def run():
            threading.current_thread().s3_pause = self.pause
            try:
                self.receipt = operation() if operation is not None else node.save(database)
            except BaseException as error:
                self.error = error
            finally:
                with self.condition:
                    self.done = True
                    self.condition.notify_all()
        self.thread = threading.Thread(target=run)
        self.thread.start()
        self.wait()

    def pause(self, phase):
        with self.condition:
            self.phase = phase
            self.condition.notify_all()
        assert self.resume.wait(10), "scheduler stranded a real save thread"
        self.resume.clear()
        if self.crashed:
            raise SimulatedCrash()

    def wait(self):
        with self.condition:
            assert self.condition.wait_for(lambda: self.phase is not None or self.done, 10)

    def step(self):
        with self.condition:
            self.phase = None
            self.resume.set()
        self.wait()

    def close(self):
        while not self.done:
            self.step()
        self.thread.join(5)
        assert not self.thread.is_alive()
        if self.error is not None:
            assert isinstance(self.error, (module.Away, module.Fenced, module.InvalidState,
                                           module.UnsafeStateBucket, SimulatedCrash))


def checkpoint(phase):
    pause = getattr(threading.current_thread(), "s3_pause", None)
    if pause:
        pause(phase)


class SteppedS3(FormS3):
    def _send(self, save, *args, **kwargs):
        checkpoint("send")
        answer = super()._send(save, *args, **kwargs)
        checkpoint("landed")
        checkpoint("answer")
        return answer

    def get(self, key):
        checkpoint("read")
        answer = super().get(key)
        checkpoint("read_answer")
        return answer


def in_doubt(node):
    """An ownership write that ended without a confirmation, also while it is tried again."""
    return bool(node._lost) or any(operation.pending is not None for key, operation in node._ops.items()
                                   if key in ("state", "lease"))


def scheduled(seed, steps=50, copies=3, order=None, seen=None):
    """`seen` counts what the schedules really reached: a proof about starts under way needs some."""
    rng = random.Random(seed)
    world = 0.0
    rates = [.9, 1.1] + [rng.uniform(.9, 1.1) for _ in range(copies - 2)]
    rng.shuffle(rates)
    clocks = [Clock() for _ in rates]
    store = SteppedS3()
    nodes = [S3State(store, clock=clock) for clock in clocks]
    databases = [database() for _ in nodes]
    nodes[0].initialize(databases[0])
    assert nodes[0].acquire(databases[0])
    saves, receipts, checks, plans = {}, {}, {}, {}
    seen = {} if seen is None else seen
    confirmed, finished, trace = set(), set(), []
    def harvest():
        for index, worker in list(saves.items()):
            if worker.done:
                worker.close()
                if worker.kind == "save" and worker.receipt is not None:
                    confirmed.update(worker.facts)
                    receipts[index] = worker.receipt
                if worker.kind == "acquire" and worker.receipt:
                    assert confirmed <= values(databases[index]), ("lost confirmed", seed, trace)
                del saves[index]
    try:
        for step in range(steps if order is None else len(order)):
            index, action = (rng.randrange(copies), rng.randrange(17)) if order is None else order[step]
            node, local = nodes[index], databases[index]
            trace.append((index, action, round(world, 5)))
            harvest()
            try:
                if action == 0 and index not in saves:
                    source = local
                    if rng.randrange(20) == 0:
                        def broken():
                            raise sqlite3.OperationalError("injected restore failure")
                        source = broken
                    saves[index] = SaveThread(node, local, operation=lambda: node.acquire(source), kind="acquire")
                elif action == 1:
                    if index in saves and saves[index].kind == "save":
                        node.renew()  # Must not wait for that copy's paused state save.
                    elif index not in saves:
                        saves[index] = SaveThread(node, local, operation=node.renew, kind="renew")
                elif action == 2 and index not in saves and node.may_start():
                    add(local, seed * 100 + step)
                    saves[index] = SaveThread(node, local)  # queue -> snapshot checkpoint
                elif action == 3:
                    world += rng.choice([.01, .5, 1, 3, 4, 10, 40, 45, 61])
                    for clock, rate in zip(clocks, rates):
                        clock.now = world * rate
                    # A delayed caller cannot spawn outside its supported pause.
                    checks = {i: check for i, check in checks.items() if world - check[0] <= 10}
                    plans = {i: check for i, check in plans.items() if world - check[0] <= 10}
                elif action == 4:
                    store.away = not store.away
                elif action == 5:
                    store.fault = rng.choice(["before", "after", "late"])
                elif action == 6:
                    store.land()
                elif action == 7:
                    if index in saves:
                        worker = saves.pop(index)
                        worker.crashed = True
                        worker.close()  # No more local code after the paused stage.
                    nodes[index] = S3State(store, clock=clocks[index])
                    databases[index] = database()
                    receipts.pop(index, None)
                    checks.pop(index, None)
                    plans.pop(index, None)
                    local.close()
                elif action == 8 and index in receipts:
                    if node.may_start_apply(receipts[index]):
                        assert all(nodes[i].owner == node.owner for i in checks), (
                            "overlapping checks", seed, trace)
                        checks[index] = (world, node.owner)
                elif action == 9 and index in checks:
                    checked, owner = checks.pop(index)
                    if world - checked <= 10:
                        others = [i for i, other in enumerate(nodes) if other.owner != owner
                                  and i in receipts and other.may_start_apply(receipts[i])]
                        assert not others, ("delayed spawn", seed, trace, others)
                elif action == 15 and node.may_start():  # a plan: no receipt, its lock was confirmed before
                    assert all(owner == node.owner for _, owner in [*checks.values(), *plans.values()]), (
                        "overlapping plan", seed, trace)
                    plans[index] = (world, node.owner)
                    phase = saves[index].phase if index in saves else None
                    seen[phase] = seen.get(phase, 0) + 1
                elif action == 16 and index in plans:
                    checked, owner = plans.pop(index)
                    if world - checked <= 10:
                        others = [i for i, other in enumerate(nodes) if other.owner != owner and other.may_start()]
                        assert not others, ("delayed plan", seed, trace, others)
                elif action in (10, 11) and index in saves:
                    saves[index].step()  # snapshot -> send -> answer -> returned
                elif action == 12:
                    run = f"{seed}-{index}-{step}"
                    node.write_run(run, run.encode())
                    finished.add(run)
                elif action == 14:
                    store.form = not store.form
                elif action == 13 and rng.randrange(10) == 0:
                    store.versioned = True
            except (module.Away, module.Fenced, module.UnsafeStateBucket):
                pass
            harvest()
            starters = [node.owner for i, node in enumerate(nodes)
                        if i in receipts and node.may_start_apply(receipts[i])]
            assert len(set(starters)) <= 1, ("two guards", seed, trace)
            # A write that is merely under way closes nothing: the last confirmed renewal counts.
            ready = {node.owner for node in nodes if node.may_start()}
            assert len(ready) <= 1, ("two owners start", seed, trace)
            for node in nodes:
                assert not (in_doubt(node) and node.may_start()), ("start in doubt", seed, trace)
            if not store.away:
                for run in finished:
                    assert nodes[0].read_run(run).body == run.encode(), (seed, trace)
    finally:
        store.away = False
        for worker in saves.values():
            worker.close()
        for local in databases:
            local.close()


@pytest.fixture(autouse=True)
def split_snapshot(monkeypatch):
    original = module._snapshot
    def snapshot(source):
        checkpoint("snapshot")
        return original(source)
    monkeypatch.setattr(module, "_snapshot", snapshot)


def test_scheduler_random():
    seed = int(os.environ.get("FERRY_STEP_SEED", "28601228"))
    count = int(os.environ.get("FERRY_STEP_SCHEDULES", "100"))
    print(f"Stepped S3 model seed={seed} schedules={count} steps=50 copies=2,3 rates=.9..1.1 pause<=10 gateway-form=random")
    seen = {}
    for offset in range(count):
        scheduled(seed + offset, copies=2 + offset % 2, seen=seen)
    print(f"Plans checked, by where a request of that copy stood: {seen}")
    assert count < 100 or seen.get("send") and seen.get("answer"), seen


def test_scheduler_small_orders():
    # Start a real save, then enumerate pauses/renewal/takeover/failure order.
    events = [(0, 10), (0, 1), (1, 0), (0, 3)]
    orders = list(itertools.permutations(events))
    print(f"Stepped S3 model exhaustive schedules={len(orders)} stages=snapshot,send,answer")
    for order in orders:
        scheduled(29, copies=2, order=[(0, 2), *order])


@pytest.mark.parametrize("rates", list(itertools.product((.9, 1.1), repeat=2)), ids=str)
@pytest.mark.parametrize("ends", [10.5, 30, 44, 60, 75, None], ids=lambda at: f"ends-{at}")
@pytest.mark.parametrize("outcome", ["lands", "before", "after", "late", "killed"])
@pytest.mark.parametrize("key", ["lease", "state"])
def test_a_request_under_way_never_lets_two_owners_start(key, outcome, ends, rates):
    """The owner's renewal or save is sent after ten seconds and answered whenever, or never. The next copy looks
    all the time and takes over as early as it may. A start may come ten real seconds after its check."""
    clocks, store = [Clock(), Clock()], SteppedS3()
    first, second = (S3State(store, clock=clock) for clock in clocks)
    local, other = database(), database()
    first.initialize(local)
    assert first.acquire(local)
    worker, checked, taken, under_way = None, None, None, 0
    try:
        for tick in range(0, 170 * 4):
            world = tick / 4
            for clock, rate in zip(clocks, rates):
                clock.now = world * rate
            if world == 10:
                worker = SaveThread(first, local, operation=first.renew if key == "lease" else None)
                while worker.phase != "send":
                    worker.step()
            if world == ends:
                if outcome == "killed":
                    worker.crashed = True
                elif outcome != "lands":
                    store.fault = outcome
                worker.close()
                assert not (in_doubt(first) and first.may_start())
            if first.may_start() and not (outcome == "killed" and worker and worker.done):
                checked = world
                under_way += bool(worker and not worker.done)
            store.land()
            try:
                if taken is None and second.acquire(other):
                    taken = world
            except module.Away:
                pass
            if second.may_start():
                assert checked is None or world - checked > 10, (world, checked)
                assert not first.may_start() or worker.crashed
        assert taken is not None and under_way
    finally:
        if worker:
            worker.close()
        local.close()
        other.close()
