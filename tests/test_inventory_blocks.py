"""Durable cut-off apply blocks, independent of inventory locks and bounded history."""
from contextlib import contextmanager
from unittest.mock import Mock

import pytest

from ferry.service import Service
from ferry.state import MemoryState, SQLiteState
from test_service import World as GitHubWorld, NOW, clean_run
from test_gitlab_service import World as GitLabWorld


@pytest.fixture(params=[GitHubWorld, GitLabWorld], ids=["github", "gitlab"])
def world(request, repo, tmp_path):
    w = request.param(repo, tmp_path / "world", runs=(clean_run(), clean_run()))
    w.command = lambda text, **kw: w.deliver(
        "issue_comment" if isinstance(w, GitHubWorld) else "Note Hook",
        w.comment_event(text, **kw) if isinstance(w, GitHubWorld) else w.note_event(text, **kw))
    return w


def cutoff(w, **extra):
    row = dict(run_id="cut-off-run", job=23, pr=1, inventory="homelab", sha=w.sha,
               hosts=["example-host"], started=NOW - 120, deadline=NOW - 1,
               reason="ferry ended while it ran", at=NOW, code="b10c0001")
    row.update(extra)
    w.svc.state.block_put(row)
    return row


def test_apply_block_refuses_before_credentials_on_both_hosts(world, monkeypatch):
    calls = []

    @contextmanager
    def credentials(*args):
        calls.append(args)
        yield {}

    monkeypatch.setattr("ferry.service.job_credentials", credentials)
    cutoff(world)
    world.command("/ferry apply homelab")
    [result] = world.drain()
    assert not result["ok"]
    assert calls == []
    assert world.runner.requests == []
    bodies = world.comments if isinstance(world, GitHubWorld) else world.notes
    assert any("cut-off-run" in n["body"] and "example-host" in n["body"] and
               "/ferry release homelab b10c0001 REASON" in n["body"] for n in bodies)


@pytest.mark.parametrize("persistent", [False, True])
def test_blocks_survive_history_pruning_and_a_new_state(tmp_path, persistent):
    state = SQLiteState(tmp_path / "state.db", job_history=1) if persistent else MemoryState(job_history=1)
    row = dict(run_id="old-run", inventory="example", hosts=[], sha="a" * 40, job=1,
               pr=1, reason="killed at the job limit", at=NOW, deadline=NOW)
    state.block_put(row)
    for _ in range(4):
        state.record_job({"action": "plan", "result": "ok"})
    if persistent:
        state = SQLiteState(tmp_path / "state.db", job_history=1)
    assert state.blocks() == [row]


def test_release_is_inventory_authorized_and_audited_on_both_hosts(world):
    cutoff(world)
    world.svc.vcs.is_human = Mock(return_value=True)
    world.command("/ferry release homelab b10c0001 checked the controller and remote tasks")
    world.drain()
    assert world.svc.state.blocks() == []
    [audit] = world.svc.state.block_audit()
    assert audit["run_id"] == "cut-off-run"
    assert audit["reason"] == "checked the controller and remote tasks"
    assert audit["who"]
    assert audit["at"] == NOW


@pytest.mark.parametrize("case", ["bot", "deadline", "no-limit", "reason", "permission"])
def test_release_fails_closed_on_both_hosts(world, case):
    cutoff(world, **({"deadline": NOW + 10} if case == "deadline" else
                     {"deadline": None} if case == "no-limit" else {}))
    world.svc.vcs.is_human = Mock(return_value=case != "bot")
    if case == "permission":
        world.svc.vcs.can_apply = Mock(return_value=False)
    world.command("/ferry release homelab b10c0001" + ("" if case == "reason" else " inspected hosts"))
    world.drain()
    assert len(world.svc.state.blocks()) == 1
    assert world.svc.state.block_audit() == []


