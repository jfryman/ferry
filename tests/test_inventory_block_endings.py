"""Ansible completion is distinct from a successful playbook or a posted report."""
import json
import multiprocessing
import os
from pathlib import Path
import signal
import sys
import time
from types import SimpleNamespace

import pytest

from ferry.executor import ExecutorRunner
from ferry.runner import AnsibleRunner, RunRequest
from test_inventory_blocks import world
from test_inventory_block_revisions import one_executor
from test_runs import api, signer


@pytest.mark.parametrize("kind", ["local", "executor"])
def test_real_signal_killed_ansible_blocks(world, tmp_path, kind):
    binary = tmp_path / "ansible-playbook"
    binary.write_text(f"#!{sys.executable}\nimport os, signal\nos.kill(os.getpid(), signal.SIGKILL)\n")
    binary.chmod(0o755)

    def execute(runner):
        with world.svc.inventory_blocks.execution("homelab", world.sha, 1, []) as execution:
            result = runner.run(RunRequest("site.yml", "inventory", check=False))
            execution["record_result"](result)
        assert result.rc == -signal.SIGKILL
        assert not result.ended
        assert len(world.svc.state.blocks()) == 1

    if kind == "local":
        execute(AnsibleRunner(tmp_path, "BUSY", ansible_playbook=str(binary)))
    else:
        with one_executor(tmp_path, binary=str(binary)) as socket:
            execute(ExecutorRunner(socket, tmp_path, "BUSY"))


@pytest.mark.parametrize("finish,blocked", [
    ({"ok": False}, True), ({"ok": True}, False),
    ({"ok": False, "ended": True}, False), ({"ok": True, "ended": False}, True),
])
def test_finish_completion_not_success_decides_block(api, finish, blocked):
    status, run = api.request()
    assert status == 201
    assert api.request(f"/api/runs/{run['run_id']}/finish", finish)[0] == 200
    assert bool(api.svc.state.blocks()) is blocked
    if blocked:
        assert api.svc.state.blocks()[0]["reason"] == "no proof that Ansible ended by itself"


@pytest.mark.parametrize("handle_term", [False, True])
def test_real_sigterm_operator_reports_cutoff(api, tmp_path, monkeypatch, handle_term):
    import ferry.operator as operator
    repo = tmp_path / "client"
    repo.mkdir()
    (repo / "site.yml").write_text("[]\n")
    (repo / "ferry.yaml").write_text("inventories:\n  - name: homelab\n    path: inventory\n")
    (repo / "inventory").write_text("localhost\n")
    binary = tmp_path / "ansible-playbook"
    ready = tmp_path / "ready"
    handler = "import signal, sys\nsignal.signal(signal.SIGTERM, lambda *args: sys.exit(0))\n" if handle_term else ""
    binary.write_text(f"#!{sys.executable}\nfrom pathlib import Path\nimport time\n{handler}Path({str(ready)!r}).write_text('ready')\ntime.sleep(60)\n")
    binary.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ["PATH"])
    monkeypatch.setattr(operator, "verified_sha", lambda _: api.sha)
    monkeypatch.setattr(operator, "check_requirements", lambda *args: SimpleNamespace(info={"features": ["run.ended"]}))
    # The response uses real service persistence and authorization, not a mocked finish recorder.
    class Response:
        def __init__(self, value): self.value = value
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def read(self, *args): return json.dumps(self.value).encode()
    class Opener:
        def open(self, request, **kwargs):
            path = __import__('urllib.parse', fromlist=['urlsplit']).urlsplit(request.full_url).path
            status, value = api.request(path, json.loads(request.data))
            if status >= 400:
                raise RuntimeError(status)
            return Response(value)
    monkeypatch.setattr(operator.urllib.request, "build_opener", lambda *args: Opener())
    # Use the service's fixed test clock for its granted lease and the client's deadline.
    monkeypatch.setattr(operator.time, "time", lambda: api.now)
    args = SimpleNamespace(repo=repo, service="http://localhost", insecure_http=False,
        playbook="site.yml", token_command="printf identity", inventory="homelab", limit=None, apply=True)
    def run_client():
        raise SystemExit(operator.run(args))
    child = multiprocessing.get_context("fork").Process(target=run_client, name="ferry run")
    child.start()
    try:
        deadline = time.monotonic() + 15
        while not ready.exists() and child.is_alive() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert ready.exists()
        os.kill(child.pid, signal.SIGTERM)
        child.join(10)
        assert not child.is_alive()
        assert child.exitcode == 130
        [block] = api.svc.state.blocks()
        assert block["inventory"] == "homelab"
    finally:
        if child.is_alive():
            child.kill()
            child.join(5)


