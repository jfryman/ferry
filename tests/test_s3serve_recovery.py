"""Durability/publication ordering, recovery scans, and terminal fencing."""
import json
import threading
from unittest.mock import Mock

import pytest

from ferry.runner import RunRequest
from ferry.service import Job, STANDBY
from ferry.s3state import Away, Fenced
from test_s3serve import initialized, owner
from test_s3state import Clock, FakeS3
from test_service import World, clean_run, sign, NOW_ISO
from test_gitlab_service import World as GitLabWorld
from fakes import FakeRunner


def clean_result():
    return FakeRunner(clean_run()).run(RunRequest('', ''))


def attach(world, store, clock=None):
    initialized(store)
    current = owner(store, clock)
    assert current.claim()
    world.svc.state = current.state
    world.svc.locks = current.locks
    return current


def test_completed_apply_waits_for_immutable_record_then_state_before_publication(repo, tmp_path, monkeypatch):
    world = World(repo, tmp_path / 'world')
    store, clock = FakeS3(), Clock()
    current = attach(world, store, clock)
    request = RunRequest('', '', check=False)
    result = clean_result()
    notes = []
    monkeypatch.setattr(world.svc.vcs, 'post_note', lambda change, body: notes.append(body))
    pauses = []
    def resume():
        pauses.append(clock.now)
        clock.now += 31
        if len(pauses) == 3:
            store.away = False
    current.pause = resume
    with world.svc._execution('homelab', world.sha, 1, [], env={}) as execution:
        store.away = True
        world.svc._finish_guard(request, result, execution)
        assert len(notes) == 1 and 'cannot save' in notes[0]
        rows = current.state.safety_rows('result')
        assert rows[0]['run_id'] == execution['run_id']
        assert current.remote.read_run(execution['run_id']) is not None
        # This stands at Engine's normal publication point: all durable evidence is now present.
        assert not any('late result' in note for note in notes)
        execution['result'] = result
    writes = [save.key for save in store.writes]
    record_at = next(i for i, key in enumerate(writes) if key.startswith('runs/'))
    assert 'state' in writes[record_at + 1:]
    assert current.state.blocks() == []
    current.local.finished = False
    current.release()


def test_state_only_outage_still_gets_one_minute_notice(repo, tmp_path, monkeypatch):
    world = World(repo, tmp_path / 'world')
    store, clock = FakeS3(), Clock()
    current = attach(world, store, clock)
    notes = []
    monkeypatch.setattr(world.svc.vcs, 'post_note', lambda change, body: notes.append(body))
    original = current.remote.save
    attempts = []
    def save(database):
        attempts.append(clock.now)
        if len(attempts) < 4:
            clock.now += 31
            raise Away()
        return original(database)
    row = dict(run_id='dispatch-test', pr=1, inventory='homelab', sha=world.sha, job=1)
    current.state.safety_put('running', row['run_id'], row)
    monkeypatch.setattr(current.remote, 'save', save)
    current.pause = lambda: None
    world.svc._finish_guard(RunRequest('', '', check=False), clean_result(), {'run_id': row['run_id']})
    assert len(notes) == 1 and 'cannot save' in notes[0]
    current.local.finished = False
    current.release()


def test_fenced_result_is_archived_and_appended_without_any_state_put(repo, tmp_path, monkeypatch):
    world = World(repo, tmp_path / 'world')
    store, first_clock, second_clock = FakeS3(), Clock(), Clock()
    first = attach(world, store, first_clock)
    row = dict(run_id='running-test', pr=1, inventory='homelab', sha=world.sha, job=1,
               started=world.svc.clock(), deadline=world.svc.clock()+60, hosts=[])
    first.state.safety_put('running', row['run_id'], row)
    second = owner(store, second_clock)
    assert not second.claim()
    second_clock.now = 61
    assert second.claim()
    with pytest.raises(Fenced):
        first.remote.renew()
    first.failure = Fenced()
    state_before = store.get('state').body
    notes, edits = [], []
    monkeypatch.setattr(world.svc.vcs, 'post_note', lambda change, body: notes.append(body))
    monkeypatch.setattr(world.svc.vcs, 'edit_note', lambda *args: edits.append(args))
    with pytest.raises(Fenced):
        world.svc._finish_guard(RunRequest('', '', check=False), clean_result(), {'run_id': row['run_id']})
    assert store.get('state').body == state_before
    assert second.remote.read_run(row['run_id']) is not None
    assert len(notes) == 1 and 'late result' in notes[0]
    assert edits == []
    with pytest.raises(Fenced):
        first.state.safety_drop('running', row['run_id'])
    assert store.get('state').body == state_before
    first.release()
    second.release()


