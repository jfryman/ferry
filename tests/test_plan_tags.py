"""Task selection is reviewed plan intent, shared by both drivers and the executor."""
import pytest

from itertools import permutations

from ferry import render
from ferry.runner import RunRequest, AnsibleRunner
from ferry.executor import ExecutorRunner
from ferry.webhook import classify_command, command_options, parse_note_event, trigger_pipeline
from test_plan_limit import env, last_marker, plan_run, SHA, SHA2, EVERYTHING


@pytest.mark.parametrize("option", ["--tags dns,verify", "--tags=dns,verify", "--skip-tags telemetry", "--skip-tags=telemetry"])
def test_parse_options(option):
    kind, match = classify_command(f"/ferry plan lab --sha abcdef12 {option} --limit all")
    assert kind == "run"
    opts = command_options(match)
    assert opts["sha"] == "abcdef12" and opts["limit"] == "all"
    assert opts["skip-tags" if "skip" in option else "tags"] == ("telemetry" if "skip" in option else "dns,verify")


@pytest.mark.parametrize("text", ["--tags", "--tags dns --tags web", "--sha invalid", "--skip-tags a b"])
def test_bad_syntax(text):
    assert classify_command("/ferry plan " + text)[0] == "bad"


@pytest.mark.parametrize("tags,skip", [("dns,verify", None), (None, "telemetry"), ("dns,dns", "telemetry")])
def test_plan_apply_exact_selection(env, tags, skip):
    vcs, make = env
    vcs.add_cr(1, SHA, files=EVERYTHING)
    eng, runner = make(plan_run())
    assert eng.plan(1, SHA, "pip", tags=tags, skip_tags=skip).ok
    assert (runner.requests[0].tags, runner.requests[0].skip_tags) == (tags, skip)
    planned = last_marker(vcs)[1]
    eng, runner = make(plan_run())
    assert eng.apply(1, SHA, "james", expected_plan=planned).ok
    assert (runner.requests[0].tags, runner.requests[0].skip_tags) == (tags, skip)
    for note in vcs.notes[1]:
        assert "**Partial task selection:**" in note.body
        assert "skip-tags:" in note.body
    assert last_marker(vcs)[1].get("tags") == tags
    assert last_marker(vcs)[1].get("skip_tags") == skip


@pytest.mark.parametrize("field", ["tags", "skip_tags"])
def test_selection_changed_since_precheck_refuses(env, field):
    vcs, make = env
    vcs.add_cr(1, SHA, files=EVERYTHING)
    eng, _ = make(plan_run(), plan_run())
    eng.plan(1, SHA, "pip", **{field: "dns"})
    reviewed = last_marker(vcs)[1]
    eng.plan(1, SHA, "pip", **{field: "web"})
    eng, runner = make()
    out = eng.apply(1, SHA, "james", expected_plan=reviewed)
    assert not out.ok and "plan changed" in " ".join(out.reasons) and not runner.requests


@pytest.mark.parametrize("field", ["tags", "skip_tags"])
@pytest.mark.parametrize("value", ["", "dns,,web", "a b", "-x", "{{x}}", "a" * 1025, 7])
def test_invalid_plan_tags_refused(env, field, value):
    vcs, make = env
    vcs.add_cr(1, SHA, files=EVERYTHING)
    eng, runner = make()
    assert not eng.plan(1, SHA, "pip", **{field: value}).ok
    assert not runner.requests


def test_autoplan_drops_tags(env):
    vcs, make = env
    vcs.add_cr(1, SHA, files=EVERYTHING)
    eng, _ = make(plan_run())
    eng.plan(1, SHA, "pip", tags="dns", skip_tags="telemetry")
    vcs.crs[1].head_sha = SHA2
    eng, runner = make(plan_run(), plan_run())
    assert eng.plan(1, SHA2, "pip").ok
    assert "tags" not in last_marker(vcs)[1] and "skip_tags" not in last_marker(vcs)[1]
    assert eng.apply(1, SHA2, "james").ok
    assert all(r.tags is None and r.skip_tags is None for r in runner.requests)


