"""`/ferry plan --playbook PATH`: only listed playbooks run, apply runs the planned one, and a plan of an
extra playbook never stands in for the default one."""

import pytest

from fakes import FakeRunner, FakeVCS
from ferry import config, render
from ferry.engine import Engine, matched_no_hosts, unchanged
from ferry.locks import MemoryLocks
from ferry.sanitize import Redactor
from ferry.webhook import classify_command, command_options, parse_note_event, trigger_pipeline
from test_plan_limit import NOW, SHA, SHA2, last_marker, plan_run
from test_service import states
from test_shared_plans import Side, kind  # noqa: F401 - kind is a fixture

USERS = "users.yml"
CHRONY = ["roles/chrony/tasks/main.yml"]


@pytest.fixture
def repo(repo):
    """The usual repo, with an extra playbook that only the printers group and one role are in."""
    (repo / USERS).write_text("- name: Users\n  hosts: printers\n  roles: [unused]\n")
    (repo / "ferry.yaml").write_text(f"playbooks: [{USERS}]\n" + (repo / "ferry.yaml").read_text())
    return repo


@pytest.fixture
def env(repo):
    (repo / "ferry.yaml").write_text((repo / "ferry.yaml").read_text() + "  min_approvals: 0\n")
    cfg = config.load(repo / "ferry.yaml")
    vcs, locks = FakeVCS(), MemoryLocks()
    red = Redactor(cfg.redact.patterns, cfg.redact.env_vars, cfg.redact.sensitive_paths, environ={})

    def make(*runs):
        runner = FakeRunner(*runs)
        return Engine(cfg, repo, runner, vcs, locks, red, lambda: NOW), runner

    return vcs, make


# ---- ferry.yaml and the command ------------------------------------------------------------------

@pytest.mark.parametrize("value", [
    "users.yml", "[users]", "[/etc/users.yml]", "[../users.yml]", "[a/../users.yml]", "[./users.yml]",
    "['-e.yml']", "['a b.yml']", "['{{ x }}.yml']", "[7]", "[users.yml, users.yml]", "[site.yml]"])
def test_bad_playbooks_in_ferry_yaml_are_an_error(tmp_path, value):
    (tmp_path / "ferry.yaml").write_text(f"playbooks: {value}\n")
    with pytest.raises(ValueError, match="playbooks"):
        config.load(tmp_path / "ferry.yaml")


def test_the_list_is_part_of_the_config_digest(tmp_path):
    before = config.load(tmp_path / "ferry.yaml").digest()
    (tmp_path / "ferry.yaml").write_text("playbooks: [users.yml]\n")
    assert config.load(tmp_path / "ferry.yaml").digest() != before


@pytest.mark.parametrize("option", ["--playbook users.yml", "--playbook=users.yml", "--playbook 'users.yml'"])
def test_parse_option(option):
    what, match = classify_command(f"/ferry plan homelab {option} --limit all")
    assert what == "run" and command_options(match) == {"playbook": "users.yml", "limit": "all"}


@pytest.mark.parametrize("text", ["--playbook", "--playbook a.yml --playbook b.yml", "--playbook a.yml b.yml"])
def test_bad_syntax(text):
    assert classify_command("/ferry plan " + text)[0] == "bad"


# ---- the engine ----------------------------------------------------------------------------------

def test_apply_runs_exactly_the_planned_playbook(env):
    vcs, make = env
    vcs.add_cr(1, SHA, files=["roles/unused/tasks/main.yml"])
    eng, runner = make(plan_run())
    assert eng.plan(1, SHA, "pip", playbook=USERS).ok
    assert (runner.requests[0].playbook, runner.requests[0].limit) == (USERS, "printers")
    planned = last_marker(vcs)[1]
    assert planned["playbook"] == USERS
    eng, runner = make(plan_run())
    assert eng.apply(1, SHA, "james", expected_plan=planned).ok
    assert (runner.requests[0].playbook, runner.requests[0].check) == (USERS, False)
    assert last_marker(vcs)[1]["playbook"] == USERS
    assert all("**Playbook:**" in n.body and "default playbook is not part" in n.body for n in vcs.notes[1])


def test_scope_comes_from_the_selected_playbook(env):
    """chrony is in site.yml and not in users.yml; `unused` is the other way round."""
    vcs, make = env
    eng, _ = make()
    assert eng.scope_for(CHRONY).everything and eng.scope_for(CHRONY, playbook=USERS).empty
    other = ["roles/unused/tasks/main.yml"]
    assert eng.scope_for(other).empty and eng.scope_for(other, playbook=USERS).limit == "printers"


