"""Named multi-inventory results remain compatible with the real job-page consumer."""

import pytest

from test_job_page import Watched, kind  # noqa: F401
from test_plan_playbook import affected_both, repo  # noqa: F401
from test_review3 import two_inventories
from test_service import clean_run, failed_run
from test_project_restart import killed_after_result, results


@pytest.fixture
def watched_projects(kind, repo, tmp_path):  # noqa: F811
    two_inventories(repo)
    w = Watched(kind, repo, tmp_path, runs=[clean_run() for _ in range(4)])
    affected_both(w)
    try:
        yield w
    finally:
        w.close()


@pytest.mark.parametrize("action", ["plan", "apply"])
def test_named_inventory_results_finish_the_job_page(watched_projects, action):
    w = watched_projects
    if action == "apply":
        w.planned()
    w.say(f"/ferry {action}")
    pid = w.link()
    result = w.one()

    assert result["ok"] and result["result"] == "ok"
    assert set(result["inventories"]) == {"homelab", "edge"}
    for inventory, project in (("homelab", "site"), ("edge", "users")):
        outcome = result["inventories"][inventory]
        assert outcome["ok"]
        assert isinstance(outcome.get("reasons"), list)
        assert set(outcome["playbooks"]) == {project}
    assert [(request.playbook, request.inventory) for request in w.runner.requests
            if request.check == (action == "plan")] == [
        ("site.yml", "inventories/homelab"), ("users.yml", "inventories/edge")]

    # Read the actual HTTP overview, not just its in-memory lifecycle state.
    text = w.text(pid)
    assert "✅ Done" in text
    assert "Nothing to plan" not in text and "Nothing to apply" not in text
    status, body = w.page(pid)
    assert status == 200
    for item in w.svc.live.job(pid).state["invs"]:
        assert item["state"] == "record" and item["run"]
        assert f'/audit/runs/{item["run"]}' in body
    assert f"ferry {action}: 2 inventories" in text
    assert "Inventories" in text and "homelab" in text and "edge" in text
    assert "Finishing" not in text
    assert w.ended(pid)


def test_named_apply_failure_keeps_failure_and_not_run_reasons(watched_projects):
    w = watched_projects
    w.planned()
    w.runner.queue = [failed_run(), clean_run()]
    w.say("/ferry apply")
    pid = w.link()
    result = w.one()

    assert not result["ok"] and result["result"] == "failed"
    assert set(result["inventories"]) == {"homelab", "edge"}
    for inventory, project in (("homelab", "site"), ("edge", "users")):
        outcome = result["inventories"][inventory]
        assert not outcome["ok"]
        assert isinstance(outcome.get("reasons"), list)
        assert outcome["reasons"] == [
            f"{project}: {reason}" for reason in outcome["playbooks"][project]["reasons"]]
    # An Ansible failure may have no textual reasons; the list must still exist.
    assert result["inventories"]["edge"]["reasons"] == ["users: not run after earlier failure"]
    assert [(request.playbook, request.inventory) for request in w.runner.requests
            if not request.check] == [("site.yml", "inventories/homelab")]

    text = w.text(pid)
    assert "❌ Failed" in text and "ferry apply: 2 inventories" in text
    assert "homelab" in text and "edge" in text
    assert "users: not run after earlier failure" in text
    assert "Finishing" not in text
    assert w.ended(pid)


@pytest.mark.parametrize("recover", [False, True])
def test_failed_sibling_remains_the_job_page_record(kind, repo, tmp_path, monkeypatch, recover):
    w = Watched(kind, repo, tmp_path, runs=[failed_run(), clean_run()])
    affected_both(w)
    try:
        w.say("/ferry plan")
        pid = w.link()
        if recover:
            killed_after_result(w, monkeypatch, "plan", "users")
            requests = list(w.runner.requests)
            w.restart()
            assert w.runner.requests == requests  # recovery never executes either sibling again
        else:
            result = w.one()
            assert not result["ok"] and result["result"] == "failed"
        assert [(r.playbook, r.inventory) for r in w.runner.requests] == [
            ("site.yml", "inventories/homelab"), ("users.yml", "inventories/homelab")]
        markers = [meta for _, meta in results(w, "plan", 1)]
        assert [meta["playbook"] for meta in markers] == ["site", "users"]
        assert not markers[0]["clean"] and markers[1]["clean"]
        failed_id, clean_id = [meta["audit"]["id"] for meta in markers]

        # Read the actual HTTP target: a failed batch must not show its clean sibling's record.
        status, _, response = w.get(f"/runs/job/{pid}")
        body = response.read().decode()
        assert status == 200
        assert f'data-run="{failed_id}"' in body
        assert f'data-run="{clean_id}"' not in body
        assert "failed" in w.seen(body).lower()
        assert w.rows == ["failed"] and w.ended(pid)
    finally:
        w.close()


@pytest.mark.parametrize("last", [False, True])
def test_named_restart_page_keeps_the_project_result_and_ending(watched_projects, monkeypatch, last):
    w = watched_projects
    w.planned()
    w.say("/ferry apply")
    pid = w.link()
    killed_after_result(w, monkeypatch, "apply", "users" if last else "site")
    requests = list(w.runner.requests)
    w.restart()
    assert w.runner.requests == requests
    assert w.rows == ["ok", "ok" if last else "error"]
    text = w.text(pid)
    assert "Finishing" not in text and "ending was lost" not in text
    assert "comment below says how the job ended" not in text
    assert w.ended(pid)
    if last:
        assert "✅ Done" in text
    else:
        assert "edge" in text and "users" in text
        assert "may have stopped part-way" in text
        assert "Plan and apply those projects again" in text
