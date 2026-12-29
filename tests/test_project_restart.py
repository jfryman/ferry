"""Named projects keep their individual results and aggregate gates across a restart."""

import pytest

from test_plan_playbook import affected_both, repo  # noqa: F401
from test_restart import Killed, Restartable, kind  # noqa: F401
from test_service import NOW, clean_run

from ferry import config, render
from ferry.engine import Engine


@pytest.fixture
def side(kind, repo, tmp_path):  # noqa: F811
    side = Restartable(kind, repo, tmp_path, runs=[clean_run() for _ in range(12)])
    affected_both(side)
    return side


def results(side, action, job):
    """Only signed final results, not apply_start or acknowledgements."""
    found = []
    for note in side.said:
        marker = render.trusted_marker(note["body"], side.svc.marker_key())
        if marker and marker[0] == action and marker[1].get("job") == job:
            found.append((note, marker[1]))
    return found


def gate(side):
    main, _ = side.svc.workspace.main(side.svc.settings.default_branch)
    engine = Engine(config.load(main / "ferry.yaml"), side.repo, side.runner,
                    side.svc.vcs, side.w.locks, marker_key=side.svc.marker_key(),
                    clock=side.svc.clock, config_from_default_branch=True)
    return engine.project_gate(1, side.w.sha, "homelab")


def apply_status(side):
    return side.statuses("ferry/apply: homelab")[-1]


def assert_closed(side, project):
    done, missing = gate(side)
    assert not done and any(project in name for name in missing)
    state, description = apply_status(side)
    assert state in ("pending", "failed" if side.gitlab else "failure")
    assert project in description


def killed_after_result(side, monkeypatch, action, project):
    """Die after the code host accepted this project's signed final result."""
    post = side.svc._post_result

    def posted(job, pr, body):
        result = post(job, pr, body)
        marker = render.trusted_marker(body, side.svc.marker_key())
        if marker and marker[0] == action and marker[1].get("playbook") == project:
            raise Killed
        return result

    with monkeypatch.context() as m:
        m.setattr(side.svc, "_post_result", posted)
        with pytest.raises(Killed):
            side.one()


def test_first_project_result_does_not_finish_two_project_apply(side, monkeypatch):
    side.planned()
    side.say("/ferry apply")
    killed_after_result(side, monkeypatch, "apply", "site")
    before = side.bodies()
    requests = list(side.runner.requests)
    side.restart()

    assert side.runner.requests == requests  # recovery never executes Ansible
    assert_closed(side, "users")
    [(note, marker)] = results(side, "apply", 2)
    assert marker["playbook"] == "site" and "end" not in marker
    assert note["body"] in before and note["body"] in side.bodies()
    assert side.rows == ["ok", "error"]
    recovery = "\n".join(body for body in side.bodies() if body not in before)
    assert "users" in recovery and "may have stopped part-way" in recovery
    assert "any other inventory" not in recovery  # the missing result shares homelab
    after = side.bodies()
    side.restart()
    assert side.bodies() == after and side.runner.requests == requests


@pytest.mark.parametrize("batch_present", [True, False])
def test_both_project_results_finish_apply_without_rerunning(side, monkeypatch, batch_present):
    side.planned()
    side.say("/ferry apply")
    side.killed_before_the_row_closes(monkeypatch)
    if not batch_present:
        remove_batch(side, 2)
    before, requests = side.bodies(), list(side.runner.requests)
    side.restart()

    assert side.bodies() == before and side.runner.requests == requests
    assert side.rows == ["ok", "ok"]
    assert gate(side) == (True, []) and apply_status(side)[0] == "success"
    markers = [m for _, m in results(side, "apply", 2)]
    assert [m["playbook"] for m in markers] == ["site", "users"]
    assert "end" not in markers[0] and markers[1]["end"] == "ok"
    side.restart()
    assert side.bodies() == before and side.runner.requests == requests


def test_retry_killed_during_second_project_invalidates_its_older_success(side, monkeypatch):
    side.planned()
    side.say("/ferry apply")
    assert side.one()["ok"] and gate(side) == (True, [])
    side.say("/ferry apply")
    run = side.runner.run

    def second_dies(request):
        result = run(request)  # it ran, but its final result never reached the change
        if request.playbook == "users.yml":
            raise Killed
        return result

    with monkeypatch.context() as m:
        m.setattr(side.runner, "run", second_dies)
        with pytest.raises(Killed):
            side.one()
    before, requests = side.bodies(), list(side.runner.requests)
    assert [r.playbook for r in requests if not r.check] == [
        "site.yml", "users.yml", "site.yml", "users.yml"]
    side.restart()

    assert side.runner.requests == requests
    assert_closed(side, "users")
    assert side.rows == ["ok", "ok", "error"]
    assert [m["playbook"] for _, m in results(side, "apply", 3)] == ["site"]
    recovery = "\n".join(body for body in side.bodies() if body not in before)
    assert "users" in recovery and "may have stopped part-way" in recovery