def test_execution_saves_before_dispatch_and_blocks_before_reporting(world):
    from ferry.results import RunResult
    world.svc.settings.job_timeout_minutes = 2
    manager = world.svc.inventory_blocks
    with manager.execution("homelab", world.sha, 1, ["example-host"]) as execution:
        [running] = world.svc.state.safety_rows("running")
        assert running["run_id"] == execution["run_id"]
        assert running["sha"] == world.sha
        assert running["deadline"] == NOW + 120
        assert world.svc.state.blocks() == []
        execution["result"] = RunResult(-9, timed_out=True)
    [block] = world.svc.state.blocks()
    assert block["reason"] == "killed at the job limit"
    assert block["hosts"] == ["example-host"]
    assert world.svc.state.safety_rows("running") == []


def test_execution_exception_blocks_but_clean_failure_does_not(world):
    from ferry.results import RunResult
    with world.svc.inventory_blocks.execution("homelab", world.sha, 1, []) as execution:
        execution["result"] = RunResult(1)
    assert world.svc.state.blocks() == []
    with pytest.raises(ConnectionError):
        with world.svc.inventory_blocks.execution("homelab", world.sha, 1, []):
            raise ConnectionError("executor disconnected mid-job")
    assert len(world.svc.state.blocks()) == 1


@pytest.mark.parametrize("mismatch", [None, "run_id", "job", "sha", "inventory", "ok", "killed_at_limit", "signature", "author"])
def test_only_exact_clean_late_result_removes_block(world, mismatch):
    from ferry import render
    from ferry.vcs.base import Note
    row = cutoff(world)
    marker = {k: row[k] for k in ("run_id", "job", "sha", "inventory")}
    marker.update(ok=True, killed_at_limit=False)
    if mismatch in ("run_id", "sha", "inventory"):
        marker[mismatch] = "other"
    elif mismatch == "job":
        marker["job"] += 1
    elif mismatch == "ok":
        marker["ok"] = False
    elif mismatch == "killed_at_limit":
        marker["killed_at_limit"] = True
    key = b"other-key" if mismatch == "signature" else world.svc.marker_key()
    body = render.marker("apply", marker, key)
    if mismatch == "author":
        world.svc._own_notes = Mock(return_value=[])
    else:
        world.svc._own_notes = Mock(return_value=[Note(99, world.svc.vcs.bot_username(), body)])
    world.svc.inventory_blocks.reconcile()
    assert bool(world.svc.state.blocks()) == (mismatch is not None)


def test_second_service_recovers_same_sqlite_file_without_notes(world):
    from ferry.inventory_blocks import InventoryBlocks
    state = SQLiteState(world.locks.path)
    state.safety_put("running", "crashed", dict(run_id="crashed", inventory="homelab", hosts=["example-host"],
                    sha=world.sha, pr=1, job=45, started=NOW-30, deadline=NOW+90))
    # The original service has ended. A distinct service sees the persisted dispatch, not its memory.
    second = type(world.svc)(settings=world.svc.settings, vcs=world.svc.vcs, locks=world.locks,
                             workspace=world.svc.workspace, secret=world.svc.secret,
                             state=SQLiteState(world.locks.path), clock=lambda: NOW)
    assert isinstance(second.inventory_blocks, InventoryBlocks)
    second._own_notes = Mock(return_value=None)
    second.recover_acks()
    [row] = second.state.blocks()
    assert row["run_id"] == "crashed"
    assert row["hosts"] == ["example-host"]
    second.state.record_job({"action": "unlock", "result": "ok"})
    assert second.inventory_blocks.refusal("homelab")


def test_catchup_refusal_never_acquires_credentials(world, monkeypatch):
    calls = []

    @contextmanager
    def credentials(*args):
        calls.append(args)
        yield {}

    monkeypatch.setattr("ferry.service.job_credentials", credentials)
    cutoff(world)
    result = world.svc._catchup_run("homelab")
    assert result["skipped"] == "inventory blocked"
    assert calls == []
    assert world.runner.requests == []


