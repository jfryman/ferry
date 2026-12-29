"""Receipt/certificate admission at the real execution and executor boundaries."""
import base64
import json
import sqlite3
import zlib
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from ferry.runner import RunNotStarted, RunRequest
from ferry.service import Job
from test_s3serve import initialized, owner
from test_s3state import Clock, FakeS3
from test_service import World, clean_run
from test_executor import executor



def test_apply_requires_running_evidence_and_refreshes_a_stale_receipt():
    store, clock = FakeS3(), Clock()
    initialized(store)
    current = owner(store, clock)
    assert current.claim()
    request = RunRequest('site.yml', 'inventory', check=False)
    with pytest.raises(RunNotStarted, match='no saved'):
        current.start(request, refusal=lambda: None)
    current.state.safety_put('running', 'r1', {'run_id': 'r1', 'deadline': 60})
    receipt = current.receipt
    clock.now = 4
    current.start(request, {'receipt': receipt}, refusal=lambda: None)
    assert request.latest_start == 7
    assert current.receipt is not receipt
    store.away = True
    clock.now = 8
    current.START_WAIT = 0
    with pytest.raises(RunNotStarted, match="S3 didn't answer"):
        current.start(request, {'receipt': current.receipt}, refusal=lambda: None)
    store.away = False
    current.release()


def test_apply_receipt_retries_are_bounded(monkeypatch):
    store = FakeS3()
    initialized(store)
    current = owner(store)
    assert current.claim()
    current.state.safety_put('running', 'r1', {'run_id': 'r1'})
    renew = Mock()
    monkeypatch.setattr(current.remote, 'may_start_apply', lambda receipt: False)
    monkeypatch.setattr(current.remote, 'renew', renew)
    with pytest.raises(RunNotStarted):
        current.start(RunRequest('', '', check=False), {'receipt': current.receipt}, refusal=lambda: None)
    assert renew.call_count == 2
    assert current.state.blocks() == []
    current.release()


@pytest.mark.parametrize('certificate', [None, 159])
def test_certificate_must_cover_full_job_limit_before_running_save(repo, tmp_path, certificate):
    world = World(repo, tmp_path / 'world')
    store = FakeS3()
    initialized(store)
    current = owner(store)
    assert current.claim()
    world.svc.state = current.state
    world.svc.bao = object()
    world.svc.clock = lambda: 100
    world.svc.settings.job_timeout_minutes = 1
    env = {} if certificate is None else {'FERRY_CERTIFICATE_EXPIRES_AT': str(certificate)}
    with pytest.raises(RunNotStarted, match='certificate'):
        with world.svc._execution('homelab', world.sha, 1, [], job=Job('apply'), env=env):
            pytest.fail('invalid certificate admitted')
    assert current.state.safety_rows('running') == []
    assert current.state.blocks() == []
    current.release()


def test_execution_saves_evidence_before_runner_and_sets_deadline(repo, tmp_path):
    world = World(repo, tmp_path / 'world')
    store, clock = FakeS3(), Clock()
    initialized(store)
    current = owner(store, clock)
    assert current.claim()
    world.svc.state = current.state
    world.svc.locks = current.locks
    world.svc.settings.job_timeout_minutes = 1
    request = RunRequest('site.yml', 'inventory', check=False)
    with world.svc._execution('homelab', world.sha, 1, [], job=Job('apply'), env={}) as execution:
        [row] = current.state.safety_rows('running')
        snapshot = json.loads(zlib.decompress(store.get('state').body))
        saved = tmp_path / 'saved.sqlite'
        saved.write_bytes(base64.b64decode(snapshot['database']))
        with sqlite3.connect(saved) as db:
            assert db.execute("SELECT COUNT(*) FROM inventory_safety WHERE kind='running'").fetchone()[0] == 1
        assert row['run_id'] == execution['run_id']
        assert row['deadline'] is not None
        world.svc._start_guard(request, execution)
        assert request.latest_start == 3
        from ferry.results import parse_events
        events, rc = clean_run()
        execution['result'] = parse_events(events, 'FERRY_HOST_BUSY', rc=rc)
    current.release()


def test_expired_executor_request_does_not_spawn(executor):
    from ferry.executor import ExecutorRunner, ExecutorNotStarted
    socket, checkout, process = executor
    runner = ExecutorRunner(socket, checkout, 'BUSY')
    req = RunRequest('site.yml', 'inventory', check=False, latest_start=1)
    assert runner.request(req)['latest_start'] == 1
    with pytest.raises(ExecutorNotStarted, match='receipt expired'):
        runner.run(req)
    assert process.poll() is None


def test_local_runner_rejects_expired_start_before_popen(tmp_path, monkeypatch):
    from ferry.runner import AnsibleRunner
    popen = Mock()
    monkeypatch.setattr('ferry.runner.subprocess.Popen', popen)
    with pytest.raises(RunNotStarted, match='receipt expired'):
        AnsibleRunner(tmp_path, 'BUSY').run(RunRequest('', '', check=False, latest_start=1))
    popen.assert_not_called()


def test_fenced_guard_never_dispatches_or_writes_cleanup(repo, tmp_path, monkeypatch):
    from ferry.s3state import Fenced
    world = World(repo, tmp_path / 'world')
    store = FakeS3()
    initialized(store)
    current = owner(store)
    assert current.claim()
    world.svc.state = current.state
    world.svc.locks = current.locks
    before = []
    def fenced(*args, **kwargs):
        before.append(store.get('state').body)
        raise Fenced()
    monkeypatch.setattr(current, 'start', fenced)
    with pytest.raises(Fenced):
        with world.svc._execution('homelab', world.sha, 1, [], env={}) as execution:
            world.svc._start_guard(RunRequest('', '', check=False), execution)
            pytest.fail('fenced run dispatched')
    assert store.get('state').body == before[0]
    assert current.failure is not None
    current.claimed = False
    current.release()


def test_away_after_running_save_refuses_without_block_and_cleanup_recovers(repo, tmp_path):
    from ferry.s3state import Away
    world = World(repo, tmp_path / 'world')
    store, clock = FakeS3(), Clock()
    initialized(store)
    current = owner(store, clock)
    assert current.claim()
    world.svc.state = current.state
    world.svc.locks = current.locks
    with pytest.raises(RunNotStarted):
        with world.svc._execution('homelab', world.sha, 1, [], env={}) as execution:
            store.away = True
            clock.now = 4
            current.START_WAIT = 0
            world.svc._start_guard(RunRequest('', '', check=False), execution)
            pytest.fail('unconfirmed run dispatched')
    assert current.state.safety_rows('running') == []
    assert current.state.blocks() == []
    store.away = False
    current.remote.renew()
    current.persist()
    current.release()
    next_owner = owner(store)
    assert next_owner.claim()
    assert next_owner.state.safety_rows('running') == []
    assert next_owner.state.blocks() == []
    next_owner.release()
