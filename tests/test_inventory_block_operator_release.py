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
    status, answer = release(api)
    if api.svc.settings.mode == "webhook":
        assert status == 404
        assert len(api.svc.state.blocks()) == 1
    else:
        assert status == 200
        assert api.svc.state.blocks() == []
        [entry] = api.svc.state.block_audit()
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
    assert release(api, unverified=True)[0] == 200
    [entry] = api.svc.state.block_audit()
    assert entry["verified"] is False


def test_run_only_unverified_cannot_skip_deadline(api):
    if api.svc.settings.mode != "run-only":
        pytest.skip("run-only API")
    block(api, deadline=NOW+1)
    assert release(api, unverified=True)[0] == 409
    assert len(api.svc.state.blocks()) == 1


def test_run_only_group_authorization_and_idle_confirmation(api, monkeypatch):
    if api.svc.settings.mode != "run-only":
        pytest.skip("run-only API")
    block(api, deadline=None)
    api.svc.settings.executor_socket = "/example/executor.sock"
    calls = []
    monkeypatch.setattr("ferry.executor.idle_barrier", lambda socket: calls.append(socket) or True)
    status, _ = api.request("/api/runs/release", dict(inventory="homelab", code="b10c0001", reason="checked"),
                            token=api.token({"sub": OTHER, "groups": ["operators-example"]}))
    assert status == 200
    assert calls == ["/example/executor.sock"]
    [entry] = api.svc.state.block_audit()
    assert entry["who"] == OTHER and entry["verified"] is True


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
    assert "released" in capsys.readouterr().out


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


@pytest.mark.parametrize("roster, claims, expected, hint", [
    (["sub:operator-example"], {}, 200, None),
    (["group:operators-example"], {"groups": ["operators-example"]}, 200, None),
    (["sub:operator-example"], {"sub": OTHER, "groups": ["operator-example"]}, 403, "sub:operator-example"),
    (["group:operator-example"], {}, 403, "group:operator-example"),
    (["sub:Operator-Example"], {}, 403, "sub:Operator-Example"),
    (["operator-example"], {}, 403, "nobody"),
    ([], {}, 403, "nobody"),
])
def test_run_only_manual_release_roster(api, roster, claims, expected, hint):
    if api.svc.settings.mode != "run-only":
        pytest.skip("run-only API")
    main, _ = api.main.return_value
    path = main / "ferry.yaml"
    path.write_text(path.read_text() + f"apply:\n  release_allowed: {roster}\n")
    block(api)
    status, answer = api.request("/api/runs/release", {
        "inventory": "homelab", "code": "b10c0001", "reason": "inspected hosts",
    }, token=api.token(claims))
    assert status == expected, answer
    assert bool(api.svc.state.blocks()) == (expected == 403)
    if hint:
        assert hint in answer["error"]
    api.main.assert_called_once_with(api.svc.settings.default_branch)
    assert api.bao.mock_calls == []


def test_empty_release_roster_logs_when_config_is_read(tmp_path, caplog):
    from ferry.config import load

    path = tmp_path / "ferry.yaml"
    path.write_text("inventories: [{name: staging, path: inventories/staging}]\n")
    old = load(path)
    assert old.apply.release_allowed is None
    assert "nobody" not in caplog.text
    path.write_text(path.read_text() + "apply: {release_allowed: []}\n")
    new = load(path)
    assert new.apply.release_allowed == []
    assert "nobody may manually release" in caplog.text
    assert old.digest() == new.digest()


@pytest.mark.parametrize("value", ["null", "false", "not-a-list", "['sub:']", "['group: ']", "['unknown:ops']"])
def test_invalid_release_roster_cannot_fall_back_to_legacy(tmp_path, value):
    from ferry.config import load

    path = tmp_path / "ferry.yaml"
    path.write_text(f"inventories: [{{name: staging, path: inventories/staging}}]\n"
                    f"apply: {{release_allowed: {value}}}\n")
    with pytest.raises(ValueError):
        load(path)
