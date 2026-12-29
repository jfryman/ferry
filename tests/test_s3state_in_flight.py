"""A request under way doesn't stand in the way of a start; one that failed or was lost does.

Each case holds the request open with an event, never with a delay. Local fakes only, no hosts.
"""
from contextlib import closing, contextmanager
import json
import threading
from unittest.mock import Mock

import pytest
from ferry.s3state import Away, Fenced, S3State, _decode
from ferry.s3store import Undecided
from ferry.runner import RunNotStarted, RunRequest
from ferry.service import Job, delivery_keys
from test_s3state import FakeS3, Clock, database, setup
from test_s3serve import initialized, owner
from test_s3serve_recovery import attach
from test_service import World, sign


class Task:
    def __init__(self, fn):
        self.value = self.error = None
        self.done = threading.Event()
        def run():
            try:
                self.value = fn()
            except BaseException as error:
                self.error = error
            finally:
                self.done.set()
        self.thread = threading.Thread(target=run, daemon=True)
        self.thread.start()
    def join(self):
        self.thread.join(5)
        assert not self.thread.is_alive(), 'a worker is still running'


class Hold:
    def __init__(self, phase='before', fail=False):
        self.phase, self.fail = phase, fail
        self.entered, self.resume = threading.Event(), threading.Event()
        self.save = None


class HeldS3(FakeS3):
    def __init__(self):
        super().__init__()
        self.holds = {}
    def hold(self, key, phase='before', fail=False):
        hold = Hold(phase, fail)
        self.holds[key] = hold
        return hold
    def _send(self, save):
        hold = self.holds.pop(save.key, None)
        if hold is None:
            return super()._send(save)
        hold.save = save
        if hold.phase == 'after':
            result = super()._send(save)
        hold.entered.set()
        assert hold.resume.wait(8), 'the held PUT was never let go'
        if hold.fail:
            raise Undecided(save)
        return result if hold.phase == 'after' else super()._send(save)


def stop_background(c):
    c.stop.set()
    for thread in (c.renewal, c.recovery, c.switch_thread, c.lifetime):
        if thread:
            thread.join(3)


def discard(c):
    c.claimed = False
    c.release()


@pytest.mark.parametrize('key', ['state', 'lease'])
@pytest.mark.parametrize('phase', ['before', 'after'])
def test_hanging_request_uses_only_last_confirmation(key, phase):
    store, clock, db, node = setup(HeldS3())
    clock.now = 10
    receipt = node.save(db)
    hold = store.hold(key, phase)
    clock.now = 11
    task = Task(lambda: node.save(db) if key == 'state' else node.renew())
    try:
        assert hold.entered.wait(3)
        assert node.may_start() and node.may_start_apply(receipt)
        assert node.confirmed_at == 0 and node._deadline == 40
        clock.now = 39.999
        assert node.may_start() and not node.may_start_apply(receipt)
        clock.now = 40
        assert not node.may_start()
        clock.now = 61
        hold.resume.set()
        task.join()
        assert task.error is None
        assert not node.may_start()
        print(f'HANG key={key} phase={phase}: open before40, closed at40; late answer did not reset send-time')
    finally:
        hold.resume.set()
        task.join()
        db.close()


@pytest.mark.parametrize('key', ['state', 'lease'])
def test_lost_after_takeover_cannot_overlap_ten_second_spawn(key):
    store, slow, db, first = setup(HeldS3())
    fast, target = Clock(), database()
    second = S3State(store, clock=fast)
    assert not second.acquire(target)  # observation at real zero
    slow.now = 9  # renewal/save first send at real10
    hold = store.hold(key)
    task = Task(lambda: first.save(db) if key == 'state' else first.renew())
    try:
        assert hold.entered.wait(3)
        checked = (40 - .000001) / .9
        slow.now, fast.now = checked * .9, checked * 1.1
        assert first.may_start()
        assert not second.acquire(target)
        spawn_limit = checked + 10
        slow.now, fast.now = spawn_limit * .9, spawn_limit * 1.1
        assert not second.acquire(target)
        assert not first.may_start()
        takeover = 60 / 1.1 + .000001
        assert takeover > spawn_limit
        slow.now, fast.now = takeover * .9, takeover * 1.1
        assert second.acquire(target)
        assert not first.may_start()
        hold.resume.set()
        task.join()
        assert isinstance(task.error, Fenced)
        assert not first.may_start() and second.may_start()
        print(f'LOST key={key}: latest-check={checked:.6f} latest-spawn={spawn_limit:.6f} earliest-takeover={takeover:.6f}, old fenced')
    finally:
        hold.resume.set()
        task.join()
        db.close()
        target.close()


