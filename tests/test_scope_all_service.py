"""The all-host contract is enforced before change checkout and credentials on both backends."""

import pytest

from fakes import covered, ev_play, ev_result, ev_stats, stats
from test_defer import guard
from test_plan_playbook import approve, files
from test_service import clean_run
from test_shared_plans import Side, kind  # noqa: F401


@pytest.fixture
def side(kind, repo, tmp_path):
    path = repo / "ferry.yaml"
    path.write_text("playbooks:\n  - {name: db_primary, path: site.yml, scope: all}\n"
                    "  - {name: accounts, path: accounts.yml}\n" + path.read_text())
    (repo / "accounts.yml").write_text("- hosts: printers\n  roles: [unused]\n")
    return Side(kind, repo, tmp_path, runs=[covered(clean_run()) for _ in range(6)])


@pytest.mark.parametrize("selection", ["", " -p db_primary"])
def test_limit_refused_before_checkout_or_credentials(side, monkeypatch, selection):
    from ferry import service
    files(side, "roles/chrony/tasks/main.yml")
    monkeypatch.setattr(side.svc.workspace, "pull_request", lambda *a, **k: pytest.fail("no change checkout"))
    monkeypatch.setattr(service, "job_credentials", lambda *a, **k: pytest.fail("no credentials"))
    side.say("/ferry plan --limit one" + selection)
    out = side.one()
    assert not out["ok"] and "scope: all" in str(out)
    body = "\n".join(note["body"] for note in side.said)
    assert "Project `db_primary` uses `scope: all`" in body
    assert "Plan it without a limit: `/ferry plan -p db_primary`" in body
    assert "To limit a different project, name it explicitly: `/ferry plan -p NAME --limit PATTERN`" in body
    assert not side.runner.requests


def test_normal_sibling_limit_is_not_refused_by_all_scope(side):
    files(side, "roles/unused/tasks/main.yml")
    from fakes import resolve_run
    side.runner.queue = [resolve_run(["ntp-1"], ["ntp-1"]), clean_run()]
    side.say("/ferry plan -p accounts --limit ntp-1")
    assert side.one()["ok"]
    assert side.runner.requests[-1].playbook == "accounts.yml"


@pytest.mark.parametrize("words", ["--tags replica", "--skip-tags primary"])
def test_a_task_filter_never_turns_a_status_green(side, words):
    """--tags and --skip-tags can leave out whole hosts, so neither status may let the change merge."""
    from test_plan_playbook import record, states
    files(side, "roles/chrony/tasks/main.yml")
    posted = record(side)

    def last(name):
        return states(posted, name)[-1][0]
    side.say(f"/ferry plan -p db_primary {words}")
    assert side.one()["ok"]
    assert any("can leave out whole hosts" in note["body"] for note in side.said)
    assert last("ferry/plan: homelab") == "failure" and last("ferry/apply: homelab") != "success"
    approve(side)
    side.say("/ferry apply -p db_primary")
    assert side.one()["ok"]  # it ran, and it doesn't finish the project
    assert last("ferry/apply: homelab") != "success"
    side.say("/ferry plan -p db_primary")
    assert side.one()["ok"] and last("ferry/plan: homelab") == "success"
    side.say("/ferry apply -p db_primary")
    assert side.one()["ok"] and last("ferry/apply: homelab") == "success"


@pytest.mark.parametrize("play, why", [
    ({"skip_tags": ["primary"]}, "ansible.cfg or the environment"),  # a filter nobody typed
    (None, "can't tell which hosts")])                                # no proof at all
def test_a_plan_that_doesnt_prove_all_hosts_never_turns_a_status_green(side, play, why):
    from test_plan_playbook import record, states
    files(side, "roles/chrony/tasks/main.yml")
    posted = record(side)
    lines, rc = clean_run()
    side.runner.queue = [([ev_play("ntp-1", **play), *lines] if play else lines, rc) for _ in range(2)]
    side.say("/ferry plan -p db_primary")
    assert side.one()["ok"]
    assert any(why in note["body"] for note in side.said)
    assert states(posted, "ferry/plan: homelab")[-1][0] == "failure"
    approve(side)
    side.say("/ferry apply -p db_primary")
    assert side.one()["ok"]
    assert states(posted, "ferry/apply: homelab")[-1][0] == "failure"


def test_a_bare_apply_doesnt_call_a_filtered_plan_nothing_to_apply(side):
    """A tag that matches nothing leaves a plan without hosts. The gate stays closed, and nothing says "done"."""
    files(side, "roles/chrony/tasks/main.yml")
    side.runner.queue = [([ev_play("ntp-1", tags=["typo"]), ev_stats()], 0) for _ in range(2)]
    side.say("/ferry plan --tags typo")
    assert side.one()["ok"]
    approve(side)
    side.say("/ferry apply")
    out = side.one()
    assert "nothing to apply" not in str(out) and not out["complete"]
    assert [request.check for request in side.runner.requests] == [True, False]