@pytest.mark.parametrize("value", [None, 1, "true", [], {}])
def test_finish_ended_must_be_boolean(api, value):
    status, run = api.request()
    assert status == 201
    assert api.request(f"/api/runs/{run['run_id']}/finish", {"ok": False, "ended": value})[0] == 400


@pytest.mark.parametrize("reply,ended", [
    ({"rc": -9, "timed_out": False}, False),
    ({"rc": 2, "timed_out": False}, False),
    ({"rc": 2, "timed_out": False, "events": "eyJ0eXBlIjoic3RhdHMifQo="}, True),
    ({"rc": 0, "timed_out": False, "ended": True, "events": "eyJ0eXBlIjoidGFzayJ9Cg=="}, False),
    ({"rc": 0, "timed_out": True}, False),
    ({"rc": 0, "timed_out": False, "ended": "yes"}, False),
    ({"rc": 0, "timed_out": False, "ended": False}, False),
])
def test_old_and_new_executor_completion_evidence(tmp_path, reply, ended):
    with one_executor(tmp_path, reply=reply) as socket:
        runner = ExecutorRunner(socket, tmp_path, "BUSY", timeout=1)
        assert runner.run(RunRequest("site.yml", "inventory")).ended is ended


def test_late_result_not_ended_never_clears_block(world):
    from unittest.mock import Mock
    from ferry import render
    from ferry.vcs.base import Note
    from test_inventory_blocks import cutoff
    row = cutoff(world)
    marker = {key: row[key] for key in ("run_id", "job", "sha", "inventory")}
    marker.update(ok=True, killed_at_limit=False, ended=False)
    world.svc._own_notes = Mock(return_value=[Note(99, world.svc.vcs.bot_username(),
        render.marker("apply", marker, world.svc.marker_key()))])
    world.svc.inventory_blocks.reconcile()
    assert len(world.svc.state.blocks()) == 1


@pytest.mark.parametrize("advertised", [False, True])
def test_operator_negotiates_ended_for_failed_but_finished_playbook(tmp_path, monkeypatch, advertised):
    import ferry.operator as operator
    from test_operator import run_operator
    monkeypatch.setattr(operator, "check_requirements", lambda *args: SimpleNamespace(
        info={"features": ["run.ended"] if advertised else []}))
    rc, requests = run_operator(tmp_path, monkeypatch, "sys.exit(7)\n")
    assert rc == 7
    if advertised:
        assert requests[-1]["ended"] is True
    else:
        assert "ended" not in requests[-1]


@pytest.mark.parametrize("rc,events,missing,ended", [
    (99, [{"type": "task"}], False, False),
    (1, [{"type": "task"}], False, False),
    (2, [{"type": "task"}, {"type": "stats", "hosts": {}}], False, True),
    (4, [], False, True),
    (0, [], True, False),
])
def test_positive_exit_requires_final_callback_after_task(tmp_path, rc, events, missing, ended):
    binary = tmp_path / "ansible-playbook"
    payload = "".join(json.dumps(event) + "\n" for event in events)
    action = "path.unlink()" if missing else f"path.write_text({payload!r})" if payload else "pass"
    binary.write_text(f"#!{sys.executable}\nimport os\nfrom pathlib import Path\n"
                      f"path = Path(os.environ['FERRY_EVENTS_FILE'])\n{action}\nraise SystemExit({rc})\n")
    binary.chmod(0o755)
    runner = AnsibleRunner(tmp_path, "BUSY", ansible_playbook=str(binary), inherit_env=False)
    assert runner.run(RunRequest("site.yml", "inventory")).ended is ended


def test_truncated_callback_cannot_look_like_no_tasks(tmp_path):
    from ferry.runner import CompletionEvidence
    evidence = CompletionEvidence(tmp_path / "events")
    evidence._line('{"type":"task"}')
    evidence.path.write_bytes(b"")
    assert evidence.ended() is False
    evidence.path.write_bytes(b'{"type":"stats"}')
    assert evidence.ended() is False


