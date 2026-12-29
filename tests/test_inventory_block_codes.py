"""A release names the exact current block independently of code-host clock skew."""
import re
from unittest.mock import Mock
import pytest
from ferry.state import MemoryState, SQLiteState
from test_inventory_blocks import world, cutoff, GitHubWorld
from test_runs import api, signer
from test_service import NOW


def say(world, text):
    event = world.comment_event if isinstance(world, GitHubWorld) else world.note_event
    return world.deliver("issue_comment" if isinstance(world, GitHubWorld) else "Note Hook", event(text))


def test_each_new_block_including_same_run_gets_new_code(world):
    manager = world.svc.inventory_blocks
    row = cutoff(world)
    manager.put(row, "first cut-off")
    [first] = world.svc.state.blocks()
    assert re.fullmatch("[0-9a-f]{8}", first["code"])
    manager.release(first, "example-human", "checked")
    manager.put(first, "another cut-off")
    [second] = world.svc.state.blocks()
    assert re.fullmatch("[0-9a-f]{8}", second["code"])
    assert first["code"] != second["code"]


@pytest.mark.parametrize("persistent", [False, True])
def test_startup_assigns_missing_code_without_changing_cutoff(world, tmp_path, persistent):
    world.svc.state = SQLiteState(tmp_path / "state.db") if persistent else MemoryState()
    row = cutoff(world)
    row.pop("code", None)
    world.svc.state.block_put(row)
    world.svc.inventory_blocks.recover(startup=True)
    [saved] = world.svc.state.blocks()
    code = saved.pop("code")
    assert re.fullmatch("[0-9a-f]{8}", code)
    assert saved == row
    world.svc.inventory_blocks.recover(startup=True)
    assert world.svc.state.blocks()[0]["code"] == code


@pytest.mark.parametrize("token", ["", "deadbeef", "not-a-code"])
def test_missing_wrong_code_never_releases_and_shows_current_command(world, token):
    row = cutoff(world, code="1234abcd")
    world.svc.vcs.is_human = Mock(return_value=True)
    say(world, f"/ferry release homelab {token} inspected hosts")
    world.drain()
    assert world.svc.state.blocks() == [row]
    assert world.svc.state.block_audit() == []
    body = (world.comments if isinstance(world, GitHubWorld) else world.notes)[-1]["body"]
    assert "/ferry release homelab 1234abcd REASON" in body
    if token == "deadbeef":
        assert "first" in body and "code" in body and "reason" in body


def test_stale_comment_and_old_code_cannot_release_replacement(world):
    world.svc.vcs.is_human = Mock(return_value=True)
    manager = world.svc.inventory_blocks
    old = cutoff(world, code="1234abcd")
    manager.release(old, "example-human", "checked old block")
    manager.put(old, "blocked again")
    [current] = world.svc.state.blocks()
    say(world, "/ferry release homelab 1234abcd checked the old block")
    world.drain()
    assert world.svc.state.blocks() == [current]
    body = (world.comments if isinstance(world, GitHubWorld) else world.notes)[-1]["body"]
    assert "gone" in body and "another" in body
    assert current["code"] in body


def test_correct_code_keeps_hex_prefix_in_reason_and_only_releases_its_block(world):
    world.svc.vcs.is_human = Mock(return_value=True)
    cutoff(world, run_id="one", code="1234abcd")
    other = cutoff(world, run_id="two", code="5678abcd")
    say(world, "/ferry release homelab 1234abcd deadbeef is part of my reason")
    world.drain()
    assert world.svc.state.blocks() == [other]
    [entry] = world.svc.state.block_audit()
    assert entry["code"] == "1234abcd" and entry["run_id"] == "one"
    assert entry["reason"] == "deadbeef is part of my reason"


