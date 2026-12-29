"""HTTP admission ignores healthy pending saves; acknowledgements still require durability."""
import json
import sqlite3
import threading
import time
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

import pytest

from ferry.service import delivery_keys, make_handler
from ferry.s3state import _decode
from test_service import World, sign
from test_s3serve_recovery import attach
from test_s3state import FakeS3
from test_stop import until


def durable_keys(store):
    _, raw = _decode(store.get('state').body)
    with sqlite3.connect(':memory:') as database:
        database.deserialize(raw)
        return {row[0] for row in database.execute('SELECT key FROM deliveries')}


def test_fifty_ms_store_has_no_readiness_503_during_plan_and_continuous_webhooks(repo, tmp_path, monkeypatch):
    world = World(repo, tmp_path / 'world')
    store = FakeS3()
    current = attach(world, store)
    original_replace = store.replace
    renewing_on_wire = threading.Event()
    def delayed(key, body, etag):
        if key == 'lease':
            renewing_on_wire.set()
        try:
            if key in ('state', 'lease'):
                time.sleep(.05)
            return original_replace(key, body, etag)
        finally:
            if key == 'lease':
                renewing_on_wire.clear()
    monkeypatch.setattr(store, "replace", delayed)
    status, _ = world.deliver('pull_request', world.pr_event())
    assert status == 202
    job = world.svc.jobs.get_nowait()
    entered, release, stop = threading.Event(), threading.Event(), threading.Event()
    original_run = world.runner.run
    def plan(request):
        entered.set()
        assert release.wait(6)
        return original_run(request)
    monkeypatch.setattr(world.runner, 'run', plan)
    result, statuses, strict_pauses, lease_pauses = [], [], [], []
    server = ThreadingHTTPServer(('127.0.0.1', 0), make_handler(world.svc))
    serving = threading.Thread(target=server.serve_forever)
    serving.start()
    base = f'http://127.0.0.1:{server.server_port}'
    def poll():
        while not stop.is_set():
            try:
                with urllib.request.urlopen(base + '/readyz', timeout=2) as response:
                    statuses.append(response.status)
            except urllib.error.HTTPError as error:
                statuses.append(error.code)
            if not current.remote.may_start():
                strict_pauses.append(True)
            if renewing_on_wire.is_set():  # observe the transport, not a refusal flag
                lease_pauses.append(True)
            stop.wait(.01)
    polling = threading.Thread(target=poll)
    running = threading.Thread(target=lambda: result.append(world.svc.run_job(job)))
    renewing = threading.Thread(target=current.remote.renew)
    polling.start()
    running.start()
    try:
        assert entered.wait(4)
        renewing.start()
        for number in range(4):
            payload = world.comment_event(f'/ferry plan --sha {world.sha}', cid=8000 + number)
            body = json.dumps(payload).encode()
            delivery = f'healthy-delivery-{number}'
            headers = {'X-GitHub-Event': 'issue_comment', 'X-GitHub-Delivery': delivery,
                       'X-Hub-Signature-256': sign(body)}
            request = urllib.request.Request(base + '/webhook', body, headers, method='POST')
            with urllib.request.urlopen(request, timeout=9) as response:
                assert 200 <= response.status < 300
            assert set(delivery_keys(delivery, body)) <= durable_keys(store)
        release.set()
        running.join(6)
        assert not running.is_alive() and result[0]['result'] == 'ok'
        assert len(statuses) >= 20 and set(statuses) == {200}, statuses
        assert not strict_pauses, 'a save or a renewal under way closed the start'
        assert lease_pauses, 'proof never overlapped a lease renewal'
    finally:
        release.set()
        stop.set()
        running.join(6)
        if renewing.ident is not None:
            renewing.join(3)
        polling.join(3)
        server.shutdown()
        serving.join(3)
        server.server_close()
        current.release()


