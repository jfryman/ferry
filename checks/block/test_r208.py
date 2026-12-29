"""Review tests for PR 208. Each asserts what the block promises; a failure is a finding."""
import json, threading, time
from unittest.mock import Mock
import pytest
from ferry import render
from ferry.results import RunResult, HostResult
from ferry.state import SQLiteState
from ferry.service import Job
from test_service import World as GitHubWorld, NOW, clean_run
from test_inventory_blocks import world, cutoff
from test_runs import api, signer


def ready(w):
    w.svc.state = SQLiteState(w.tmp / "own-state.db") if hasattr(w, "tmp") else w.svc.state
    w.svc.state.saw_head(1, w.sha, NOW - 120)
    w.command('/ferry plan homelab')
    assert w.drain()[0]['ok']
    if isinstance(w, GitHubWorld):
        w.reviews.append({'user': {'login': 'reviewer-example'}, 'state': 'APPROVED', 'commit_id': w.sha})
        w.writers.add('reviewer-example')
    w.svc.vcs.approvers = lambda *a: ['reviewer-example']
    w.svc.vcs.can_apply = lambda user: True
    w.svc.vcs.contributors = lambda change: set()


def test_clean_apply_whose_comment_fails_does_not_block(world, monkeypatch):
    """The code host is away for the moment the result is posted; Ansible ended cleanly by itself."""
    ready(world)
    real = world.svc._post_result
    def post(job, number, body):
        if (render.trusted_marker(body, world.svc.marker_key()) or (None,))[0] == 'apply':
            raise OSError('code host away')
        return real(job, number, body)
    monkeypatch.setattr(world.svc, '_post_result', post)
    world.command('/ferry apply homelab')
    [r] = world.drain()
    assert len([q for q in world.runner.requests if not q.check]) == 1
    print(r)
    assert world.svc.inventory_blocks.refusal('homelab') is None


@pytest.mark.parametrize("rc", [-9, 137, -15])
def test_ansible_killed_by_a_signal_blocks(world, monkeypatch, rc):
    ready(world)
    run = world.runner.run
    def killed(req):
        out = run(req)
        if not req.check:
            out.rc = rc
        return out
    monkeypatch.setattr(world.runner, 'run', killed)
    world.command('/ferry apply homelab')
    [r] = world.drain()
    assert not r['ok']
    assert len(world.svc.state.blocks()) == 1


@pytest.mark.parametrize("bare", [False, True])
def test_a_live_apply_is_not_taken_for_one_of_an_older_ferry(world, monkeypatch, bare):
    """Between "running" and apply_tracked the worker fetches from git. An operator start or a release
    comment in that time calls recover() from another thread."""
    ready(world)
    main = world.svc.workspace.main
    seen = []
    def slow(branch):
        if not seen:
            seen.append(1)
            t = threading.Thread(target=lambda: world.svc.inventory_blocks.recover()); t.start(); t.join(10)
        return main(branch)
    world.command('/ferry apply' + ('' if bare else ' homelab'))
    monkeypatch.setattr(world.svc.workspace, 'main', slow)
    [r] = world.drain()
    print(r, world.svc.state.blocks())
    assert seen and world.svc.state.blocks() == []
    assert r['ok']


def test_killed_before_apply_tracked_does_not_block(world, monkeypatch):
    """Killed between "running" and apply_tracked: nothing had been started, not even a checkout."""
    ready(world)
    world.command('/ferry apply homelab')
    job = world.svc.jobs.get()
    world.svc._start_ack(job)
    # the process dies here
    world.svc.inventory_blocks.recover()
    assert world.svc.state.blocks() == []


def test_no_temp_dir_never_started(world, monkeypatch, tmp_path):
    from ferry.runner import AnsibleRunner, RunRequest
    import tempfile
    monkeypatch.setattr(tempfile, 'tempdir', str(tmp_path / 'gone'))
    r = AnsibleRunner(tmp_path, 'X')
    with pytest.raises(OSError):
        with world.svc.inventory_blocks.execution('homelab', world.sha, 1, []) as e:
            r.run(RunRequest('site.yml', 'inv', None, check=False, diff=True))
    assert world.svc.state.blocks() == []


def test_run_only_service_can_release(api):
    """`mode: run-only` has no code host: who comments /ferry release?"""
    if api.svc.settings.mode != 'run-only':
        pytest.skip('run-only')
    s, run = api.request(); assert s == 201
    api.now = NOW + 61
    api.svc.runs.expire()
    api.now = NOW + 3600 * 24 * 30          # every limit is long over
    s, answer = api.request(token=api.token({'iat': api.now - 5, 'nbf': api.now - 5, 'exp': api.now + 300}))
    print(answer)
    assert s == 409 and '/ferry release' in answer['error'] and api.svc.vcs is None
    import http.client
    from ferry.service import make_handler, BoundedHTTPServer
    srv = BoundedHTTPServer(('127.0.0.1', 0), make_handler(api.svc), 4)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    c = http.client.HTTPConnection('127.0.0.1', srv.server_address[1]); c.request('POST', '/webhook', b'{}')
    print('POST /webhook ->', c.getresponse().status); srv.stop()
    pytest.fail('blocked for good: no comment can reach this service')


def test_old_comment_does_not_release_a_newer_block(world):
    """The comment was written before the block existed (a redelivery, or a second person's late look)."""
    world.svc.vcs.is_human = Mock(return_value=True)
    cutoff(world, run_id='newer', at=NOW, started=NOW - 100, deadline=NOW - 1)
    from datetime import datetime, timezone
    at = datetime.fromtimestamp(NOW - 200, timezone.utc).isoformat().replace('+00:00', 'Z')
    ev = world.comment_event if isinstance(world, GitHubWorld) else world.note_event
    try:
        p = ev('/ferry release homelab looked at run A', at=at)
    except TypeError:
        pytest.skip('helper has no at')
    world.deliver("issue_comment" if isinstance(world, GitHubWorld) else "Note Hook", p)
    world.drain()
    assert len(world.svc.state.blocks()) == 1


def test_blocked_catchup_does_not_run_every_minute(world):
    cutoff(world)
    world.svc.state.defer_put(dict(inventory='homelab', host='example-host', pr=1, sha=world.sha, run_id=None,
        reasons=[], until=None, since=NOW, state='pending', next_check=NOW - 1, checks=0))
    n = 0
    for _ in range(5):
        n += len(world.svc.catchup_tick()); out = world.drain()
    print(out, len(world.svc.state.jobs(50)))
    assert n == 1


def test_blocked_again_after_a_release_can_be_released(tmp_path, world):
    world.svc.state = SQLiteState(tmp_path / 'x.db')
    m = world.svc.inventory_blocks
    row = cutoff(world); m.release(row, 'admin', 'looked')
    m.put(row, 'ferry ended while it ran')
    [b] = world.svc.state.blocks()
    m.release(b, 'admin', 'looked again')
    assert world.svc.state.blocks() == []


@pytest.mark.parametrize("reason", ["`x` @everyone <!-- ferry:unlock {} -->", "](http://e) **b** ‮\u0000x",
                                    "a" * 5000, "--unverified", "-- --unverified x", "—unverified x"])
def test_hostile_reasons(world, reason):
    world.svc.vcs.is_human = Mock(return_value=True)
    cutoff(world)
    world.command('/ferry release homelab ' + reason)
    world.drain()
    bodies = (world.comments if isinstance(world, GitHubWorld) else world.notes)
    print(len(world.svc.state.blocks()), world.svc.state.block_audit(), bodies[-1]['body'][:400])