@pytest.mark.parametrize("code", [None, "deadbeef", "1234abcd"])
def test_run_only_requires_current_code_before_release(api, code):
    if api.svc.settings.mode != "run-only":
        pytest.skip("run-only API")
    row = dict(run_id="code-test", inventory="homelab", code="1234abcd", sha=api.sha,
               hosts=[], job=None, pr=None, started=NOW - 120, deadline=NOW - 1,
               reason="cut-off", at=NOW)
    api.svc.state.block_put(row)
    payload = dict(inventory="homelab", reason="checked hosts", unverified=True)
    if code is not None:
        payload["code"] = code
    status, answer = api.request("/api/runs/release", payload)
    assert status == (200 if code == "1234abcd" else 409)
    assert bool(api.svc.state.blocks()) is (code != "1234abcd")
    if code != "1234abcd":
        assert "--code 1234abcd --reason TEXT" in answer["error"]
    else:
        assert api.svc.state.block_audit()[0]["code"] == "1234abcd"
    assert api.bao.mock_calls == []


def test_jobs_shows_public_code_without_metric_labels(world):
    import http.client
    import json
    import threading
    from ferry.service import BoundedHTTPServer, make_handler
    row = cutoff(world, code="1234abcd")
    server = BoundedHTTPServer(("127.0.0.1", 0), make_handler(world.svc), 4)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        client = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=5)
        client.request("GET", "/jobs")
        response = client.getresponse()
        assert response.status == 200
        [shown] = json.loads(response.read())["inventory_blocks"]
        assert shown == {key: row[key] for key in ("inventory", "code", "run_id", "job", "at")}
        client.close()
    finally:
        server.stop()
        server.server_close()
        thread.join(timeout=5)
        assert not thread.is_alive()
    metrics = world.svc.render_metrics()
    assert "ferry_inventory_blocks 1\n" in metrics
    assert "ferry_inventory_blocks{" not in metrics
    assert row["code"] not in metrics


def test_archived_release_retains_code_and_cutoff_run(world, tmp_path):
    from ferry.audit import AuditSink, AuditStore
    store = AuditStore(tmp_path / "audit.db")
    world.svc.audit = AuditSink(store, "https://example.test", "example/repo")
    row = cutoff(world, code="1234abcd")
    entry = world.svc.inventory_blocks.release(row, "example-human", "checked")
    [followup] = store.followups(entry["audit_id"])
    assert followup["code"] == row["code"]
    assert followup["cutoff_run"] == row["run_id"]


def test_release_cli_preserves_current_commands_with_long_host_lists(world, monkeypatch, capsys):
    from contextlib import closing
    from io import BytesIO
    import json
    from types import SimpleNamespace
    import urllib.error
    from ferry import cli, operator
    world.svc.settings.mode = "run-only"
    hosts = [f"example-host-{index}-" + "x" * 100 for index in range(80)]
    cutoff(world, run_id="a" * 32, code="1234abcd", hosts=hosts)
    cutoff(world, run_id="b" * 32, code="5678abcd", hosts=hosts)
    _, error = world.svc.inventory_blocks.select_release("homelab", "deadbeef")
    class Opener:
        def open(self, request, **kwargs):
            if request.get_method() == "GET":
                return closing(BytesIO(b'{"api":9,"version":"0.18.2","features":["run.release_code"]}'))
            raise urllib.error.HTTPError(request.full_url, 409, "refused", {"Content-Type": "application/json"},
                                         BytesIO(json.dumps({"error": error}).encode()))
    monkeypatch.setattr(operator.urllib.request, "build_opener", lambda *args: Opener())
    monkeypatch.setattr(operator, "verified_sha", lambda *args: pytest.fail("release must not inspect git"))
    monkeypatch.setattr(operator.subprocess, "run", lambda *args, **kwargs: SimpleNamespace(returncode=0, stdout="identity"))
    assert cli.main(["run", "--release", "homelab", "--code", "deadbeef", "--reason", "checked",
                     "--service", "http://localhost", "--token-command", "printf identity"]) != 0
    captured = capsys.readouterr()
    text = captured.out + captured.err
    for code in ["1234abcd", "5678abcd"]:
        assert f"ferry run --release homelab --code {code} --reason TEXT" in text
    assert len(text) < 2500
    assert len(world.svc.state.blocks()) == 2