def test_runner_and_executor_pass_one_argv_value(tmp_path):
    req = RunRequest("site.yml", "inventory.yml", tags="dns,dns", skip_tags="telemetry")
    expected = ["--tags", "dns,dns", "--skip-tags", "telemetry"]
    runner = AnsibleRunner(tmp_path, "BUSY")
    assert runner.args(req)[3:7] == expected
    executor = ExecutorRunner("/tmp/example.sock", tmp_path, "BUSY")
    assert executor.request(req)["args"][3:7] == expected


def test_ci_tags_round_trip():
    note = {"object_kind": "note", "user": {"username": "pip"},
            "object_attributes": {"noteable_type": "MergeRequest", "note": "/ferry plan --tags=dns --skip-tags telemetry"},
            "merge_request": {"iid": 1, "state": "opened", "source_branch": "feature", "source_project_id": 1, "target_project_id": 1}}
    cmd = parse_note_event(note, "ferry")
    class Client:
        def request(self, method, path, data):
            assert data["variables"]["FERRY_TAGS"] == "dns"
            assert data["variables"]["FERRY_SKIP_TAGS"] == "telemetry"
            return {"id": 1}
    assert trigger_pipeline(Client(), "example", "token", cmd) == 1
    for text in ("/ferry apply --tags dns", "/ferry apply --skip-tags telemetry", "/ferry plan --tags=dns,,web"):
        note["object_attributes"]["note"] = text
        assert parse_note_event(note, "ferry") is None


@pytest.mark.parametrize("tags,skip,expected", [
    (None, None, {"ordinary", "always"}),
    ("dns", None, {"dns", "always"}),
    ("never", None, {"dns", "always"}),
    ("dns", "never,always", set()),
    ("ordinary", None, {"ordinary", "always"}),
])
def test_native_ansible_special_tags(tmp_path, tags, skip, expected):
    """Match ferry run: pass intent to Ansible, including its never/always semantics."""
    (tmp_path / "inventory.yml").write_text("all:\n  hosts:\n    localhost:\n      ansible_connection: local\n")
    (tmp_path / "site.yml").write_text('''- hosts: all
  gather_facts: false
  tasks:
    - name: ordinary
      ansible.builtin.debug: {msg: ordinary}
      tags: [ordinary]
    - name: dns
      ansible.builtin.debug: {msg: dns}
      tags: [never, dns]
    - name: always
      ansible.builtin.debug: {msg: always}
      tags: [always]
''')
    runner = AnsibleRunner(tmp_path, "BUSY", echo=lambda _: None)
    result = runner.run(RunRequest("site.yml", "inventory.yml", tags=tags, skip_tags=skip))
    assert result.clean
    for name in ("ordinary", "dns", "always"):
        assert (f"TASK [{name}]" in result.log_tail) == (name in expected)


@pytest.mark.parametrize("field", ["tags", "skip_tags"])
def test_unreadable_trusted_plan_selection_refused(env, field):
    vcs, make = env
    vcs.add_cr(1, SHA, files=EVERYTHING)
    eng, _ = make(plan_run())
    eng.plan(1, SHA, "pip")
    meta = last_marker(vcs)[1]
    meta[field] = ["dns"]
    vcs.post_note(1, render.marker("plan", meta))
    eng, runner = make()
    out = eng.apply(1, SHA, "james")
    assert not out.ok and "tags can't be read" in " ".join(out.reasons)
    assert not runner.requests


def test_limit_and_tags_compose_without_tagging_the_resolver(env):
    from fakes import resolve_run
    vcs, make = env
    vcs.add_cr(1, SHA, files=EVERYTHING)
    eng, runner = make(resolve_run(["dns-1"], ["dns-1", "web-1"]), plan_run())
    assert eng.plan(1, SHA, "pip", limit="dns-1", tags="dns", skip_tags="telemetry").ok
    assert runner.requests[0].tags is None and runner.requests[0].skip_tags is None
    assert runner.requests[1].limit == "dns-1" and runner.requests[1].tags == "dns"
    eng, runner = make(plan_run())
    assert eng.apply(1, SHA, "james").ok
    assert (runner.requests[0].limit, runner.requests[0].tags, runner.requests[0].skip_tags) == ("dns-1", "dns", "telemetry")