@pytest.mark.parametrize('inflight', [False, True])
def test_hanging_snapshot_returns_503_in_eight_seconds_and_never_confirms_unsaved_keys(repo, tmp_path, monkeypatch, inflight):
    world = World(repo, tmp_path / 'world')
    store = FakeS3()
    current = attach(world, store)
    entered, release = threading.Event(), threading.Event()
    original_save = current.remote.save
    def hanging(path):
        entered.set()
        assert release.wait(15)
        return original_save(path)
    monkeypatch.setattr(current.remote, 'save', hanging)
    other = None
    if inflight:
        other = threading.Thread(target=lambda: current.state.saw_head(99, 'b' * 40, 0))
        other.start()
        assert entered.wait(2)
    body = b'{}'
    headers = {'X-GitHub-Event': 'ping', 'X-GitHub-Delivery': 'hung-snapshot',
               'X-Hub-Signature-256': sign(body)}
    acknowledgements = []
    started = time.monotonic()
    try:
        status, _ = world.svc.receive(headers, body, respond=lambda *args: acknowledgements.append(args))
        elapsed = time.monotonic() - started
        assert status == 503 and 7.5 <= elapsed < 9.5, (status, elapsed)
        assert not acknowledgements
        assert not set(delivery_keys('hung-snapshot', body)) & durable_keys(store)
        assert not current.accepting()
    finally:
        release.set()
        if other is not None:
            other.join(4)
        assert until(lambda: current.accepting() and not current.dirty, seconds=5)
        assert not set(delivery_keys('hung-snapshot', body)) & durable_keys(store)
        current.release()


def test_never_owned_standby_does_not_log_s3_unavailable(caplog):
    from test_s3serve import initialized, owner
    store = FakeS3()
    initialized(store)
    first, second = owner(store), owner(store)
    assert first.claim()
    assert not second.claim()
    try:
        time.sleep(1.1)
        assert not second.unavailable
        assert 'S3 unavailable' not in caplog.text
    finally:
        second.release()
        first.release()


def test_failed_established_owner_exits_once_without_startup_traceback(repo, tmp_path):
    from pathlib import Path
    import os
    import subprocess
    import sys
    root = Path(__file__).resolve().parents[1]
    code = """
import logging, sys, threading, time
from pathlib import Path
from ferry.s3state import Fenced
from ferry.service import serve
from test_service import World
from test_s3serve_recovery import attach
from test_s3state import FakeS3, Clock
logging.basicConfig(level=logging.INFO)
world = World(Path(sys.argv[1]), Path(sys.argv[2]))
current = attach(world, FakeS3())
def fail():
    time.sleep(.3)
    current.failure = Fenced()
threading.Thread(target=fail, daemon=True).start()
serve(world.svc, '127.0.0.1', 0)
"""
    env = {**os.environ, 'PYTHONPATH': str(root / 'src') + os.pathsep + str(root / 'tests')}
    process = subprocess.run([sys.executable, '-c', code, str(repo), str(tmp_path / 'child')],
                             cwd=root, env=env, capture_output=True, text=True, timeout=8)
    assert process.returncode == 1, process.stderr
    assert process.stderr.count('ERROR:ferry.service:S3 owner stopped:') == 1, process.stderr
    assert 'Traceback' not in process.stderr and "couldn't start its work" not in process.stderr


def test_deadline_expiring_after_forget_admission_still_rolls_back(repo, tmp_path):
    world = World(repo, tmp_path / 'world')
    current = attach(world, FakeS3())
    keys = ['fixture-expired-forget']
    assert current.state.first_sight(keys, 0)
    world.svc._intake.queued = False
    current.local.intake_deadline = time.monotonic() - 1
    try:
        world.svc._forget(keys)
        with sqlite3.connect(current.path) as database:
            assert database.execute('SELECT count(*) FROM deliveries WHERE key = ?', (keys[0],)).fetchone() == (0,)
    finally:
        current.local.intake_deadline = None
        current.release()


def test_duplicate_sighting_never_saves_or_rolls_back_acknowledged_keys(repo, tmp_path, monkeypatch):
    from ferry.s3state import Away
    world = World(repo, tmp_path / 'world')
    current = attach(world, FakeS3())
    keys = ['acknowledged-before-duplicate']
    assert current.state.first_sight(keys, 0)
    monkeypatch.setattr(current.remote, 'save', lambda path: (_ for _ in ()).throw(Away()))
    assert current.state.first_sight(keys, 0) is False
    assert set(keys) <= durable_keys(current.remote.store)
    assert current.rollback_requested == 0
    monkeypatch.undo()
    current.release()