def test_half_finished_plan_keeps_first_project_but_not_inventory_success(side, monkeypatch):
    side.say("/ferry plan")
    killed_after_result(side, monkeypatch, "plan", "site")
    before, requests = side.bodies(), list(side.runner.requests)
    side.restart()

    assert side.runner.requests == requests and [r.playbook for r in requests] == ["site.yml"]
    assert_closed(side, "users")
    [(note, marker)] = results(side, "plan", 1)
    assert marker["playbook"] == "site" and "end" not in marker
    assert note["body"] in before and note["body"] in side.bodies()
    assert side.rows == ["error"]
    assert side.statuses("ferry/plan: homelab/site")[-1][0] == "success"
    state, description = side.statuses("ferry/plan: homelab")[-1]
    assert state != "success" and "users" in description
    recovery = "\n".join(body for body in side.bodies() if body not in before)
    assert "users" in recovery


def test_recovery_does_not_overwrite_newer_sibling_result(side, monkeypatch):
    side.planned()
    side.say("/ferry apply -p site")
    side.killed_before_the_row_closes(monkeypatch)
    side.restart(recover=False)  # leave that site's row unfinished while a newer sibling runs
    side.svc.clock = lambda: NOW + 30
    side.say("/ferry apply -p users")
    assert side.one()["ok"] and gate(side) == (True, [])
    before, requests, statuses = side.bodies(), list(side.runner.requests), list(side.posted)
    assert apply_status(side)[0] == "success"
    side.svc.recover_acks()

    assert side.posted == statuses
    assert side.bodies() == before and side.runner.requests == requests
    assert side.rows == ["ok", "ok", "ok"]
    assert gate(side) == (True, []) and apply_status(side)[0] == "success"


def test_unsaved_project_result_keeps_aggregate_gate_closed_after_restart(side, monkeypatch):
    side.planned()
    side.say("/ferry apply")
    side.killed_before_the_row_closes(monkeypatch)
    signed = [(note, render.trusted_marker(note["body"], side.svc.marker_key()))
              for note in side.said]
    [(note, (_, marker))] = [(note, found) for note, found in signed
                            if found and found[0] == "apply" and found[1].get("playbook") == "users"]
    # Model the persisted signed result of a save failure. [] still means saving failed;
    # it says no individual hosts are missing, not that the result is safe to merge.
    marker = {k: v for k, v in marker.items() if k != "mac"}
    marker.update(job=2, unsaved=[], end="error")
    body = note["body"].rsplit("\n", 1)[0]
    note["body"] = body + "\n" + render.marker("apply", marker, side.svc.marker_key())
    before, requests = side.bodies(), list(side.runner.requests)
    side.restart()

    assert side.bodies() == before and side.runner.requests == requests
    assert_closed(side, "users")
    assert side.rows == ["ok", "error"]
    assert [m["playbook"] for _, m in results(side, "apply", 2)] == ["site", "users"]
    after = side.bodies()
    side.restart()
    assert side.bodies() == after and apply_status(side)[0] != "success"


@pytest.mark.parametrize("batch_present", [True, False])
def test_retry_killed_between_projects_does_not_reuse_old_sibling_success(side, monkeypatch, batch_present):
    side.planned()
    side.say('/ferry apply')
    assert side.one()['ok'] and gate(side) == (True, [])
    side.say('/ferry apply')
    killed_after_result(side, monkeypatch, 'apply', 'site')
    if not batch_present:
        remove_batch(side, 3)
    before, requests = side.bodies(), list(side.runner.requests)
    side.restart()
    assert side.runner.requests == requests
    assert_closed(side, 'users')
    assert side.rows == ['ok', 'ok', 'error']
    assert 'users' in '\n'.join(body for body in side.bodies() if body not in before)


def test_kill_in_first_project_names_both_projects_without_results(side, monkeypatch):
    side.planned()
    side.say('/ferry apply')
    with monkeypatch.context() as context:
        context.setattr(side.runner, 'run', lambda request: (_ for _ in ()).throw(Killed()))
        with pytest.raises(Killed):
            side.one()
    before, requests = side.bodies(), list(side.runner.requests)
    side.restart()
    assert side.runner.requests == requests
    assert_closed(side, 'site')
    recovery = '\n'.join(body for body in side.bodies() if body not in before)
    assert 'homelab/site' in recovery and 'homelab/users' in recovery
    assert side.rows == ['ok', 'error']


def remove_batch(side, job):
    side.said[:] = [note for note in side.said
                   if not ((found := render.trusted_marker(note['body'], side.svc.marker_key()))
                           and found[0] == 'project_batch' and found[1].get('job') == job)]


def test_result_fallback_recovers_every_selected_inventory(kind, repo, tmp_path, monkeypatch):
    import shutil
    import yaml
    shutil.copytree(repo / 'inventories/homelab', repo / 'inventories/prod')
    path = repo / 'ferry.yaml'
    data = yaml.safe_load(path.read_text())
    data['inventories'].append({'name': 'prod', 'path': 'inventories/prod'})
    path.write_text(yaml.safe_dump(data, sort_keys=False))
    side = Restartable(kind, repo, tmp_path, runs=[clean_run() for _ in range(20)])
    affected_both(side)
    side.planned()
    side.say('/ferry apply')
    killed_after_result(side, monkeypatch, 'apply', 'site')
    remove_batch(side, 2)
    requests = list(side.runner.requests)
    side.restart()
    assert side.runner.requests == requests
    assert_closed(side, 'users')
    state, description = side.statuses('ferry/apply: prod')[-1]
    assert state in ('failure', 'failed') and description != 'running'
    assert 'site' in description or 'users' in description
    assert side.rows == ['ok', 'error']