@pytest.mark.parametrize('fault', ['before', 'after'])
def test_refused_seen_save_is_forgotten_locally_and_redelivery_is_harmless(repo, tmp_path, fault):
    world = World(repo, tmp_path / 'world')
    store = FakeS3()
    current = attach(world, store)
    body = json.dumps({'repository': {'full_name': 'acme/ansible'}}).encode()
    headers = {'X-GitHub-Event': 'ping', 'X-GitHub-Delivery': 'redelivered', 'X-Hub-Signature-256': sign(body)}
    store.fault = fault
    assert world.svc.receive(headers, body) == (503, STANDBY)
    current.persist()
    current.remote.renew()
    from test_stop import until
    assert until(current.ready, seconds=4)
    assert world.svc.receive(headers, body) == (200, 'pong')
    assert world.svc.receive(headers, body) == (200, 'duplicate delivery')
    current.release()


@pytest.mark.parametrize('kind', ['github', 'gitlab'])
def test_scan_recovers_push_and_close_with_catchup_off_and_never_replays_comments(repo, tmp_path, kind):
    world = (World if kind == 'github' else GitLabWorld)(repo, tmp_path / 'world')
    store = FakeS3()
    current = attach(world, store)
    world.svc.settings.catchup_interval_minutes = 0
    if kind == 'github':
        row = world.pr_event()['pull_request']
        world.gh.routes[('GET', '/repos/acme/ansible/pulls')] = [row]
    else:
        row = {**world.mr_json(), 'source_project_id': 9, 'target_project_id': 9}
        world.gl.routes[('GET', '/projects/acme%2Fansible/merge_requests')] = [row]
    world.svc.scan_changes()
    assert world.svc.jobs.qsize() == 1
    job = world.svc.jobs.get_nowait()
    assert job.action == 'plan' and job.sha == world.sha
    assert current.state.head_since(1, world.sha) is not None
    world.svc.scan_changes()
    assert world.svc.jobs.empty()
    if kind == 'github':
        world.gh.routes[('GET', '/repos/acme/ansible/pulls')] = []
    else:
        world.gl.routes[('GET', '/projects/acme%2Fansible/merge_requests')] = []
    world.closed = True
    world.svc.scan_changes()
    assert world.svc.jobs.get_nowait().action == 'unlock'
    assert current.state.safety_rows('change')[0]['open'] is False
    current.release()


def test_recovery_thread_not_renewal_thread_flushes_failed_save():
    store = FakeS3()
    initialized(store)
    current = owner(store)
    assert current.claim()
    store.away = True
    with pytest.raises(Away):
        current.state.saw_head(1, 'a'*40, 1)
    assert current.unavailable and current.dirty
    store.away = False
    current.scan_pending = False
    assert current.recovery is not current.renewal
    deadline = threading.Event()
    import time
    until = time.monotonic() + 5
    while current.dirty and time.monotonic() < until:
        deadline.wait(.05)
    assert not current.dirty
    current.release()


@pytest.mark.parametrize('kind', ['github', 'gitlab'])
def test_open_change_reads_are_paginated_and_explicitly_open(kind):
    from ferry.vcs.github import GitHubClient
    from ferry.vcs.gitlab import GitLabClient
    client = GitHubClient('fixture') if kind == 'github' else GitLabClient('https://example.invalid', 'fixture')
    batches = [[{'id': i} for i in range(100)], [{'id': 100}]]
    client.request = Mock(side_effect=batches)
    assert len(client.open_changes('example/repo')) == 101
    params = [call.args[2] for call in client.request.call_args_list]
    assert [p['page'] for p in params] == [1, 2]
    assert all(p['state'] == ('open' if kind == 'github' else 'opened') for p in params)
    client.request = Mock(return_value=[{}] * 100)
    with pytest.raises(ValueError, match='pagination'):
        client.open_changes('example/repo')


def test_missing_starting_head_is_not_ignored_when_scan_finds_closed_change(repo, tmp_path):
    world = World(repo, tmp_path / 'world')
    current = attach(world, FakeS3())
    current.state.saw_head(1, world.sha, world.svc.clock()-60)
    world.gh.routes[('GET', '/repos/acme/ansible/pulls')] = []
    world.closed = True
    world.svc.scan_changes()
    assert world.svc.jobs.get_nowait().action == 'unlock'
    world.svc.scan_changes()
    assert world.svc.jobs.empty()
    current.release()


def test_scan_retries_a_head_whose_queue_was_full(repo, tmp_path):
    world = World(repo, tmp_path / 'world')
    current = attach(world, FakeS3())
    world.gh.routes[('GET', '/repos/acme/ansible/pulls')] = [world.pr_event()['pull_request']]
    world.svc.jobs = __import__('queue').Queue(1)
    world.svc.jobs.put(Job('plan'))
    assert world.svc.scan_changes() is False
    assert current.state.safety_rows('change')[0]['pending'] is True
    world.svc.jobs.get_nowait()
    world.svc.scan_changes()
    assert world.svc.jobs.get_nowait().sha == world.sha
    assert current.state.safety_rows('change')[0]['pending'] is False
    current.release()