def test_new_rollback_after_saved_snapshot_stays_closed_until_its_own_save(repo, tmp_path, monkeypatch):
    world = World(repo, tmp_path / 'world')
    store = FakeS3()
    current = attach(world, store)
    keys = ['rollback-after-snapshot']
    assert current.state.first_sight(keys, 0)
    original = current.remote.save
    inject = [True]
    def save(path):
        receipt = original(path)
        if inject[0]:
            inject[0] = False
            current.forget_local(keys)
        return receipt
    monkeypatch.setattr(current.remote, 'save', save)
    current.persist()
    assert not current.accepting()
    assert current.rollback_requested > current.rollback_saved
    assert set(keys) <= durable_keys(store)
    assert until(lambda: current.accepting(), seconds=4)
    assert not set(keys) & durable_keys(store)
    current.release()


def test_s3_gitlab_defers_early_response_until_job_is_saved(repo, tmp_path, monkeypatch):
    from test_gitlab_service import World as GitLabWorld, SECRET
    from ferry.s3state import Away
    world = GitLabWorld(repo, tmp_path / 'world')
    current = attach(world, FakeS3())
    original = current.state.open_job
    def fail(*args, **kwargs):
        raise Away()
    monkeypatch.setattr(current.state, 'open_job', fail)
    body = json.dumps(world.mr_event()).encode()
    headers = {'X-Gitlab-Event': 'Merge Request Hook', 'X-Gitlab-Event-UUID': 'early-gitlab',
               'X-Gitlab-Token': SECRET.decode()}
    acknowledgements = []
    status, _ = world.svc.receive(headers, body, respond=lambda *args: acknowledgements.append(args))
    assert status == 503 and not acknowledgements
    assert not world.svc.jobs.qsize()
    monkeypatch.setattr(current.state, 'open_job', original)
    current.release()


def test_terminal_guardian_bounds_a_blocked_error_log_handler(repo, tmp_path):
    from pathlib import Path
    import os
    import subprocess
    import sys
    root = Path(__file__).resolve().parents[1]
    marker = tmp_path / 'private-path'
    code = """
import logging, sys, threading, time
from pathlib import Path
from ferry.s3state import Fenced
from ferry.service import serve
from test_service import World
from test_s3serve_recovery import attach
from test_s3state import FakeS3
class BlockError(logging.Handler):
    def emit(self, record):
        if record.levelno >= logging.ERROR:
            threading.Event().wait()
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger('ferry.service')
logger.addHandler(BlockError())
world = World(Path(sys.argv[1]), Path(sys.argv[2]))
current = attach(world, FakeS3())
Path(sys.argv[3]).write_text(str(current.path.parent))
def fail():
    time.sleep(.3)
    current.failure = Fenced()
threading.Thread(target=fail, daemon=True).start()
serve(world.svc, '127.0.0.1', 0)
"""
    env = {**os.environ, 'PYTHONPATH': str(root / 'src') + os.pathsep + str(root / 'tests')}
    started = time.monotonic()
    process = subprocess.run([sys.executable, '-c', code, str(repo), str(tmp_path / 'child'), str(marker)],
                             cwd=root, env=env, capture_output=True, text=True, timeout=16)
    assert process.returncode == 1, process.stderr
    assert time.monotonic() - started < 14
    assert not Path(marker.read_text()).exists()


def test_intake_enqueue_mutex_wait_has_the_same_eight_second_bound(repo, tmp_path):
    world = World(repo, tmp_path / 'world')
    store = FakeS3()
    current = attach(world, store)
    entered, release = threading.Event(), threading.Event()
    def hold():
        with world.svc._enqueue_mutex:
            entered.set()
            release.wait(14)
    holder = threading.Thread(target=hold)
    holder.start()
    assert entered.wait(2)
    body = json.dumps(world.comment_event(f'/ferry plan --sha {world.sha}', cid=9900)).encode()
    headers = {'X-GitHub-Event': 'issue_comment', 'X-GitHub-Delivery': 'queue-wait',
               'X-Hub-Signature-256': sign(body)}
    started = time.monotonic()
    try:
        assert world.svc.receive(headers, body)[0] == 503
        assert 7.5 <= time.monotonic() - started < 9.5
        assert world.svc.jobs.empty()
    finally:
        release.set()
        holder.join(3)
        assert until(current.accepting, seconds=4)
        assert not set(delivery_keys('queue-wait', body)) & durable_keys(store)
        current.release()
