"""A cut-off apply of one named project: what the inventory block says and does for its siblings."""
import pytest

from test_plan_playbook import affected_both, repo  # noqa: F401
from test_restart import Killed, Restartable, kind  # noqa: F401
from fakes import ev_result, ev_stats, stats

from ferry import render


def reaches(*hosts):
    return ([ev_result(host, "Write a file", "changed") for host in hosts]
            + [ev_stats(**{host: stats(ok=1, changed=1) for host in hosts})], 0)


@pytest.fixture
def side(kind, repo, tmp_path):  # noqa: F811
    """Two projects on one inventory; `site` reaches ntp-1, `users` reaches login-1."""
    side = Restartable(kind, repo, tmp_path, runs=[reaches("ntp-1"), reaches("login-1")])
    affected_both(side)
    side.planned()
    side.runner.queue = []
    return side


def cut_off(side):
    side.runner.queue = [([], -9)]  # killed before it reported a single host


@pytest.mark.parametrize("project, host, other", [("site", "ntp-1", "login-1"), ("users", "login-1", "ntp-1")])
def test_block_names_the_hosts_of_the_project_that_was_cut_off(side, project, host, other):
    cut_off(side)
    side.say(f"/ferry apply -p {project}")
    assert not side.one()["ok"]
    [block] = side.svc.state.blocks()
    assert block["inventory"] == "homelab" and block["playbook"] == project
    assert block["hosts"] == [host]
    refusal = side.svc.inventory_blocks.refusal("homelab")
    assert host in refusal and other not in refusal


def test_block_closes_the_inventory_for_every_project(side):
    cut_off(side)
    side.say("/ferry apply")
    assert not side.one()["ok"]
    assert [r.playbook for r in side.runner.requests if not r.check] == ["site.yml"]  # users didn't start
    requests = list(side.runner.requests)
    for command in ("/ferry apply -p users", "/ferry apply -p site", "/ferry apply"):
        side.say(command)
        assert not side.one()["ok"]
    assert side.runner.requests == requests
    # The release doesn't bring the old plans back, not even of the project that never started.
    [block] = side.svc.state.blocks()
    side.svc.inventory_blocks.release(block, "person", "looked at the hosts")
    side.say("/ferry apply -p users")
    assert not side.one()["ok"]
    assert side.runner.requests == requests and side.svc.state.blocks() == []
    assert "predates a cut-off apply" in "\n".join(side.bodies()[-3:])


def test_a_start_that_cannot_be_posted_leaves_no_block(side, monkeypatch):
    post = side.svc.vcs.post_note

    def refuses(number, body):
        marker = render.trusted_marker(body, side.svc.marker_key())
        if marker and marker[0] == "apply_start":
            raise ConnectionError("code host away")
        return post(number, body)

    requests = list(side.runner.requests)
    with monkeypatch.context() as m:
        m.setattr(side.svc.vcs, "post_note", refuses)
        side.say("/ferry apply -p users")
        assert not side.one()["ok"]
    assert side.runner.requests == requests
    assert side.svc.state.blocks() == [] and side.svc.state.safety_rows("running") == []


def test_kill_during_a_project_names_the_block_not_another_apply(side, monkeypatch):
    side.say("/ferry apply")
    run = side.runner.run

    def second_dies(request):
        if request.playbook == "users.yml":
            raise Killed
        return run(request)

    with monkeypatch.context() as m:
        m.setattr(side.runner, "run", second_dies)
        with pytest.raises(Killed):
            side.one()
    before = side.bodies()
    side.restart()
    [block] = side.svc.state.blocks()
    assert block["playbook"] == "users" and block["hosts"] == ["login-1"]
    told = "\n".join(body for body in side.bodies() if body not in before)
    assert f"/ferry release homelab {block['code']} REASON" in told
    assert "Plan and apply those projects again" not in told


def test_late_result_of_a_project_queues_no_catch_up(side):
    """Catch-up runs one playbook per inventory, so a named project's deferred hosts stay out of it."""
    side.svc.inventory_blocks._merge_deferred(
        dict(inventory="homelab", pr=1, sha=side.w.sha, started=0),
        {"playbook": "users", "ok": True, "deferred": {"login-1": {"reasons": ["busy"]}}})
    assert side.svc.state.defer_rows("homelab") == []
    assert not (side.svc.state.applied_get("homelab") or {}).get("history")


def killed_in_users(side, monkeypatch):
    run = side.runner.run

    def second_dies(request):
        if request.playbook == "users.yml":
            raise Killed
        return run(request)

    side.say("/ferry apply")
    with monkeypatch.context() as m:
        m.setattr(side.runner, "run", second_dies)
        with pytest.raises(Killed):
            side.one()


def late_result(side, block):
    """What a copy that lost its lease signs: this run only, without the batch it belonged to."""
    marker = dict(run_id=block["run_id"], job=block["job"], inventory="homelab", sha=side.w.sha, playbook=block["playbook"],
                  at=side.svc.clock() + 1, ok=True, ended=True, user="fixture")
    side.svc.vcs.post_note(1, render.marker("apply", marker, side.svc.marker_key()))


@pytest.mark.parametrize("selected", ["/ferry apply -p users", "/ferry apply"])
def test_late_result_of_one_project_never_turns_the_inventory_green(side, monkeypatch, selected):
    if selected == "/ferry apply":
        killed_in_users(side, monkeypatch)
    else:  # `site` was never applied
        side.say(selected)
        side.killed_at(monkeypatch, side.runner, "run")
    side.restart()
    [block] = side.svc.state.blocks()
    late_result(side, block)
    side.svc.inventory_blocks.reconcile()
    assert side.svc.state.blocks() == [] and side.svc.state.safety_rows("late_status")
    side.svc._recover_late_statuses()
    assert side.svc.state.safety_rows("late_status") == []
    state, description = side.statuses("ferry/apply: homelab")[-1]
    assert state != "success" and "not applied" in description


@pytest.mark.parametrize("killed_in", ["site", "users"])
def test_batch_statuses_are_retried_before_the_job_closes(side, monkeypatch, killed_in):
    if killed_in == "users":
        killed_in_users(side, monkeypatch)
    else:  # no project has a result: only the batch itself can end the status
        side.say("/ferry apply")
        side.killed_at(monkeypatch, side.runner, "run")
    side.restart(recover=False)

    def refused(*args, **kwargs):
        error = OSError("status outage")
        error.status = 502
        raise error

    with monkeypatch.context() as outage:
        outage.setattr(side.svc.vcs, "set_status", refused)
        side.svc.recover_acks()
    assert side.svc.state.unfinished_jobs() and side.svc._unread
    side.svc.recover_acks(only=side.svc._unread)
    assert not side.svc.state.unfinished_jobs()
    state, description = side.statuses("ferry/apply: homelab")[-1]
    assert state not in ("running", "success") and killed_in in description


def test_status_shows_each_project_while_it_runs(side):
    """One job goes from project to project: "applying users" isn't a step back from the state after `site`."""
    seen = []
    run = side.runner.run

    def watched(request):
        seen.append(side.statuses("ferry/apply: homelab")[-1])
        return run(request)

    side.runner.run = watched
    side.say("/ferry apply")
    assert side.one()["ok"]
    assert [description for _, description in seen] == ["running", "applying users"]
    assert side.statuses("ferry/apply: homelab")[-1][0] == "success"