def test_tampering_tag_selection_breaks_the_plan_signature(env):
    vcs, make = env
    vcs.add_cr(1, SHA, files=EVERYTHING)
    eng, _ = make(plan_run())
    eng.marker_key = b"example-marker-key"
    eng.plan(1, SHA, "pip", tags="dns")
    note = vcs.notes[1][-1]
    vcs.edit_note(1, note.id, note.body.replace('"tags": "dns"', '"tags": "web"'))
    eng, runner = make()
    eng.marker_key = b"example-marker-key"
    out = eng.apply(1, SHA, "james")
    assert not out.ok and "no ferry plan" in " ".join(out.reasons) and not runner.requests


def test_empty_scope_keeps_selection_visible(env):
    vcs, make = env
    vcs.add_cr(1, SHA, files=["README.md"])
    eng, runner = make()
    assert eng.plan(1, SHA, "pip", tags="dns", skip_tags="telemetry").ok
    assert eng.apply(1, SHA, "james").ok
    assert all("Partial task selection" in n.body for n in vcs.notes[1])
    assert not runner.requests


@pytest.mark.parametrize("via_env", [False, True])
def test_ci_cli_plan_selection(monkeypatch, via_env):
    from ferry import cli
    from ferry.engine import Outcome
    class Engine:
        def plan(self, *args, **kwargs):
            assert kwargs == {"limit": None, "tags": "dns", "skip_tags": "telemetry", "playbook": None}
            return Outcome(True, "plan")
    monkeypatch.setattr(cli, "build_engine", lambda args: Engine())
    monkeypatch.setattr(cli, "_mr_args", lambda args: (1, SHA, "operator"))
    monkeypatch.delenv("CI_PIPELINE_SOURCE", raising=False)
    monkeypatch.delenv("FERRY_LIMIT", raising=False)
    monkeypatch.delenv("FERRY_TAGS", raising=False)
    monkeypatch.delenv("FERRY_SKIP_TAGS", raising=False)
    args = ["plan"]
    if via_env:
        monkeypatch.setenv("FERRY_TAGS", "dns")
        monkeypatch.setenv("FERRY_SKIP_TAGS", "telemetry")
    else:
        args += ["--tags=dns", "--skip-tags", "telemetry"]
    assert cli.main(args) == 0


@pytest.mark.parametrize("flag", ["--tags", "--skip-tags"])
def test_ci_cli_apply_refuses_selection(monkeypatch, flag):
    from ferry import cli
    monkeypatch.setattr(cli, "build_engine", lambda args: pytest.fail("no engine or credentials"))
    with pytest.raises(SystemExit) as e:
        cli.main(["apply", flag, "dns"])
    assert e.value.code == 2


@pytest.mark.parametrize("options", list(permutations(["--sha abcdef12", "--limit=all", "--tags=dns", "--skip-tags telemetry"])))
def test_all_plan_option_orders(options):
    kind, match = classify_command("/ferry plan lab " + " ".join(options))
    assert kind == "run"
    assert command_options(match) == {"sha": "abcdef12", "limit": "all", "tags": "dns", "skip-tags": "telemetry"}


@pytest.mark.parametrize("source", ["push", "merge_request_event"])
def test_automatic_ci_plans_drop_tags(monkeypatch, source):
    from ferry import cli
    from ferry.engine import Outcome
    class Engine:
        def plan(self, *args, **kwargs):
            assert kwargs["tags"] is None and kwargs["skip_tags"] is None
            return Outcome(True, "plan")
    monkeypatch.setattr(cli, "build_engine", lambda args: Engine())
    monkeypatch.setattr(cli, "_mr_args", lambda args: (1, SHA, "operator"))
    monkeypatch.setenv("CI_PIPELINE_SOURCE", source)
    monkeypatch.setenv("FERRY_TAGS", "dns")
    monkeypatch.setenv("FERRY_SKIP_TAGS", "telemetry")
    assert cli.main(["plan", "--tags=web"]) == 0