@pytest.mark.parametrize('key', ['state', 'lease'])
@pytest.mark.parametrize('fault', ['before', 'after', 'late'])
def test_uncertain_retry_never_reopens_on_send(key, fault):
    store, clock, db, node = setup(HeldS3())
    clock.now = 10
    store.fault = fault
    call = (lambda: node.save(db)) if key == 'state' else node.renew
    with pytest.raises(Away):
        call()
    pending = node._ops[key].pending
    assert pending is not None and node._deadline == 0 and not node.may_start()
    entered, resume = threading.Event(), threading.Event()
    original = store.retry
    def retry(save):
        assert save is pending
        entered.set()
        assert resume.wait(8)
        return original(save)
    store.retry = retry
    clock.now = 15
    task = Task(call)
    try:
        assert entered.wait(3)
        assert not node.may_start()
        if key == 'state':
            node.renew()
            assert not node.may_start(), 'fresh renewal reopened unresolved state'
        resume.set()
        task.join()
        assert task.error is None and node.may_start()
        if key == 'lease':
            assert node.confirmed_at == 10
        print(f'RETRY key={key} fault={fault}: closed throughout retry, exact Save retained')
    finally:
        resume.set()
        task.join()
        db.close()


@pytest.mark.parametrize('key', ['state', 'lease'])
@pytest.mark.parametrize('after_landing', [False, True])
@pytest.mark.parametrize('error_type', [KeyboardInterrupt, MemoryError, RuntimeError])
def test_unexpected_exit_closes_gate(key, after_landing, error_type):
    store, clock, db, node = setup(HeldS3())
    original = store._send
    def broken(save):
        if after_landing:
            original(save)
        raise error_type('synthetic unexpected transport/thread-start failure')
    store._send = broken
    try:
        with pytest.raises(error_type):
            node.save(db) if key == 'state' else node.renew()
        assert getattr(node, '_state_pending' if key == 'state' else '_lease_pending')
        assert not node.may_start()
        print(f'EXCEPTION key={key} landed={after_landing} type={error_type.__name__}: pending=True and closed')
    finally:
        db.close()


@pytest.mark.parametrize('order', [('state', 'lease'), ('lease', 'state')])
@pytest.mark.parametrize('failed', [None, 'state', 'lease'])
def test_state_and_lease_in_parallel(order, failed):
    store, clock, db, node = setup(HeldS3())
    clock.now = 1
    receipt = node.save(db)
    holds = {key: store.hold(key, fail=failed == key) for key in ('state', 'lease')}
    tasks = {'state': Task(lambda: node.save(db)), 'lease': Task(node.renew)}
    try:
        assert all(hold.entered.wait(3) for hold in holds.values())
        assert node.may_start() and node.may_start_apply(receipt)
        for key in order:
            holds[key].resume.set()
            tasks[key].join()
        assert node.may_start() == (failed is None)
        assert all((isinstance(task.error, Away) if key == failed else task.error is None)
                   for key, task in tasks.items())
        print(f'PARALLEL order={order} failed={failed}: ready={node.may_start()}')
    finally:
        for hold in holds.values():
            hold.resume.set()
        for task in tasks.values():
            task.join()
        db.close()


def test_release_has_separate_pre_send_barrier():
    store, clock, db, node = setup(HeldS3())
    hold = store.hold('lease')
    task = Task(node.release)
    try:
        assert hold.entered.wait(3)
        assert node._releasing and node._deadline == 0 and not node.may_start()
        hold.resume.set()
        task.join()
        assert task.error is None and not node.may_start()
        target = database()
        try:
            second = S3State(store, clock=clock)
            assert second.acquire(target)
            assert not node.may_start() and second.may_start()
        finally:
            target.close()
        print('RELEASE: closed before PUT; successor may claim after released answer')
    finally:
        hold.resume.set()
        task.join()
        db.close()


@pytest.mark.parametrize('key', ['state', 'lease'])
def test_lost_closes_before_its_classification_read_finishes(key):
    from ferry.s3store import LOST
    store, clock, db, node = setup(HeldS3())
    entered, resume = threading.Event(), threading.Event()
    original_get = store.get
    store.replace = lambda *args: LOST
    def get(name):
        if name == key:
            entered.set()
            assert resume.wait(8)
        return original_get(name)
    store.get = get
    task = Task(lambda: node.save(db) if key == 'state' else node.renew())
    try:
        assert entered.wait(3)
        assert not node.may_start()
        assert getattr(node, '_state_pending' if key == 'state' else '_lease_pending')
        resume.set()
        task.join()
        assert isinstance(task.error, Fenced)
        print(f'LOST-READ key={key}: closed after Lost and before classification GET answer')
    finally:
        resume.set()
        task.join()
        db.close()


