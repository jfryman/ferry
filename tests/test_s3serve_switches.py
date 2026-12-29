"""Independent operator switches survive owner changes and guard actual dispatch."""
import json
import threading

import pytest

from ferry.runner import RunNotStarted, RunRequest
from ferry.s3serve import read_switches, write_switch
from ferry.s3store import StoreError
from ferry.service import Job
from test_s3serve import initialized, owner
from test_s3state import Clock, FakeS3
from test_s3serve_recovery import attach
from test_service import World


def test_switch_off_survives_takeover_and_on_is_a_write(repo, tmp_path):
    world = World(repo, tmp_path / 'world')
    store = FakeS3()
    first = attach(world, store)
    write_switch(store, 'apply', False, 'fixture freeze')
    first.release()
    second = owner(store)
    assert second.claim()
    world.svc.state, world.svc.locks = second.state, second.locks
    assert 'fixture freeze' in world.svc._disabled('apply')
    before = len(store.writes)
    write_switch(store, 'apply', True, 'fixture thaw')
    assert len(store.writes) == before + 1
    assert world.svc.switches(fresh=True)['apply']
    second.release()


@pytest.mark.parametrize('bad', ['off', 'unreadable', 'invalid'])
def test_apply_reads_switch_fresh_before_running_save(repo, tmp_path, bad):
    world = World(repo, tmp_path / 'world')
    store = FakeS3()
    current = attach(world, store)
    assert world.svc.switches()['apply']
    if bad == 'off':
        write_switch(store, 'apply', False, 'queued freeze')
    elif bad == 'unreadable':
        store.away = True
    else:
        store.create('switches', b'{"version":99}')
    before = len(store.writes)
    try:
        with pytest.raises(RunNotStarted):
            with world.svc._execution('homelab', world.sha, 1, [], env={}):
                pytest.fail('apply admitted without a fresh readable on switch')
        assert len(store.writes) == before
    finally:
        store.away = False
        current.release()


def test_first_unreadable_switch_read_keeps_copy_not_ready(monkeypatch):
    store = FakeS3()
    initialized(store)
    original = store.get
    def get(key):
        if key == 'switches':
            raise StoreError('fixture')
        return original(key)
    monkeypatch.setattr(store, 'get', get)
    current = owner(store)
    assert current.claim()
    assert not current.ready()
    monkeypatch.setattr(store, 'get', original)
    current.refresh_switches()
    assert current.ready()
    current.release()


def test_two_operators_preserve_both_switches():
    store = FakeS3()
    barrier = threading.Barrier(2)
    original = store.get
    calls = threading.local()
    def get(key):
        obj = original(key)
        if key == 'switches' and not getattr(calls, 'read', False):
            calls.read = True
            barrier.wait(timeout=3)
        return obj
    store.get = get
    errors = []
    def change(name):
        try:
            write_switch(store, name, False, name + ' freeze')
        except Exception as error:
            errors.append(error)
    threads = [threading.Thread(target=change, args=(name,)) for name in ('apply', 'autoplan')]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(5)
    assert not errors and not any(thread.is_alive() for thread in threads)
    store.get = original
    values, _ = read_switches(store)
    assert not values['apply']['on'] and not values['autoplan']['on']
    assert values['apply']['reason'] == 'apply freeze'
    assert values['autoplan']['reason'] == 'autoplan freeze'


def test_uncertain_switch_write_retains_its_identity():
    store = FakeS3()
    store.fault = 'late'
    write_switch(store, 'apply', False, 'freeze')
    assert len({save.save_id for save in store.writes}) == 1
    values, _ = read_switches(store)
    assert not values['apply']['on']


def test_switch_off_after_queueing_refuses_before_runner(repo, tmp_path):
    from ferry.service import Job
    world = World(repo, tmp_path / 'world')
    store = FakeS3()
    current = attach(world, store)
    world.svc.jobs.put(Job('apply', 1, world.sha, 'writer'))
    write_switch(store, 'apply', False, 'queued freeze')
    result = world.svc.run_job(world.svc.jobs.get_nowait())
    assert result['result'] == 'refused'
    assert 'queued freeze' in str(result['inventories'])
    assert not current.state.safety_rows('running')
    current.release()