def test_a_bare_apply_runs_a_project_whose_plan_has_no_results(side):
    """The play has a host, but it ended early in check mode. That isn't "nothing to apply"."""
    from test_plan_playbook import record, states
    files(side, "roles/chrony/tasks/main.yml")
    posted = record(side)
    side.runner.queue = [([ev_play("ntp-1"), ev_stats()], 0), covered(clean_run())]
    side.say("/ferry plan")
    assert side.one()["ok"]
    assert states(posted, "ferry/apply: homelab")[-1][0] != "success"
    approve(side)
    side.say("/ferry apply")
    assert side.one()["ok"]
    assert [request.check for request in side.runner.requests] == [True, False]
    assert states(posted, "ferry/apply: homelab")[-1][0] == "success"


def test_deferred_plan_refuses_entire_apply_before_credentials(side, monkeypatch):
    from ferry import service
    files(side, "roles/chrony/tasks/main.yml")
    events = guard("busy-host", {"reasons": ["busy"]}) + [
        ev_result("ready-host", "Update", "changed"),
        ev_stats(**{"busy-host": stats(), "ready-host": stats(changed=1)})]
    side.runner.queue = [(events, 2)]
    side.say("/ferry plan -p db_primary")
    assert side.one()["ok"]
    approve(side)
    monkeypatch.setattr(service, "job_credentials", lambda *a, **k: pytest.fail("no apply credentials"))
    side.say("/ferry apply -p db_primary")
    out = side.one()
    assert not out["ok"] and "no deferred hosts" in str(out)
    assert len(side.runner.requests) == 1


def test_scope_resolution_follows_policy_before_credentials(side, monkeypatch):
    from ferry import service
    from ferry.engine import Engine
    files(side, "inventories/homelab/host_vars/ntp-1.yml")
    monkeypatch.setattr(Engine, "policy_check", lambda self: ["blocked by policy"])
    monkeypatch.setattr(Engine, "project_reach", lambda *a, **k: pytest.fail("no resolver before policy"))
    monkeypatch.setattr(service, "job_credentials", lambda *a, **k: pytest.fail("no credentials"))
    side.say("/ferry plan -p db_primary")
    assert not side.one()["ok"] and not side.runner.requests


def test_scope_all_never_replays_single_host_catchup(side, monkeypatch):
    from ferry import service
    side.svc.state.defer_put({"inventory": "homelab", "host": "example-host", "pr": 1,
                              "state": "pending", "sha": side.w.sha, "next_check": 0})
    side.svc.state.applied_put("homelab", {"history": [{"sha": side.w.sha}]})
    monkeypatch.setattr(service, "job_credentials", lambda *a, **k: pytest.fail("no catch-up credentials"))
    result = side.svc._catchup_run("homelab")
    assert result["ok"] and "named projects" in result.get("skipped", "")
    assert not side.runner.requests and side.svc.state.defer_rows() == []


def test_apply_time_defer_still_closes_inventory_gate(side):
    files(side, "roles/chrony/tasks/main.yml")
    events = guard("busy-host", {"reasons": ["busy"]}) + [
        ev_result("ready-host", "Update", "changed"),
        ev_stats(**{"busy-host": stats(), "ready-host": stats(changed=1)})]
    side.runner.queue = [clean_run(), (events, 2)]
    side.say("/ferry plan -p db_primary")
    assert side.one()["ok"]
    approve(side)
    side.say("/ferry apply -p db_primary")
    result = side.one()
    assert result["ok"] and not result["complete"]
    assert side.runner.requests[-1].limit is None


@pytest.mark.parametrize("all_scope", [False, True])
def test_unrelated_host_still_requires_manual_named_nohost_plan(kind, repo, tmp_path, all_scope):
    from fakes import resolve_run
    from test_plan_playbook import record
    from test_service import states
    path = repo / "ferry.yaml"
    scope = ", scope: all" if all_scope else ""
    path.write_text(f"playbooks: [{{name: db, path: db.yml, autoplan: false{scope}}}]\n" + path.read_text())
    (repo / "db.yml").write_text("- hosts: db\n  gather_facts: false\n  roles: [unused]\n")
    (repo / "inventories/homelab/hosts.yml").write_text(
        "all: {children: {db: {hosts: {db-1: {}}}, web: {hosts: {ntp-1: {}}}}}\n")
    side = Side(kind, repo, tmp_path, runs=[([ev_stats()], 0)])
    files(side, "inventories/homelab/host_vars/ntp-1.yml")
    posted = record(side)
    side.say("/ferry plan")
    side.one()
    assert not side.runner.requests
    assert any("manual playbooks affected" in note["body"] and "/ferry plan homelab -p db" in note["body"]
               for note in side.said)
    assert states(posted, "ferry/apply: homelab")[-1][0] == "pending"
    side.runner.queue = ([resolve_run(["db-1"], ["db-1"]), resolve_run(["ntp-1"], ["ntp-1"])]
                         if all_scope else [([ev_stats()], 0)])
    side.say("/ferry plan -p db")
    assert side.one()["ok"]
    assert states(posted, "ferry/apply: homelab")[-1][0] == "success"
    body = "\n".join(note["body"] for note in side.said)
    assert ("Nothing to plan: no host" if all_scope else "0/0 hosts change") in body
    if all_scope:
        assert all(request.playbook.endswith("resolve_limit.yml") for request in side.runner.requests)
    else:
        assert len(side.runner.requests) == 1