def test_naming_the_default_playbook_is_an_ordinary_plan(env):
    vcs, make = env
    vcs.add_cr(1, SHA, files=CHRONY)
    eng, runner = make(plan_run())
    assert eng.plan(1, SHA, "pip", playbook="site.yml").ok
    assert runner.requests[0].playbook == "site.yml" and "playbook" not in last_marker(vcs)[1]


@pytest.mark.parametrize("name", ["other.yml", "playbooks/base.yml", "", "../users.yml", 7])
def test_an_unlisted_playbook_is_refused(env, name):
    vcs, make = env
    vcs.add_cr(1, SHA, files=CHRONY)
    eng, runner = make()
    out = eng.plan(1, SHA, "pip", playbook=name)
    assert not out.ok and "isn't in ferry.yaml's `playbooks`" in out.reasons[0]
    assert not runner.requests and eng.locks.get("homelab") is None


@pytest.mark.parametrize("value", ["other.yml", None, ["users.yml"], ""])
def test_apply_refuses_a_plan_whose_playbook_is_not_listed(env, value):
    vcs, make = env
    vcs.add_cr(1, SHA, files=CHRONY)
    eng, _ = make(plan_run())
    eng.plan(1, SHA, "pip")
    vcs.post_note(1, render.marker("plan", {**last_marker(vcs)[1], "playbook": value}))
    eng, runner = make()
    out = eng.apply(1, SHA, "james")
    assert not out.ok and "playbook isn't in ferry.yaml" in " ".join(out.reasons) and not runner.requests


def test_a_new_plan_drops_the_selection(env):
    vcs, make = env
    vcs.add_cr(1, SHA, files=["ferry.yaml"])
    eng, _ = make(plan_run())
    eng.plan(1, SHA, "pip", playbook=USERS)
    reviewed = last_marker(vcs)[1]
    eng, runner = make(plan_run(), plan_run())
    eng.plan(1, SHA, "pip")
    stale = eng.apply(1, SHA, "james", expected_plan=reviewed)
    assert not stale.ok and "plan changed" in " ".join(stale.reasons)
    assert eng.apply(1, SHA, "james").ok
    assert [r.playbook for r in runner.requests] == ["site.yml", "site.yml"]


def test_an_extra_playbook_never_auto_passes():
    counts = {"hosts": 2, "changed_tasks": 0, "failed_tasks": 0}
    plan = {"clean": True, "counts": counts}
    assert unchanged(plan) and not unchanged({**plan, "playbook": USERS})
    noop = {"clean": True, "noop": True}
    assert matched_no_hosts(noop) and not matched_no_hosts({**noop, "playbook": USERS})


def test_drift_runs_the_default_playbook(env):
    vcs, make = env
    eng, runner = make(plan_run())
    eng.drift(SHA2, write_report=False)
    assert [r.playbook for r in runner.requests] == ["site.yml"]


# ---- the service, on both code hosts -------------------------------------------------------------

def record(side):
    posted = []
    side.svc.settings.commit_status = True

    def spy(sha, name, state, description, url=None):
        posted.append({"context": name, "state": state, "description": description})
    side.svc.vcs.set_status = spy
    return posted


@pytest.fixture
def side(kind, repo, tmp_path):  # noqa: F811
    return Side(kind, repo, tmp_path)


def approve(side):
    if side.gitlab:
        side.w.approved_by = [{"user": {"username": "alice"}, "approved_at": "2026-11-20T12:05:00Z"}]
    else:
        side.approve()


def files(side, *names):
    from test_gitlab_service import MR as GL_MR
    from test_service import R
    if side.gitlab:
        side.w.gl.routes[("GET", f"{GL_MR}/diffs")] = [{"old_path": n, "new_path": n} for n in names]
    else:
        side.w.gh.routes[("GET", f"{R}/pulls/1/files")] = [{"filename": n} for n in names]


def test_plan_and_apply_through_the_service(side):
    files(side, "roles/unused/tasks/main.yml")
    posted = record(side)
    side.say(f"/ferry plan --playbook {USERS}")
    assert side.one()["ok"]
    approve(side)
    side.say("/ferry apply")
    assert side.one()["ok"]
    assert [(r.playbook, r.check) for r in side.runner.requests] == [(USERS, True), (USERS, False)]
    assert [j["playbook"] for j in side.svc.state.jobs()] == [USERS, USERS]
    # The merge gate means the default playbook: applying another one must not pass it.
    apply_states = states(posted, "ferry/apply: homelab")
    assert "success" not in [s for s, _ in apply_states]
    assert apply_states[-1] == ("failure", f"only {USERS} applied; plan the default playbook next")