@pytest.mark.parametrize('report_at', [11, 39.999, 40])
def test_drift_and_host_writing_report_follow_confirmed_lease(repo, tmp_path, report_at):
    from ferry import config
    from ferry.engine import Engine
    from ferry.locks import MemoryLocks
    from ferry.sanitize import Redactor
    from fakes import FakeRunner, FakeVCS, ev_stats, stats
    store, clock = HeldS3(), Clock()
    initialized(store)
    c = owner(store, clock)
    assert c.claim()
    stop_background(c)
    clock.now = 10
    hold = store.hold('lease')
    renewing = Task(c.remote.renew)
    try:
        assert hold.entered.wait(3)
        cfg = config.load(repo / 'ferry.yaml')
        runner = FakeRunner(([ev_stats(**{'fixture-host': stats(ok=1)})], 0), ([ev_stats()], 0))
        real_run = runner.run
        def run(req):
            result = real_run(req)
            if len(runner.requests) == 1:
                clock.now = report_at
            return result
        runner.run = run
        eng = Engine(cfg, repo, runner, FakeVCS(), MemoryLocks(),
                     Redactor([], [], [], environ={}), clock,
                     start_guard=lambda req, execution: c.start(req, execution, refusal=lambda: None))
        clock.now = 11
        eng.drift('fixture-sha', out_dir=tmp_path / 'report')
        assert len(runner.requests) == (2 if report_at < 40 else 1)
        if report_at < 40:
            assert not runner.requests[1].check and runner.requests[1].playbook.endswith('drift_report.yml')
        clock.now = 40
        with pytest.raises(RunNotStarted):
            eng._run(RunRequest('site.yml', 'inventory', check=True), None)
        print(f'DRIFT report_at={report_at}: fake runs={len(runner.requests)}, new plan closed at40')
    finally:
        hold.resume.set()
        renewing.join()
        discard(c)


@pytest.mark.parametrize('kind', ['first-sight', 'open-ack', 'start-ack'])
def test_readiness_does_not_ack_own_unconfirmed_save(repo, tmp_path, monkeypatch, kind):
    world = World(repo, tmp_path / 'world')
    store, clock = HeldS3(), Clock()
    c = attach(world, store, clock)
    stop_background(c)
    notes, edits, statuses, responded = [], [], [], []
    monkeypatch.setattr(world.svc.vcs, 'post_note', lambda *a: notes.append(a))
    monkeypatch.setattr(world.svc.vcs, 'edit_note', lambda *a: edits.append(a))
    monkeypatch.setattr(world.svc.vcs, 'set_status', lambda *a: statuses.append(a))
    job = Job('plan', 1, world.sha, 'fixture-user', ack=10 if kind == 'start-ack' else 0)
    if kind == 'start-ack':
        job.id = c.state.open_job(dict(action='plan', pr=1, sha=world.sha, user='fixture-user', started=0))
    hold = store.hold('state')
    if kind == 'first-sight':
        body = b'{}'
        headers = {'X-GitHub-Event': 'ping', 'X-GitHub-Delivery': 'review-held-delivery',
                   'X-Hub-Signature-256': sign(body)}
        call = lambda: world.svc.receive(headers, body, respond=lambda *a: responded.append(a))
    else:
        call = lambda: (world.svc._open_ack(job) if kind == 'open-ack' else world.svc._start_ack(job))
    task = Task(call)
    try:
        assert hold.entered.wait(3)
        assert c.ready() and c.accepting()
        assert not task.done.is_set()
        assert not notes and not edits and not statuses and not responded
        hold.resume.set()
        task.join()
        assert task.error is None
        print(f'PUBLICATION kind={kind}: ready=True but no ack/status/HTTP success before own save')
    finally:
        hold.resume.set()
        task.join()
        discard(c)


def test_execution_waits_for_own_running_row_and_newer_receipt_keeps_it(repo, tmp_path, monkeypatch):
    world = World(repo, tmp_path / 'world')
    store, clock = HeldS3(), Clock()
    c = attach(world, store, clock)
    stop_background(c)
    world.svc.settings.job_timeout_minutes = 1
    captured = []
    original = world.svc.inventory_blocks.execution
    @contextmanager
    def with_later_save(*args, **kwargs):
        with original(*args, **kwargs) as execution:
            own = c.receipt
            c.state.saw_pusher(1, 'unrelated-writer', 0)
            assert c.receipt.sequence > own.sequence
            yield execution
    monkeypatch.setattr(world.svc.inventory_blocks, 'execution', with_later_save)
    hold = store.hold('state')
    def execute():
        try:
            with world.svc._execution('homelab', world.sha, 1, [], env={}) as execution:
                assert execution['receipt'] is c.receipt
                _, raw = _decode(store.get('state').body)
                captured.append((dict(execution), raw))
                raise RunNotStarted('review intentionally starts no real job')
        except RunNotStarted:
            pass
    task = Task(execute)
    try:
        assert hold.entered.wait(3)
        assert c.ready() and not captured and c.state.safety_rows('running')
        _, raw = _decode(store.get('state').body)
        import sqlite3
        with sqlite3.connect(':memory:') as db:
            db.deserialize(raw)
            assert db.execute("SELECT COUNT(*) FROM inventory_safety WHERE kind='running'").fetchone()[0] == 0
        hold.resume.set()
        task.join()
        assert task.error is None and len(captured) == 1
        execution, raw = captured[0]
        with sqlite3.connect(':memory:') as db:
            db.deserialize(raw)
            row = db.execute("SELECT row FROM inventory_safety WHERE kind='running'").fetchone()
            assert row and json.loads(row[0])['run_id'] == execution['run_id']
        print('RECEIPT: no execution yielded while own running save held; selected newer receipt contains exact run_id')
    finally:
        hold.resume.set()
        task.join()
        discard(c)
