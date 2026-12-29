"""Service S3 slice: durable mutation returns, explicit setup and ownership lifecycle."""
import os
from types import SimpleNamespace

import pytest

from ferry.locks import new_lock
from ferry.s3serve import Persistence, PrefixedStore, configured
from ferry.s3state import Away, Fenced, InvalidState, S3State
from test_s3state import Clock, FakeS3


def owner(store, clock=None):
    return Persistence(S3State(store, clock=clock))


def initialized(store):
    owner(store).initialize()


def test_explicit_setup_and_private_copy(tmp_path, monkeypatch):
    monkeypatch.setenv('FERRY_WORKDIR', str(tmp_path))
    store = FakeS3()
    first = owner(store)
    with pytest.raises(ValueError, match='s3-init'):
        first.claim()
    first.release()
    initialized(store)
    with pytest.raises(ValueError, match='existing lease or state'):
        owner(store).initialize()
    current = owner(store)
    assert current.claim()
    assert os.stat(current.path.parent).st_mode & 0o777 == 0o700
    assert not current.path.is_relative_to(tmp_path)
    current.state.initialize()
    current.locks.initialize()
    current.release()


def test_confirmed_mutations_survive_handover():
    store = FakeS3()
    initialized(store)
    first = owner(store)
    assert first.claim()
    first.state.initialize()
    first.locks.initialize()
    assert first.state.first_sight(['delivery'], 1)
    first.state.saw_head(1, 'a' * 40, 1)
    first.state.saw_pusher(1, 'writer', 1)
    job = first.state.open_job(dict(action='plan', pr=1, sha='a' * 40, user='writer', started=1))
    first.state.update_job(job, {'result': 'running'})
    first.state.safety_put('running', 'run1', {'run_id': 'run1', 'inventory': 'staging'})
    first.locks.try_acquire(new_lock('staging', 1, 'a' * 40, 'writer'))
    first.release()
    second = owner(store)
    assert second.claim()
    assert not second.state.first_sight(['delivery'], 2)
    assert second.state.head_since(1, 'a' * 40) == 1
    assert second.state.pushers(1) == {'writer'}
    assert second.state.unfinished_jobs()[0]['result'] == 'running'
    assert second.state.safety_rows('running')[0]['run_id'] == 'run1'
    assert second.locks.get('staging').holder == 1
    second.release()


def test_failed_save_is_not_success_and_reads_do_not_save():
    store = FakeS3()
    initialized(store)
    current = owner(store)
    assert current.claim()
    current.state.initialize()
    before = len(store.writes)
    assert current.state.jobs() == []
    assert len(store.writes) == before
    store.away = True
    with pytest.raises(Away):
        current.state.saw_head(1, 'b' * 40, 3)
    store.away = False
    current.persist()
    current.release()
    second = owner(store)
    assert second.claim()
    assert second.state.head_since(1, 'b' * 40) == 3
    second.release()


def test_nested_state_method_has_one_save():
    store = FakeS3()
    initialized(store)
    current = owner(store)
    assert current.claim()
    before = len(store.writes)
    current.state.block_put({'run_id': 'run1', 'inventory': 'staging'})
    assert len(store.writes) == before + 1
    current.release()


def test_standby_then_crash_takeover_keeps_locks_without_global_wait():
    store = FakeS3()
    initialized(store)
    clock = Clock()
    first = owner(store, clock)
    assert first.claim()
    first.locks.initialize()
    first.locks.try_acquire(new_lock('staging', 1, 'a' * 40, 'writer'))
    first.state.open_job(dict(action='plan', pr=1, sha='a' * 40, user='writer', started=1))
    second = owner(store, clock)
    assert not second.claim()
    clock.now = 60
    assert second.claim()
    second.recovered(SimpleNamespace(settings=SimpleNamespace(job_timeout_minutes=2), runs=None))
    assert second.ready()
    assert second.locks.get('staging').holder == 1
    second.release()
    first.claimed = False
    first.release()


@pytest.mark.parametrize('bad,match', [
    ({'FERRY_JOB_TIMEOUT_MINUTES': '0'}, 'positive FERRY_JOB_TIMEOUT_MINUTES'),
    ({'FERRY_JOB_TIMEOUT_MINUTES': 'nan'}, 'positive FERRY_JOB_TIMEOUT_MINUTES'),
    ({'FERRY_S3_STATE_BUCKET': ''}, 'FERRY_S3_STATE_BUCKET'),
])
def test_s3_configuration_rejects_conflicts(bad, match):
    values = {'FERRY_S3_ENDPOINT': 'http://localhost:9000', 'FERRY_S3_STATE_BUCKET': 'state',
              'FERRY_JOB_TIMEOUT_MINUTES': '1', **bad}
    with pytest.raises(ValueError, match=match):
        configured(values.get, lambda *args: None)