def test_a_playbook_that_reaches_no_host_does_not_pass_the_merge_gate(side):
    files(side, *CHRONY)  # in site.yml, not in users.yml
    posted = record(side)
    side.say(f"/ferry plan --playbook {USERS}")
    assert side.one()["ok"]
    approve(side)
    side.say("/ferry apply")
    assert side.one()["ok"]
    assert not side.runner.requests and "Nothing to apply" in side.said[-1]["body"]
    assert "success" not in [s for s, _ in states(posted, "ferry/apply: homelab")]


@pytest.mark.parametrize("command, why", [
    ("plan --playbook other.yml", "isn't in ferry.yaml's `playbooks`"),
    ("plan --playbook ../users.yml", "didn't run: `--playbook` must be a plain path"),
    ("plan --playbook users", "didn't run: `--playbook` must be a .yml"),
    (f"apply --playbook {USERS}", "takes no `--playbook`")])
def test_refusals_cost_no_lock_and_no_run(side, monkeypatch, command, why):
    from ferry import service
    monkeypatch.setattr(service, "job_credentials", lambda *a, **k: pytest.fail("no credentials"))
    side.say(f"/ferry {command}")
    if not side.svc.jobs.empty():
        assert not side.one()["ok"]
    assert why in side.said[-1]["body"]
    assert not side.runner.requests and side.w.locks.get("homelab") is None


@pytest.mark.parametrize("held, asked", [("plan", f"plan --playbook {USERS}"), (f"plan --playbook {USERS}", "plan")])
def test_a_plan_of_another_playbook_is_not_shared(side, held, asked):
    side.say(f"/ferry {held}")
    side.say(f"/ferry {asked}")
    assert side.svc.jobs.qsize() == 2


def test_catch_up_ignores_an_extra_playbooks_apply(side):
    """Catch-up runs the default playbook, so this apply must neither clear nor add pending hosts."""
    # ntp-1 waits for another change's default playbook; this apply reaches it with a different one.
    side.svc.state.defer_put({"inventory": "homelab", "host": "ntp-1", "pr": 9, "state": "merge", "sha": "a" * 40})
    before = side.svc.state.defer_rows()
    assert before
    files(side, "roles/unused/tasks/main.yml")
    side.say(f"/ferry plan --playbook {USERS}")
    side.one()
    approve(side)
    side.say("/ferry apply")
    assert side.one()["ok"]
    assert side.svc.state.defer_rows() == before and side.svc.state.applied_get("homelab") is None


# ---- the CI driver -------------------------------------------------------------------------------

def test_ci_listener_round_trip():
    note = {"object_kind": "note", "user": {"username": "pip"},
            "object_attributes": {"noteable_type": "MergeRequest", "note": f"/ferry plan --playbook {USERS}"},
            "merge_request": {"iid": 1, "state": "opened", "source_branch": "feature",
                              "source_project_id": 1, "target_project_id": 1}}

    class Client:
        def request(self, method, path, data):
            assert data["variables"]["FERRY_PLAYBOOK"] == USERS
            return {"id": 1}
    assert trigger_pipeline(Client(), "example", "token", parse_note_event(note, "ferry")) == 1
    for text in (f"/ferry apply --playbook {USERS}", "/ferry plan --playbook ../users.yml"):
        note["object_attributes"]["note"] = text
        assert parse_note_event(note, "ferry") is None


@pytest.mark.parametrize("source, expected", [(None, USERS), ("push", None), ("merge_request_event", None)])
def test_automatic_ci_plans_use_the_default_playbook(monkeypatch, source, expected):
    from ferry import cli
    from ferry.engine import Outcome

    class Fake:
        def plan(self, *args, **kwargs):
            assert kwargs["playbook"] == expected
            return Outcome(True, "plan")
    monkeypatch.setattr(cli, "build_engine", lambda args: Fake())
    monkeypatch.setattr(cli, "_mr_args", lambda args: (1, SHA, "operator"))
    monkeypatch.delenv("CI_PIPELINE_SOURCE", raising=False)
    if source:
        monkeypatch.setenv("CI_PIPELINE_SOURCE", source)
    monkeypatch.setenv("FERRY_PLAYBOOK", USERS)
    assert cli.main(["plan"]) == 0