def test_timed_out_apply_blocks_before_its_result_comment(world, monkeypatch):
    from ferry import render
    world.command('/ferry plan homelab')
    assert world.drain()[0]['ok']
    if isinstance(world, GitHubWorld):
        world.reviews.append({'user': {'login': 'reviewer-example'}, 'state': 'APPROVED',
                              'commit_id': world.sha})
        world.writers.add('reviewer-example')
    world.svc.vcs.approvers = lambda *args: ['reviewer-example']
    world.svc.vcs.can_apply = lambda user: True
    world.svc.vcs.contributors = lambda change: set()
    original_run = world.runner.run
    original_post = world.svc._post_result
    seen = []

    def run(request):
        result = original_run(request)
        if not request.check:
            result.rc = -9
            result.timed_out = True
        return result

    def post(job, number, body):
        kind, marker = render.trusted_marker(body, world.svc.marker_key()) or (None, {})
        if kind == 'apply':
            [block] = world.svc.state.blocks()
            assert marker['run_id'] == block['run_id']
            assert marker['killed_at_limit'] is True
            seen.append(block)
        return original_post(job, number, body)

    monkeypatch.setattr(world.runner, 'run', run)
    monkeypatch.setattr(world.svc, '_post_result', post)
    world.command('/ferry apply homelab')
    [result] = world.drain()
    assert not result['ok']
    assert len(seen) == 1
    world.command('/ferry plan homelab')
    assert world.drain()[0]['ok']
    assert len(world.svc.state.blocks()) == 1


def test_crash_after_runner_before_report_keeps_completion_evidence(world):
    from ferry.results import RunResult
    manager = world.svc.inventory_blocks
    with pytest.raises(OSError):
        with manager.execution('homelab', world.sha, 1, ['example-host']) as execution:
            execution['record_result'](RunResult(0))
            raise OSError('result publication unavailable')
    assert world.svc.state.blocks() == []  # storage/reporting loss alone is not an execution cut-off
    assert world.svc.state.safety_rows('running') == []
    manager.recover()
    assert world.svc.state.blocks() == []


def test_result_saved_before_running_evidence_is_retired(world, monkeypatch):
    from ferry.results import RunResult
    original = world.svc.state.safety_drop

    def drop(kind, key):
        assert any(r['run_id'] == key for r in world.svc.state.safety_rows('result'))
        original(kind, key)

    monkeypatch.setattr(world.svc.state, 'safety_drop', drop)
    with world.svc.inventory_blocks.execution('homelab', world.sha, 1, []) as execution:
        execution['result'] = RunResult(0)
    assert world.svc.state.blocks() == []


@pytest.mark.parametrize('storage_failure', [False, True])
def test_late_result_saves_deferred_hosts_before_release(world, monkeypatch, storage_failure):
    from ferry import render
    from ferry.vcs.base import Note
    row = cutoff(world)
    marker = {k: row[k] for k in ('run_id', 'job', 'sha', 'inventory')}
    marker.update(ok=True, killed_at_limit=False, at=NOW,
                  deferred={'example-host': {'reasons': ['busy'], 'until': None}})
    body = render.marker('apply', marker, world.svc.marker_key())
    world.svc._own_notes = Mock(return_value=[Note(99, world.svc.vcs.bot_username(), body)])
    if storage_failure:
        monkeypatch.setattr(world.svc.state, 'defer_put', Mock(side_effect=OSError('storage away')))
        with pytest.raises(OSError):
            world.svc.inventory_blocks.reconcile()
        assert len(world.svc.state.blocks()) == 1
    else:
        world.svc.inventory_blocks.reconcile()
        assert world.svc.state.blocks() == []
        [host] = world.svc.state.defer_rows('homelab')
        assert host['host'] == 'example-host'
        assert host['sha'] == world.sha
        assert host['pr'] == 1
        assert host['reasons'] == ['busy']