def test_timeout_is_blocked_before_completed_result_can_retire_running_evidence(repo, tmp_path):
    from ferry.service import Job
    world = World(repo, tmp_path / 'world')
    store = FakeS3()
    current = attach(world, store)
    result = clean_result()
    result.timed_out = True
    job_id = current.state.open_job(dict(action='apply', pr=1, sha=world.sha, started=world.svc.clock()))
    current.state.update_job(job_id, {'result': 'running', 'apply_tracked': True})
    with world.svc._execution('homelab', world.sha, 1, [], env={}, job=Job('apply', id=job_id)) as execution:
        world.svc._finish_guard(RunRequest('', '', check=False), result, execution)
        # A process can disappear at this point, before Engine.record_result().
        assert current.state.blocks(), 'timeout result saved without durable quarantine'
        execution['result'] = result
    current.local.finished = False
    current.release()
    successor = owner(store)
    assert successor.claim()
    world.svc.state = successor.state
    world.svc.locks = successor.locks
    world.svc.inventory_blocks.recover()
    assert successor.state.blocks()
    successor.release()


def test_scan_recovers_head_saved_before_webhook_handler_exception(repo, tmp_path, monkeypatch):
    world = World(repo, tmp_path / 'world')
    current = attach(world, FakeS3())
    payload = world.pr_event(action='synchronize')
    world.gh.routes[('GET', '/repos/acme/ansible/pulls')] = [payload['pull_request']]
    original = current.state.saw_pusher
    monkeypatch.setattr(current.state, 'saw_pusher', Mock(side_effect=Away()))
    body = json.dumps(payload).encode()
    headers = {'X-GitHub-Event': 'pull_request', 'X-GitHub-Delivery': 'missed-push',
               'X-Hub-Signature-256': sign(body)}
    assert world.svc.receive(headers, body)[0] == 503
    assert current.state.head_since(1, world.sha) is not None
    monkeypatch.setattr(current.state, 'saw_pusher', original)
    world.svc.scan_changes()
    assert world.svc.jobs.qsize() == 1
    assert world.svc.jobs.get_nowait().sha == world.sha
    world.svc.scan_changes()
    assert world.svc.jobs.empty()
    current.release()


def test_scan_backpressure_drains_queue_and_plans_five_heads_once(repo, tmp_path, monkeypatch):
    from types import SimpleNamespace
    import queue
    from test_stop import until
    world = World(repo, tmp_path / 'world')
    current = attach(world, FakeS3())
    world.svc.jobs = queue.Queue(2)
    rows = []
    for number in range(1, 6):
        row = world.pr_event()['pull_request']
        rows.append({**row, 'number': number})
    monkeypatch.setattr(world.svc.vcs, 'open_change_events', lambda: rows)
    monkeypatch.setattr(world.svc.vcs, 'post_note', lambda *args: SimpleNamespace(id=100))
    monkeypatch.setattr(world.svc, '_scan_access', lambda number: True)
    completed = []
    stop = threading.Event()
    # A real moving clock lets scan backoff elapse while the bounded queue drains.
    import time
    world.svc.clock = time.time
    def run(job):
        completed.append(job.pr)
        world.svc._pending.pop(job.seq, None)
        if len(completed) == 5:
            stop.set()
    monkeypatch.setattr(world.svc, 'run_job', run)
    thread = threading.Thread(target=world.svc.worker, args=(stop,))
    thread.start()
    try:
        assert until(lambda: len(completed) == 5, seconds=15)
        assert sorted(completed) == [1, 2, 3, 4, 5]
    finally:
        stop.set()
        thread.join(3)
        current.release()
    assert not thread.is_alive()


def test_failed_listing_does_not_hold_back_an_existing_job(repo, tmp_path, monkeypatch):
    world = World(repo, tmp_path / 'world')
    current = attach(world, FakeS3())
    world.svc.jobs.put(Job('plan', pr=1))
    stop = threading.Event()
    listing = Mock(side_effect=ValueError('listing permission missing'))
    monkeypatch.setattr(world.svc.vcs, 'open_change_events', listing)
    completed = []
    def run(job):
        completed.append(job.pr)
        stop.set()
    monkeypatch.setattr(world.svc, 'run_job', run)
    thread = threading.Thread(target=world.svc.worker, args=(stop,))
    thread.start()
    thread.join(5)
    assert completed == [1] and listing.call_count == 1
    assert world.svc._scan_at > world.svc.clock()
    current.release()