def test_renewal_does_not_wait_for_a_state_save(monkeypatch):
    import threading
    store = FakeS3()
    initialized(store)
    clock = Clock()
    current = owner(store, clock)
    assert current.claim()
    entered, finish, renewed = threading.Event(), threading.Event(), threading.Event()
    original_save = current.remote.save
    original_renew = current.remote.renew
    def slow_save(database):
        entered.set()
        assert finish.wait(8)
        return original_save(database)
    def renewal():
        original_renew()
        renewed.set()
    monkeypatch.setattr(current.remote, 'save', slow_save)
    monkeypatch.setattr(current.remote, 'renew', renewal)
    thread = threading.Thread(target=current.persist)
    thread.start()
    try:
        assert entered.wait(2)
        clock.now = 11
        assert renewed.wait(4)
        assert thread.is_alive()
    finally:
        finish.set()
        thread.join(5)
        current.release()


def test_s3_takeover_never_edits_previous_owner_ack(repo, tmp_path):
    from test_service import World
    from ferry.service import Job
    world = World(repo, tmp_path / 'world')
    store = FakeS3()
    initialized(store)
    persistence = owner(store)
    assert persistence.claim()
    world.svc.state = persistence.state
    persistence.old_jobs = {7}
    edits = []
    world.svc.vcs.edit_note = lambda *args: edits.append(args)
    assert not world.svc._edit_ack(Job('plan', 1, world.sha, 'writer', id=7, ack=10), 'closed')
    assert edits == []
    assert world.svc._edit_ack(Job('plan', 1, world.sha, 'writer', id=8, ack=11), 'closed')
    assert len(edits) == 1
    persistence.release()


def test_operator_run_rows_use_same_snapshot_and_survive_handover():
    import sqlite3
    from ferry.runs import Runs
    store = FakeS3()
    initialized(store)
    first = owner(store)
    assert first.claim()
    with sqlite3.connect(first.path) as database:
        database.execute('CREATE TABLE runs (id TEXT PRIMARY KEY, data TEXT NOT NULL)')
    run_store = Runs.__new__(Runs)
    run_store.svc = SimpleNamespace(state=first.state)
    run_store.path = first.path
    run_store.save({'run_id': 'operator1', 'state': 'active', 'lease_expires_at': 100})
    first.release()
    second = owner(store)
    assert second.claim()
    with sqlite3.connect(second.path) as database:
        assert database.execute('SELECT id FROM runs').fetchall() == [('operator1',)]
    second.release()


def test_takeover_recovers_block_without_unlocking_previous_run(repo, tmp_path):
    from test_service import World
    store = FakeS3()
    initialized(store)
    first = owner(store)
    assert first.claim()
    first.locks.initialize()
    first.locks.try_acquire(new_lock('homelab', 1, 'a' * 40, 'writer'))
    first.state.safety_put('running', 'cutoff1', dict(run_id='cutoff1', inventory='homelab', sha='a' * 40,
        pr=1, job=None, hosts=['ntp-1'], started=1, deadline=61))
    first.release()
    second = owner(store)
    assert second.claim()
    world = World(repo, tmp_path / 'world')
    world.svc.state = second.state
    world.svc.locks = second.locks
    world.svc.settings.job_timeout_minutes = 1
    second.recovered(world.svc)
    world.svc.inventory_blocks.recover()
    assert second.state.blocks()[0]['run_id'] == 'cutoff1'
    assert second.locks.get('homelab').holder == 1
    assert second.ready()
    assert world.svc.inventory_blocks.refusal('homelab')
    assert world.svc.inventory_blocks.refusal('other') is None
    world.svc.recover_drift()
    assert not world.svc._drift_recovery_pending
    assert second.locks.get('homelab').holder == 1
    second.release()


def test_finished_operator_deletion_survives_crash_without_shutdown_save():
    import sqlite3
    from ferry.runs import Runs
    store = FakeS3()
    initialized(store)
    clock = Clock()
    first = owner(store, clock)
    assert first.claim()
    first.locks.initialize()
    svc = SimpleNamespace(settings=SimpleNamespace(run_oidc_issuer='https://example.test', run_oidc_audience='ferry'),
                          clock=lambda: 100, state=first.state, locks=first.locks,
                          metrics=SimpleNamespace(job_done=lambda *args, **kwargs: None))
    runs = Runs(svc)
    runs.initialize()
    run = dict(run_id='finished1', mode='apply', state='active', inventory='staging', holder='operator',
               subject='person', started=0, lease_expires_at=200)
    first.locks.try_acquire(new_lock('staging', 'operator', 'a' * 40, 'person'))
    runs.save(run)
    runs.complete(run, 'ok')
    # No release/final save: a new process sees only snapshots already confirmed.
    second = owner(store, clock)
    assert not second.claim()
    clock.now = 60
    assert second.claim()
    with sqlite3.connect(second.path) as database:
        assert database.execute('SELECT count(*) FROM runs').fetchone()[0] == 0
    assert second.locks.get('staging') is None
    second.release()
    first.claimed = False
    first.release()