def assert_operator_refused_without_credentials(world, tmp_path, monkeypatch):
    from types import SimpleNamespace
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ed25519
    from ferry import sshkeys
    from ferry.runs import Runs, RunError
    from ferry.workspace import Workspace
    trusted = tmp_path / 'operator-trusted'
    trusted.mkdir()
    (trusted / 'ferry.yaml').write_text('''inventories:
  - name: homelab
    path: inventories/homelab
    apply:
      run_allowed: [example-operator]
''')
    monkeypatch.setattr(Workspace, 'main', lambda *args: (trusted, world.sha))
    bao = Mock()
    bao.s = SimpleNamespace(ssh_key_types=sshkeys.parse_key_types(None))
    world.svc.bao = bao
    pub = ed25519.Ed25519PrivateKey.generate().public_key().public_bytes(
        serialization.Encoding.OpenSSH, serialization.PublicFormat.OpenSSH).decode()
    runs = Runs(world.svc, verifier=Mock())
    with pytest.raises(RunError) as refused:
        runs.start({'sub': 'example-operator'}, dict(mode='apply', sha=world.sha,
            inventory='homelab', playbook='site.yml', public_key=pub))
    assert refused.value.status == 409
    code = next(row['code'] for row in world.svc.state.blocks() if row['inventory'] == 'homelab')
    assert f'/ferry release homelab {code} REASON' in refused.value.text
    assert bao.mock_calls == []


@pytest.mark.parametrize('lock_path', ['noop', 'closed-plan-takeover', 'closed-catchup-takeover'])
def test_recovered_block_outlives_every_ordinary_lock_release(world, tmp_path, monkeypatch, lock_path):
    from ferry.engine import Engine
    from ferry.locks import new_lock
    from ferry.scope import Scope
    world.svc.state = SQLiteState(world.locks.path)
    row = dict(run_id='recovered-run', job=45, pr=1, inventory='homelab', sha=world.sha,
               hosts=['example-host'], started=NOW-10, deadline=NOW+110)
    world.svc.state.safety_put('running', row['run_id'], row)
    world.svc.inventory_blocks.recover()
    world.locks.try_acquire(new_lock('homelab', 1, world.sha, 'example-user'))
    main, sha = world.svc.workspace.main('main')
    cfg = world.svc._default_config()
    engine = Engine(cfg, main, world.runner, world.svc.vcs, world.locks,
                    marker_key=world.svc.marker_key())
    if lock_path == 'noop':
        world.closed = False
        assert engine._noop_plan(1, 'homelab', world.sha, Scope(),
            dict(inventory='homelab', sha=world.sha, at=NOW, noop=True, config=cfg.digest()), []).ok
        assert world.locks.get('homelab') is None
    elif lock_path == 'closed-plan-takeover':
        world.closed = True
        assert engine._take_lock('homelab', 2, world.sha, 'other-example-user') is None
        assert world.locks.get('homelab').holder == 2
        # The next apply command arrives on an open change, with no ordinary lock to protect it.
        world.locks.release('homelab', 2)
        world.closed = False
    else:
        world.closed = True
        world.svc.state.applied_put('homelab', {'history': [{'sha': sha}]})
        world.svc.state.defer_put(dict(inventory='homelab', host='example-host', state='pending',
                                      next_check=0, run_id='earlier-run', pr=1))
        original_guard = world.svc.inventory_blocks.refusal
        calls = []

        def delayed_guard(inventory):
            calls.append(inventory)
            # Exercise the secondary guard after the existing closed-change takeover path.
            return None if len(calls) == 1 else original_guard(inventory)

        monkeypatch.setattr(world.svc.inventory_blocks, 'refusal', delayed_guard)
        with monkeypatch.context() as context:
            context.setattr('ferry.service.job_credentials', Mock(side_effect=AssertionError('must not mint')))
            assert world.svc._catchup_run('homelab')['skipped'] == 'inventory blocked'
        assert len(calls) == 2
        assert world.locks.get('homelab') is None
        monkeypatch.setattr(world.svc.inventory_blocks, 'refusal', original_guard)
        world.closed = False
    assert world.svc.state.blocks()[0]['run_id'] == row['run_id']
    calls = []

    @contextmanager
    def credentials(*args):
        calls.append(args)
        yield {}

    monkeypatch.setattr('ferry.service.job_credentials', credentials)
    world.command(f'/ferry apply homelab --sha {world.sha}')
    [result] = world.drain()
    assert not result['ok']
    assert world.svc._catchup_run('homelab')['skipped'] == 'inventory blocked'
    assert calls == []
    assert_operator_refused_without_credentials(world, tmp_path, monkeypatch)


