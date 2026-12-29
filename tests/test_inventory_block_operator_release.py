"""Run-only releases use operator identity, inventory authorization and the same recovery gate."""
import pytest

from test_runs import api, signer, NOW, SUBJECT, OTHER


def block(api, **extra):
    row = dict(run_id="cut-off-run", inventory="homelab", sha=api.sha, hosts=[],
               job=None, pr=None, started=NOW - 120, deadline=NOW - 1,
               reason="ferry ended while it ran", at=NOW, code="b10c0001")
    row.update(extra)
    api.svc.state.block_put(row)
    return row


def release(api, **extra):
    return api.request("/api/runs/release", {"inventory": "homelab", "code": "b10c0001", "reason": "checked execution and hosts", **extra})


def test_run_only_release_authorized_and_audited(api):
    block(api)
    status, answer = release(api, unverified=True)
    if api.svc.settings.mode == "webhook":
        assert status == 404
        assert len(api.svc.state.blocks()) == 1
    else:
        assert status == 200
        assert "not checked by ferry" in answer["evidence"]
        assert "job limit passed" not in answer["evidence"]
        assert "tasks are still running on hosts" in answer["evidence"]
        assert api.svc.state.blocks() == []
        [entry] = api.svc.state.block_audit()
        assert entry["verified"] is False
        assert entry["who"] == SUBJECT
        assert entry["reason"] == "checked execution and hosts"
        assert entry["run_id"] == "cut-off-run"
    assert api.bao.mock_calls == []


@pytest.mark.parametrize("case", ["early", "no-limit", "unauthorized", "blank", "bad-unverified"])
def test_run_only_release_refusals_keep_block(api, case):
    if api.svc.settings.mode != "run-only":
        pytest.skip("run-only API")
    block(api, deadline=NOW+1 if case == "early" else None if case == "no-limit" else NOW-1)
    kwargs = {"reason": " "} if case == "blank" else {"unverified": "yes"} if case == "bad-unverified" else {}
    if case == "unauthorized":
        status, _ = api.request("/api/runs/release", dict(inventory="homelab", code="b10c0001", reason="checked"),
                                token=api.token({"sub": OTHER}))
    else:
        status, _ = release(api, **kwargs)
    assert status in (400, 403, 409)
    assert len(api.svc.state.blocks()) == 1
    assert api.svc.state.block_audit() == []
    assert api.bao.mock_calls == []


def test_run_only_unverified_release_is_explicit_and_audited(api):
    if api.svc.settings.mode != "run-only":
        pytest.skip("run-only API")
    block(api, deadline=None)
    status, answer = release(api, unverified=True)
    assert status == 200
    assert "not checked by ferry" in answer["evidence"]
    [entry] = api.svc.state.block_audit()
    assert entry["verified"] is False


@pytest.mark.parametrize("deadline", [NOW - 1, NOW + 1, None])
def test_run_only_unverified_ignores_legacy_operator_deadline(api, deadline):
    if api.svc.settings.mode != "run-only":
        pytest.skip("run-only API")
    block(api, deadline=deadline)
    assert release(api)[0] == 409
    status, answer = release(api, unverified=True)
    assert status == 200
    assert "not checked by ferry" in answer["evidence"]
    assert api.svc.state.blocks() == []
    assert api.svc.state.block_audit()[0]["verified"] is False


def test_run_only_unverified_cannot_skip_actual_service_deadline(api):
    if api.svc.settings.mode != "run-only":
        pytest.skip("run-only API")
    block(api, pr=1, job=23, deadline=NOW+1)
    assert release(api, unverified=True)[0] == 409
    assert len(api.svc.state.blocks()) == 1


def test_run_only_group_authorization_cannot_trust_local_idle_for_remote_run(api, monkeypatch):
    if api.svc.settings.mode != "run-only":
        pytest.skip("run-only API")
    block(api, deadline=None)
    api.svc.settings.executor_socket = "/example/executor.sock"
    calls = []
    monkeypatch.setattr("ferry.executor.idle_barrier", lambda socket: calls.append(socket) or True)
    status, _ = api.request("/api/runs/release", dict(inventory="homelab", code="b10c0001", reason="checked"),
                            token=api.token({"sub": OTHER, "groups": ["operators-example"]}))
    assert status == 409
    assert calls == []
    assert api.svc.state.blocks()
    assert not api.svc.state.block_audit()


def test_release_cli_does_not_need_checkout_or_key(monkeypatch, capsys):
    from contextlib import closing
    from io import BytesIO
    import json
    from types import SimpleNamespace
    from ferry import cli, operator
    calls = []
    class Opener:
        def open(self, request, **kwargs):
            if request.get_method() == "GET":
                return closing(BytesIO(b'{"api":8,"version":"0.18.2","features":["run.release","run.release_code"]}'))
            calls.append((request.full_url, json.loads(request.data)))
            return closing(BytesIO(b'{"ok":true}'))
    monkeypatch.setattr(operator.urllib.request, "build_opener", lambda *args: Opener())
    monkeypatch.setattr(operator, "verified_sha", lambda *args: pytest.fail("git work during release"))
    def command(args, **kwargs):
        assert args == ["printf", "identity"]
        return SimpleNamespace(returncode=0, stdout="identity")
    monkeypatch.setattr(operator.subprocess, "run", command)
    assert cli.main(["run", "--release", "homelab", "--code", "b10c0001", "--reason", "checked", "--unverified",
                     "--service", "http://localhost", "--token-command", "printf identity"]) == 0
    assert calls == [("http://localhost/api/runs/release",
                      dict(inventory="homelab", code="b10c0001", reason="checked", unverified=True))]
    output = capsys.readouterr().out
    assert "released" in output
    assert "not checked by ferry" in output


@pytest.mark.parametrize("identity", ["invalid", "not-allowed"])
def test_release_requires_global_operator_identity(api, identity):
    if api.svc.settings.mode != "run-only":
        pytest.skip("run-only API")
    block(api)
    token = "invalid" if identity == "invalid" else api.token({"sub": "not-allowed"})
    status, _ = api.request("/api/runs/release", dict(inventory="homelab", reason="checked"), token=token)
    assert status == (401 if identity == "invalid" else 403)
    assert len(api.svc.state.blocks()) == 1
    assert api.bao.mock_calls == []