def test_plans_have_no_immutable_dispatch_or_result_row(repo, tmp_path, monkeypatch):
    world = World(repo, tmp_path / 'world')
    current = attach(world, FakeS3())
    write = Mock()
    monkeypatch.setattr(current.remote, 'write_run', write)
    world.svc._finish_guard(RunRequest('', '', check=True), clean_result(), job=Job('plan'))
    write.assert_not_called()
    assert current.state.safety_rows('result') == []
    current.local.finished = False
    current.release()


def test_change_checkpoints_keep_open_and_only_newest_five_hundred_closed(repo, tmp_path):
    from ferry.state import SQLiteState
    world = World(repo, tmp_path / 'world')
    current = attach(world, FakeS3())
    with current.mutation():
        for number in range(502):
            SQLiteState.safety_put(current.state, 'change', str(number),
                dict(number=number, sha='old', open=False, seen_at=number))
        SQLiteState.safety_put(current.state, 'change', 'open',
            dict(number=9999, sha='open', open=True, seen_at=0))
    world.svc._saw_change(999, 'new', False)
    rows = current.state.safety_rows('change')
    assert sum(not row['open'] for row in rows) == 500
    assert any(row['number'] == 9999 for row in rows)
    assert not any(row['number'] in (0, 1, 2) for row in rows)
    current.release()


@pytest.mark.parametrize("ended", [True, False])
def test_apply_ending_is_one_snapshot_before_publication(repo, tmp_path, monkeypatch, ended):
    world = World(repo, tmp_path / "world")
    store = FakeS3()
    current = attach(world, store)
    result = clean_result()
    result.ended = ended
    snapshots = []
    original = current.remote.save
    def save(database):
        snapshots.append((list(current.state.blocks()),
                          current.state.safety_rows("result"),
                          current.state.safety_rows("running")))
        return original(database)
    with world.svc._execution("homelab", world.sha, 1, [], env={}) as execution:
        monkeypatch.setattr(current.remote, "save", save)
        world.svc._finish_guard(RunRequest("", "", check=False), result, execution)
        assert len(snapshots) == 1
        blocks, results, running = snapshots[0]
        assert bool(blocks) is (not ended)
        assert results[0]["ended"] is ended
        assert running == []
        evidence = json.loads(current.remote.read_run(execution["run_id"]).body)
        assert evidence["ended"] is ended
        execution["record_result"](result)
        assert len(snapshots) == 1
    current.local.finished = False
    current.release()


def test_readiness_pause_without_away_requests_scan(repo, tmp_path, monkeypatch):
    world = World(repo, tmp_path / 'world')
    current = attach(world, FakeS3())
    assert current.ready()
    current.scanned(current.scan_ticket())
    monkeypatch.setattr(current.remote, 'may_start', lambda: False)
    assert not current.ready()
    monkeypatch.setattr(current, 'accepting', lambda: False)
    assert world.svc.receive({}, b'')[0] == 503
    assert current.scan_pending and not current.unavailable
    current.scanned(current.scan_ticket())
    monkeypatch.setattr(current.remote, 'may_start', lambda: True)
    assert current.ready()
    assert current.scan_pending
    current.release()


def test_recovery_during_scan_requires_another_scan(repo, tmp_path, monkeypatch):
    world = World(repo, tmp_path / 'world')
    current = attach(world, FakeS3())
    stop = threading.Event()
    scans = []
    def scan():
        scans.append(1)
        if len(scans) == 1:
            current.observe_ready(False)
            current.observe_ready(True)
            current.request_scan()
        else:
            stop.set()
        return True
    monkeypatch.setattr(world.svc, 'scan_changes', scan)
    world.svc.clock = __import__('time').time
    thread = threading.Thread(target=world.svc.worker, args=(stop,))
    thread.start()
    thread.join(5)
    stop.set()
    thread.join(2)
    assert len(scans) == 2
    current.release()


def test_readiness_probe_refusal_requests_survive_an_earlier_scan(repo, tmp_path, monkeypatch):
    from ferry.service import make_handler
    from http.server import ThreadingHTTPServer
    import urllib.error
    import urllib.request
    world = World(repo, tmp_path / 'world')
    current = attach(world, FakeS3())
    assert current.ready()
    ticket = current.scan_ticket()
    monkeypatch.setattr(current, 'accepting', lambda: False)
    server = ThreadingHTTPServer(('127.0.0.1', 0), make_handler(world.svc))
    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    try:
        with pytest.raises(urllib.error.HTTPError) as error:
            urllib.request.urlopen(f'http://127.0.0.1:{server.server_port}/readyz')
        assert error.value.code == 503
        current.scanned(ticket)
        assert current.scan_pending
    finally:
        server.shutdown()
        thread.join()
        server.server_close()
        current.release()