def test_blocks_are_visible_without_host_or_reason_metric_labels(world):
    cutoff(world)
    metrics = world.svc.render_metrics()
    assert 'ferry_inventory_blocks 1\n' in metrics
    assert 'example-host' not in metrics
    assert 'cut-off-run' not in metrics


def test_release_checks_inventory_allowed_users(world, monkeypatch):
    from types import SimpleNamespace
    cutoff(world)
    world.svc.vcs.is_human = Mock(return_value=True)
    cfg = world.svc._default_config()
    monkeypatch.setattr(cfg, 'apply_for', lambda inv: SimpleNamespace(allowed_users=['other-example-user']))
    monkeypatch.setattr(world.svc, '_default_config', lambda: cfg)
    world.command('/ferry release homelab b10c0001 inspected all remote tasks')
    assert len(world.svc.state.blocks()) == 1
    assert world.svc.state.block_audit() == []


@pytest.mark.parametrize('human', [False, True])
def test_backend_account_type_is_checked_live(world, human):
    if isinstance(world, GitHubWorld):
        world.gh.routes[('GET', '/users/example-user')] = dict(login='example-user', type='User' if human else 'Bot')
    else:
        world.gl.routes[('GET', '/users')] = [{'id': 77}]
        world.gl.routes[('GET', '/users/77')] = dict(username='example-user', bot=not human)
    assert world.svc.vcs.is_human('example-user') is human


def test_releasing_a_cutoff_block_never_revives_the_old_plan(world):
    row = cutoff(world)
    world.svc.inventory_blocks.put(row, 'ferry ended while it ran')
    world.svc.state.block_release(world.svc.state.blocks()[0], {**row, 'who': 'example-user', 'reason': 'checked'})
    assert world.svc.state.blocks() == []
    assert world.svc.inventory_blocks.plan_refusal(1, 'homelab', {'job': 22, 'at': NOW-200})
    assert world.svc.inventory_blocks.plan_refusal(1, 'homelab', {'job': 24, 'at': NOW}) is None


def test_late_result_tree_keeps_deferred_hosts_eligible_after_merge(world, monkeypatch):
    from types import SimpleNamespace
    from ferry import render
    from ferry.vcs.base import Note
    row = cutoff(world)
    tree = 'a' * 40
    marker = {k: row[k] for k in ('run_id', 'job', 'sha', 'inventory')}
    marker.update(ok=True, killed_at_limit=False, at=NOW, tree=tree,
                  deferred={'example-host': {'reasons': ['busy'], 'until': None}})
    body = render.marker('apply', marker, world.svc.marker_key())
    world.svc._own_notes = Mock(return_value=[Note(99, world.svc.vcs.bot_username(), body)])
    world.svc.inventory_blocks.reconcile()
    assert world.svc.state.blocks() == []
    [applied] = world.svc.state.applied_get('homelab')['history']
    assert applied['tree'] == tree
    main, _ = world.svc.workspace.main('main')
    monkeypatch.setattr(world.svc.workspace, 'main', lambda *args: (main, 'b' * 40))
    monkeypatch.setattr(world.svc, '_tree', lambda path: tree)
    monkeypatch.setattr(world.svc.vcs, 'get_change_request',
                        lambda change: SimpleNamespace(state='merged', open=False))
    world.svc.catchup_tick()
    result = world.svc._catchup_run('homelab')
    assert not result.get('superseded')
    assert world.svc.state.defer_rows('homelab')[0]['host'] == 'example-host'