def test_operator_delete_requires_save_but_operator_reads_do_not():
    import sqlite3
    from contextlib import closing
    store = FakeS3()
    initialized(store)
    current = owner(store)
    assert current.claim()
    with sqlite3.connect(current.path) as database:
        database.execute('CREATE TABLE runs (id TEXT PRIMARY KEY, data TEXT)')
    with closing(current.operator_connection()) as database:
        database.execute("INSERT INTO runs VALUES ('pending', '{}')")
    before = len(store.writes)
    with closing(current.operator_connection()) as database:
        assert database.execute('SELECT count(*) FROM runs').fetchone()[0] == 1
    assert len(store.writes) == before
    store.away = True
    with pytest.raises(Away), closing(current.operator_connection()) as database:
        database.execute("DELETE FROM runs WHERE id = 'pending'")
    store.away = False
    current.persist()
    current.release()
    second = owner(store)
    assert second.claim()
    with sqlite3.connect(second.path) as database:
        assert database.execute('SELECT count(*) FROM runs').fetchone()[0] == 0
    second.release()


def test_run_only_constructor_preserves_configured_job_limit(tmp_path, monkeypatch):
    from ferry import cli, service
    from ferry.workspace import Workspace
    (tmp_path / 'token').write_text('fixture')
    (tmp_path / 'ferry.yaml').write_text('inventories:\n  - {name: staging, path: inventory}\n')
    settings = dict(FERRY_JOB_TIMEOUT_MINUTES='2', FERRY_S3_ENDPOINT='http://fixture',
                    FERRY_RUN_REPO_URL='https://example.test/repo',
                    FERRY_RUN_REPO_TOKEN_FILE=str(tmp_path / 'token'), FERRY_DEFAULT_BRANCH='main',
                    FERRY_RUN_OIDC_ISSUER='https://example.test', FERRY_RUN_OIDC_AUDIENCE='ferry',
                    FERRY_RUN_ALLOWED_SUBJECTS='person', FERRY_OPENBAO_ADDR='https://example.test',
                    FERRY_OPENBAO_JWT_FILE=str(tmp_path / 'token'), FERRY_WORKDIR=str(tmp_path / 'work'))
    for name, value in settings.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(Workspace, 'main', lambda *args: (tmp_path, 'a' * 40))
    monkeypatch.setattr(cli, '_service_stores', lambda *args: {})
    monkeypatch.setattr(cli, '_openbao', lambda: None)
    monkeypatch.setattr(service, 'Service', lambda **kwargs: SimpleNamespace(**kwargs))
    svc = cli._build_run_only_service()
    assert svc.settings.job_timeout_minutes == 2
    store = FakeS3()
    initialized(store)
    clock = Clock()
    current = owner(store, clock)
    assert current.claim()
    current.state.open_job(dict(action='plan', pr=1, started=0))
    svc.runs = None
    current.recovered(svc)
    assert current.ready()
    current.release()


@pytest.mark.parametrize('existing', ['lease', 'state'])
def test_init_refuses_either_existing_object_without_writing_other(existing):
    store = FakeS3()
    initialized(store)
    del store.objects['state' if existing == 'lease' else 'lease']
    before = len(store.writes)
    with pytest.raises(ValueError, match='existing lease or state'):
        owner(store).initialize()
    assert set(store.objects) == {existing}
    assert len(store.writes) == before


def test_private_directory_ignores_executor_controlled_tempdir(tmp_path, monkeypatch):
    import tempfile
    monkeypatch.setenv('FERRY_WORKDIR', str(tmp_path))
    monkeypatch.setattr(tempfile, 'tempdir', str(tmp_path))
    current = owner(FakeS3())
    assert not current.path.resolve().is_relative_to(tmp_path.resolve())
    assert os.stat(current.path.parent).st_mode & 0o777 == 0o700
    current.release()


@pytest.mark.parametrize('prefix, start', [('', ''), ('ferry/one', 'ferry/one/')])
def test_prefix_is_added_to_every_key_and_taken_off_listed_ones(prefix, start):
    remote = FakeS3()
    remote.list = lambda wanted: sorted(key for key in remote.objects if key.startswith(wanted))
    store = PrefixedStore(remote, prefix)
    store.add('followups/run/1', b'first')
    store.create('lease', b'owner')
    assert set(remote.objects) == {start + 'followups/run/1', start + 'lease'}
    assert store.list('followups/run/') == ['followups/run/1']
    assert store.get('followups/run/1').body == b'first'