def test_s3_cli_show_off_on_and_failed_save(monkeypatch, capsys):
    from types import SimpleNamespace
    from ferry import cli, s3serve
    store = FakeS3()
    monkeypatch.setenv('FERRY_S3_ENDPOINT', 'http://fixture.invalid')
    monkeypatch.setattr(s3serve, 'configured', lambda *args: SimpleNamespace(store=store))
    assert cli.run_switch(SimpleNamespace(what='apply', state='off', reason='fixture freeze')) == 0
    assert 'switched off (S3)' in capsys.readouterr().out
    assert cli.run_switch(SimpleNamespace(what=None)) == 0
    assert 'apply: off (fixture freeze)' in capsys.readouterr().out
    assert cli.run_switch(SimpleNamespace(what='apply', state='on', reason='fixture thaw')) == 0
    assert 'switched on (S3)' in capsys.readouterr().out
    store.away = True
    with pytest.raises(SystemExit, match='no switch change confirmed'):
        cli.run_switch(SimpleNamespace(what='apply', state='off', reason='fixture freeze'))
    assert 'switched' not in capsys.readouterr().out


def test_malformed_timestamp_does_not_kill_polling_and_repair_is_observed(monkeypatch):
    from ferry.s3serve import Persistence
    from test_stop import until
    monkeypatch.setattr(Persistence, 'SWITCH_POLL', .05)
    store = FakeS3()
    initialized(store)
    current = owner(store)
    assert current.claim()
    seen = threading.Event()
    original = store.get
    bad = {'version': 1, 'apply': {'on': False, 'reason': 'bad', 'time': 10**400},
           'autoplan': {'on': True, 'reason': '', 'time': 0}}
    store.create('switches', json.dumps(bad).encode())
    def get(key):
        if key == 'switches' and threading.current_thread().name == 'ferry-s3-switches':
            seen.set()
        return original(key)
    monkeypatch.setattr(store, 'get', get)
    try:
        assert seen.wait(2)
        with pytest.raises(StoreError, match='invalid'):
            current.refresh_switches()
        assert current.switch_thread.is_alive()
        bad['apply'] = {'on': False, 'reason': 'repaired freeze', 'time': 0}
        store.replace('switches', json.dumps(bad).encode(), store.get('switches').etag)
        assert until(lambda: current.switch_values['apply']['reason'] == 'repaired freeze', seconds=2)
        assert current.switch_thread.is_alive()
    finally:
        current.release()


@pytest.mark.parametrize('case', ['off', 'unreadable', 'off while the receipt is renewed'])
def test_switch_is_read_again_in_the_last_check(repo, tmp_path, monkeypatch, case):
    """Applies switched off after "running" was saved: Ansible doesn't start, and nothing is blocked."""
    from test_s3serve import initialized
    world = World(repo, tmp_path / 'world')
    store, clock = FakeS3(), Clock()
    initialized(store)
    current = owner(store, clock)
    assert current.claim()
    world.svc.state, world.svc.locks = current.state, current.locks
    world.svc.settings.job_timeout_minutes = 1
    request = RunRequest('site.yml', 'inventory', check=False)
    renewed = []
    try:
        with pytest.raises(RunNotStarted) as refused:
            with world.svc._execution('homelab', world.sha, 1, [], job=Job('apply'), env={}) as execution:
                assert current.state.safety_rows('running')
                if case == 'off':
                    write_switch(store, 'apply', False, 'incident')
                elif case == 'unreadable':
                    def broken(*args):
                        raise StoreError('switches unreadable')
                    monkeypatch.setattr('ferry.s3serve.read_switches', broken)
                else:
                    clock.now += 4  # the receipt is too old: renew, save, and only then may it start
                    renew = current.remote.renew

                    def switched_off_meanwhile():
                        renewed.append(1)
                        write_switch(store, 'apply', False, 'incident')
                        return renew()
                    monkeypatch.setattr(current.remote, 'renew', switched_off_meanwhile)
                world.svc._start_guard(request, execution)
        assert request.latest_start is None
        assert ('unreadable' if case == 'unreadable' else 'incident') in str(refused.value)
        assert len(renewed) == (case == 'off while the receipt is renewed')
        assert current.state.blocks() == [] and current.state.safety_rows('running') == []
    finally:
        monkeypatch.undo()
        current.release()