def test_older_recovery_cannot_weaken_newer_plan_invalidation(world):
    row = cutoff(world)
    manager = world.svc.inventory_blocks
    manager.put({**row, 'run_id': 'newer-run', 'job': 100, 'started': NOW}, 'ferry ended while it ran')
    manager.put({**row, 'run_id': 'older-run', 'job': 20, 'started': NOW-100}, 'ferry ended while it ran')
    assert manager.plan_refusal(1, 'homelab', {'job': 50, 'at': NOW-50})
    assert manager.plan_refusal(1, 'homelab', {'job': 101, 'at': NOW+1}) is None


def test_later_plan_can_follow_a_scheduled_cutoff_without_job_id(world):
    row = cutoff(world)
    manager = world.svc.inventory_blocks
    manager.put({**row, 'job': None, 'started': NOW}, 'ferry ended while it ran')
    assert manager.plan_refusal(1, 'homelab', {'job': 50, 'at': NOW-1})
    assert manager.plan_refusal(1, 'homelab', {'job': 51, 'at': NOW+1}) is None


@pytest.mark.parametrize("deadline,evidence", [(NOW - 1, "job limit passed"), (None, "executor idle")])
def test_release_comment_states_evidence_not_host_quiescence(world, monkeypatch, deadline, evidence):
    cutoff(world, deadline=deadline)
    world.svc.settings.executor_socket = "/example/executor.sock"
    world.svc.vcs.is_human = Mock(return_value=True)
    monkeypatch.setattr("ferry.executor.idle_barrier", lambda _: True)
    world.command("/ferry release homelab b10c0001 inspected execution and hosts")
    world.drain()
    bodies = world.comments if isinstance(world, GitHubWorld) else world.notes
    body = bodies[-1]["body"]
    assert evidence in body
    assert "ferry does not know whether tasks are still running on hosts" in body
    assert "(verified)" not in body
    assert world.svc.state.block_audit()[0]["evidence"] == evidence


def test_unauthorized_release_exposes_no_block_details(world):
    cutoff(world, certificate_expires_at=NOW + 999)
    world.svc.vcs.can_apply = Mock(return_value=False)
    world.command("/ferry release homelab b10c0001 inspected hosts")
    world.drain()
    bodies = world.comments if isinstance(world, GitHubWorld) else world.notes
    body = bodies[-1]["body"]
    assert "access" in body
    assert "refused" in body or "doesn't have it" in body
    for private in ("example-host", "cut-off-run", "b10c0001", "certificate"):
        assert private not in body
    assert world.svc.state.blocks()


def test_unknown_ansible_ending_reason_does_not_invent_a_kill(world):
    from ferry.results import RunResult
    with world.svc.inventory_blocks.execution("homelab", world.sha, 1, []) as execution:
        execution["result"] = RunResult(2, ended=False)
    assert world.svc.state.blocks()[0]["reason"] == "no proof that Ansible ended by itself"


def test_timeout_status_names_limit_block_and_possible_host_tasks(world, monkeypatch):
    from ferry.engine import Outcome
    from ferry.results import RunResult
    cutoff(world)
    published = []
    monkeypatch.setattr(world.svc, "_status", lambda *args: published.append(args))
    world.svc._apply_status(world.sha, "homelab",
                            Outcome(False, "apply", run=RunResult(-9, timed_out=True), extra={}), "operator")
    [status] = published
    assert status[3] == "failure"
    assert "job limit" in status[4]
    assert "blocked" in status[4]
    assert "tasks may still run on hosts" in status[4]


def test_unverified_release_comment_states_ferry_did_not_check(world):
    cutoff(world, deadline=None)
    world.svc.vcs.is_human = Mock(return_value=True)
    world.command("/ferry release homelab b10c0001 --unverified inspected execution and hosts")
    world.drain()
    bodies = world.comments if isinstance(world, GitHubWorld) else world.notes
    assert "not checked by ferry" in bodies[-1]["body"]
    assert "ferry does not know whether tasks are still running on hosts" in bodies[-1]["body"]