@pytest.mark.parametrize('name', ['FERRY_LOCK_DB', 'FERRY_AUDIT_DB'])
def test_s3_local_path_is_ignored_only_when_no_file_exists(tmp_path, caplog, name):
    path = tmp_path / 'legacy.sqlite'
    values = {'FERRY_S3_ENDPOINT': 'http://localhost:9000', 'FERRY_S3_STATE_BUCKET': 'state',
              'FERRY_JOB_TIMEOUT_MINUTES': '1', name: str(path)}
    with caplog.at_level('INFO'):
        assert configured(values.get, lambda *args: lambda: 'fixture') is not None
    assert name in caplog.text and 'no effect' in caplog.text
    path.write_bytes(b'old state')
    with pytest.raises(ValueError, match='old local state') as error:
        configured(values.get, lambda *args: lambda: 'fixture')
    assert str(path) in str(error.value) and 'unset' in str(error.value)


def test_s3_init_refuses_in_one_line(monkeypatch, capsys):
    from ferry.cli import main
    monkeypatch.setenv('FERRY_S3_ENDPOINT', 'http://localhost:9000')
    monkeypatch.setenv('FERRY_JOB_TIMEOUT_MINUTES', '0')
    assert main(['s3-init']) == 1
    text = capsys.readouterr().err
    assert text.startswith('ferry s3-init: ') and len(text.splitlines()) == 1
    assert 'Traceback' not in text


def test_s3_switch_default_remains_explicitly_node_local(tmp_path, monkeypatch):
    from ferry.cli import _switch_dir
    monkeypatch.setenv('FERRY_S3_ENDPOINT', 'http://localhost:9000')
    monkeypatch.setenv('FERRY_LOCK_DB', str(tmp_path / 'state' / 'locks.db'))
    monkeypatch.delenv('FERRY_SWITCH_DIR', raising=False)
    assert _switch_dir() == str(tmp_path / 'state')


def test_expired_owner_is_detected_without_waiting_for_gateway(monkeypatch):
    from test_stop import until
    clock, store = Clock(), FakeS3()
    initialized(store)
    current = owner(store, clock)
    assert current.claim()
    blocked = __import__('threading').Event()
    release = __import__('threading').Event()
    def hanging():
        blocked.set()
        release.wait(5)
    monkeypatch.setattr(current.remote, 'renew', hanging)
    clock.now = 11
    try:
        assert blocked.wait(2)
        clock.now = 61
        assert until(lambda: current.failure is not None, seconds=2)
        assert 'maximum lifetime' in current.failure_note
        assert not current.ready()
    finally:
        release.set()
        current.release()


def test_losing_standby_race_gets_a_fresh_remote_not_a_failure(monkeypatch):
    store = FakeS3()
    initialized(store)
    current = owner(store)
    old = current.remote
    monkeypatch.setattr(old, 'acquire', lambda path: (_ for _ in ()).throw(Fenced()))
    assert not current.claim()
    assert current.remote is not old and current.remote.owner != old.owner
    assert current.failure is None
    assert current.claim()
    current.release()


def test_bucket_versioning_is_forwarded_without_object_prefix():
    store = PrefixedStore(FakeS3(), 'fixture/prefix')
    assert store.versioning() == 'off'


def test_long_standby_then_uncertain_read_does_not_expire_fresh_owner(monkeypatch):
    from test_stop import until
    from ferry.s3state import Away
    store, clock = FakeS3(), Clock()
    initialized(store)
    first = owner(store, clock)
    assert first.claim()
    candidate = owner(store, clock)
    assert not candidate.claim()
    clock.now = 60
    assert candidate.claim()
    assert candidate.remote.confirmed_at == 60
    store.away = True
    with pytest.raises(Away):
        candidate.remote.renew()
    assert candidate.remote.confirmed_at == 60
    clock.now = 61
    assert not candidate.remote.lease_over()
    assert not until(lambda: candidate.failure is not None, seconds=.4)
    store.away = False
    candidate.release()
    first.claimed = False
    first.release()


def test_s3_init_unsafe_bucket_is_one_line_without_local_fallback(monkeypatch, capsys):
    from ferry import cli, s3serve
    store = FakeS3()
    store.versioning = lambda: 'enabled'
    monkeypatch.setattr(s3serve, 'configured', lambda *args: S3State(store))
    assert cli.main(['s3-init']) == 1
    text = capsys.readouterr().err
    assert len(text.splitlines()) == 1
    assert 'never-versioned' in text and 'Traceback' not in text