def test_truncation_before_first_tail_poll_is_not_a_pre_task_exit(tmp_path):
    binary = tmp_path / "ansible-playbook"
    binary.write_text(f"#!{sys.executable}\nimport os\nfrom pathlib import Path\n"
                      "path = Path(os.environ['FERRY_EVENTS_FILE'])\n"
                      "path.write_text('{\"type\":\"task\"}\\n')\n"
                      "path.write_bytes(b'')\nraise SystemExit(99)\n")
    binary.chmod(0o755)
    runner = AnsibleRunner(tmp_path, "BUSY", ansible_playbook=str(binary), inherit_env=False)
    result = runner.run(RunRequest("site.yml", "inventory"))
    assert result.rc == 99
    assert result.ended is False


@pytest.mark.parametrize("payload", [None, b"", b'{"type":"task"}\n{"type":"stats"}'])
def test_older_executor_missing_or_cut_events_are_ambiguous(tmp_path, payload):
    import base64
    reply = {"rc": 99, "timed_out": False}
    if payload is not None:
        reply["events"] = base64.b64encode(payload).decode()
    with one_executor(tmp_path, reply=reply) as path:
        runner = ExecutorRunner(path, tmp_path, "BUSY")
        assert runner.run(RunRequest("site.yml", "inventory")).ended is False


@pytest.mark.parametrize("where", ["temporary-directory", "event-file", "job-environment"])
def test_local_os_failure_proven_before_popen_never_blocks(world, tmp_path, monkeypatch, where):
    from unittest.mock import Mock
    from ferry import runner as runner_module
    from ferry.runner import RunNotStarted
    runner = AnsibleRunner(tmp_path, "BUSY")
    failure = Mock(side_effect=OSError("local preparation unavailable"))
    if where == "temporary-directory":
        monkeypatch.setattr(runner_module.tempfile, "TemporaryDirectory", failure)
    elif where == "event-file":
        monkeypatch.setattr(runner_module, "CompletionEvidence", failure)
    else:
        monkeypatch.setattr(runner, "job_env", failure)
    with pytest.raises(RunNotStarted):
        with world.svc.inventory_blocks.execution("homelab", world.sha, 1, []):
            runner.run(RunRequest("site.yml", "inventory", check=False))
    assert world.svc.state.blocks() == []
    assert world.svc.state.safety_rows("running") == []


@pytest.mark.parametrize("where,ended,ok", [
    ("no such program", True, False),
    ("client configuration", True, False),
    ("interrupted inside Popen", False, False),
    ("closed output pipe", True, True),
])
def test_operator_reports_what_ansible_did_not_how_the_client_ended(tmp_path, monkeypatch, where, ended, ok):
    """Only an ending nobody can vouch for may block: not a run that never started, and not `| head`."""
    import ferry.operator as operator
    from test_operator import run_operator
    monkeypatch.setattr(operator, "check_requirements", lambda *args: SimpleNamespace(info={"features": ["run.ended"]}))
    finishes = []

    class Reply:
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def read(self, *args):
            return json.dumps(dict(run_id="a" * 32, certificate="cert-test-only", vault_password="",
                                   lease_expires_at=time.time() + 300, inventory_path="inventory", known_hosts=None)).encode()

    reached = []

    class Opener:
        def open(self, request, **kwargs):
            if request.full_url.endswith("/finish"):
                finishes.append(json.loads(request.data))
            return Reply()

    launch = operator.subprocess.Popen
    if where in ("no such program", "interrupted inside Popen"):
        error = FileNotFoundError("ansible-playbook") if where == "no such program" else KeyboardInterrupt()

        def fail(command, *args, **kwargs):
            if command[0] == "ansible-playbook":
                reached.append(where)
                raise error
            return launch(command, *args, **kwargs)
        monkeypatch.setattr(operator.subprocess, "Popen", fail)
    elif where == "client configuration":
        def unreadable(path):
            reached.append(where)
            raise ValueError("ferry.yaml")
        monkeypatch.setattr(operator.config, "load", unreadable)
    else:
        class Closed:
            def write(self, text):
                if "PLAY RECAP" in text:
                    reached.append(where)
                    raise BrokenPipeError()
            def flush(self): pass
        monkeypatch.setattr(operator.sys, "stdout", Closed())
    try:
        run_operator(tmp_path, monkeypatch, "print('PLAY RECAP')\n", opener=Opener(), apply=True, reason="test")
    except Exception:
        pass  # how the client itself ends isn't the subject; what it told the service is
    assert reached == [where]
    assert [(f["ended"], f["ok"]) for f in finishes] == [(ended, ok)]
