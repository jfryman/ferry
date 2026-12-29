"""Deferred project work survives narrowed reruns and pushes on both code hosts."""

import pytest

from fakes import ev_result, ev_stats, resolve_run, stats
from ferry import config
from ferry.engine import Engine
from test_defer import guard
from test_plan_playbook import approve, files, record, repo  # noqa: F401 - named-project fixture
from test_service import failed_run, states
from test_shared_plans import Side, kind  # noqa: F401 - both-backend fixture

HOSTS = ["active-host", "busy-host"]
OWED = "users: hosts were skipped: plan and apply it without --limit or --tags"


def changed(hosts=HOSTS):
    return ([ev_result(h, "Update users", "changed", role="unused") for h in hosts]
            + [ev_stats(**{h: stats(changed=1) for h in hosts})], 0)


def deferred():
    return (guard("busy-host", {"reasons": ["busy"]})
            + [ev_result("active-host", "Update users", "changed", role="unused"),
               ev_stats(**{"busy-host": stats(), "active-host": stats(changed=1)})], 2)


@pytest.fixture
def side(kind, repo, tmp_path):  # noqa: F811
    # Side adds an untrusted config change to the feature branch. Keep the main config.
    cfg = config.load(repo / "ferry.yaml")
    side = Side(kind, repo, tmp_path)
    side.gate_engine = Engine(cfg, repo, side.runner, side.svc.vcs, side.w.locks,
                              clock=side.svc.clock, marker_key=side.svc.marker_key())
    side.posted = record(side)
    files(side, "roles/unused/tasks/main.yml")
    return side


def run(side, command, *runs):
    side.runner.queue = list(runs)
    assert side.say(f"/ferry {command}")[0] == 202
    result = side.one()
    assert result["ok"], result
    assert not side.runner.queue, "the command did not consume the expected fake runs"
    return result


def gate(side, inventory="homelab"):
    return side.gate_engine.project_gate(1, side.w.sha, inventory)


def assert_owed(side):
    assert gate(side) == (False, [OWED])
    assert states(side.posted, "ferry/apply: homelab")[-1][0] != "success"


def incur(side, when="plan"):
    run(side, "plan -p users", deferred() if when == "plan" else changed())
    approve(side)
    result = run(side, "apply -p users", changed(["active-host"]) if when == "plan" else deferred())
    assert not result["complete"]
    assert_owed(side)


def selected_plan(side, selection):
    runs = [changed(["active-host"])]
    if selection == "--limit active-host":
        runs.insert(0, resolve_run(["active-host"], HOSTS))
    run(side, f"plan -p users {selection}", *runs)
    plan = side.gate_engine.latest_plan(1, "homelab", "users")
    if selection.startswith("--limit"):
        assert plan["user_limit"] == "active-host"
    elif selection.startswith("--skip-tags"):
        assert plan["skip_tags"] == "guard"
    else:
        assert plan["tags"] == "users"


@pytest.mark.parametrize("when", ["plan", "apply"])
@pytest.mark.parametrize("selection", ["--limit active-host", "--tags users", "--skip-tags guard"])
def test_narrowed_plan_and_successful_apply_do_not_pay_deferred_work(side, when, selection):
    incur(side, when)
    selected_plan(side, selection)
    assert_owed(side)
    result = run(side, "apply -p users", changed(["active-host"]))
    assert not result["complete"]
    assert_owed(side)


@pytest.mark.parametrize("selection", ["--limit active-host", "--tags users", "--skip-tags guard"])
def test_narrowed_plan_after_push_cannot_erase_older_head_deferred_work(side, selection):
    incur(side)
    old_sha = side.w.sha
    side.runner.queue = [changed()]
    side.force_push()
    assert side.w.sha != old_sha
    # Neither the push nor its automatic full plan is a successful full apply.
    assert gate(side) == (False, [OWED])
    assert side.one()["ok"]
    assert not side.runner.queue
    assert_owed(side)
    selected_plan(side, selection)
    approve(side)
    result = run(side, "apply -p users", changed(["active-host"]))
    assert not result["complete"]
    assert_owed(side)


@pytest.mark.parametrize("when", ["plan", "apply"])
def test_full_non_deferred_plan_and_apply_pay_deferred_work(side, when):
    incur(side, when)
    run(side, "plan -p users", changed())
    plan = side.gate_engine.latest_plan(1, "homelab", "users")
    # A scope-derived limit is NOT an explicit user selection.
    assert plan["limit"] == "printers" and "user_limit" not in plan
    assert_owed(side)
    result = run(side, "apply -p users", changed())
    assert result["complete"]
    assert gate(side) == (True, [])
    assert states(side.posted, "ferry/apply: homelab")[-1][0] == "success"


def test_full_retry_pays_apply_time_deferral_without_a_new_plan(side):
    incur(side, "apply")
    result = run(side, "apply -p users", changed())
    assert result["complete"]
    assert gate(side) == (True, [])
    assert states(side.posted, "ferry/apply: homelab")[-1][0] == "success"


def test_retry_of_plan_deferred_hosts_still_skips_them(side):
    incur(side, "plan")
    result = run(side, "apply -p users", changed(["active-host"]))
    assert not result["complete"]
    assert "!busy-host" in side.runner.requests[-1].limit
    assert_owed(side)


def test_push_dropping_project_keeps_it_owed_after_sibling_success(side):
    incur(side)
    files(side, "roles/chrony/tasks/main.yml")
    side.runner.queue = [changed()]
    side.force_push()
    assert gate(side) == (False, ["site", OWED])
    assert side.one()["ok"]
    approve(side)
    result = run(side, "apply -p site", changed())
    assert not result["complete"]
    assert_owed(side)


def test_sibling_noop_plan_does_not_pay_an_unaffected_owed_project(side):
    incur(side)
    files(side, "README.md")
    run(side, "plan -p site")
    assert_owed(side)


def test_full_no_host_plan_pays_deferred_work_under_existing_noop_rules(side):
    incur(side)
    files(side, "README.md")
    before = len(side.runner.requests)
    run(side, "plan -p users")
    plan = side.gate_engine.latest_plan(1, "homelab", "users")
    assert plan["noop"] and "deferred" not in plan
    assert len(side.runner.requests) == before
    assert gate(side) == (True, [])
    assert states(side.posted, "ferry/apply: homelab")[-1][0] == "success"


@pytest.mark.parametrize("selection", ["--limit active-host", "--tags users", "--skip-tags guard"])
def test_narrowed_no_host_plan_does_not_pay_deferred_work(side, selection):
    incur(side)
    files(side, "README.md")
    run(side, f"plan -p users {selection}")
    assert_owed(side)


def test_failed_full_apply_does_not_pay_deferred_work(side):
    incur(side)
    run(side, "plan -p users", changed())
    side.runner.queue = [failed_run()]
    side.say("/ferry apply -p users")
    assert not side.one()["ok"]
    assert_owed(side)


def test_later_deferral_reopens_previously_paid_work_in_note_order(side):
    incur(side, "apply")
    run(side, "apply -p users", changed())
    assert gate(side) == (True, [])
    result = run(side, "apply -p users", deferred())
    assert not result["complete"]
    assert_owed(side)
    selected_plan(side, "--limit active-host")
    run(side, "apply -p users", changed(["active-host"]))
    assert_owed(side)


def test_explicit_limit_without_prior_deferral_keeps_existing_success_behavior(side):
    selected_plan(side, "--limit active-host")
    approve(side)
    result = run(side, "apply -p users", changed(["active-host"]))
    assert result["complete"]
    assert gate(side) == (True, [])
    assert states(side.posted, "ferry/apply: homelab")[-1][0] == "success"


def test_deferred_obligation_is_isolated_by_inventory(kind, repo, tmp_path):
    cfg_file = repo / "ferry.yaml"
    cfg_file.write_text(cfg_file.read_text().replace(
        "  - {name: homelab, path: inventories/homelab}",
        "  - {name: homelab, path: inventories/homelab}\n"
        "  - {name: edge, path: inventories/edge}"))
    edge = repo / "inventories/edge"
    edge.mkdir(parents=True)
    (edge / "hosts.yml").write_text("all: {children: {printers: {hosts: {active-host: {}, busy-host: {}}}}}\n")
    cfg = config.load(cfg_file)
    side = Side(kind, repo, tmp_path)
    side.gate_engine = Engine(cfg, repo, side.runner, side.svc.vcs, side.w.locks,
                              clock=side.svc.clock, marker_key=side.svc.marker_key())
    side.posted = record(side)
    files(side, "roles/unused/tasks/main.yml")
    run(side, "plan homelab -p users", deferred())
    approve(side)
    run(side, "apply homelab -p users", changed(["active-host"]))
    assert gate(side) == (False, [OWED])
    run(side, "plan edge -p users", changed())
    run(side, "apply edge -p users", changed())
    assert gate(side, "edge") == (True, [])
    assert gate(side) == (False, [OWED])
    assert states(side.posted, "ferry/apply: edge")[-1][0] == "success"
    assert states(side.posted, "ferry/apply: homelab")[-1][0] != "success"


@pytest.mark.parametrize('selector', ['user_limit', 'tags', 'skip_tags'])
def test_narrowed_apply_deferral_comment_requires_a_new_full_plan(selector):
    from ferry import render
    from ferry.sanitize import Redactor
    from ferry.results import HostResult, RunResult
    result = RunResult(rc=2, hosts={'busy-host': HostResult('busy-host', deferred={'reasons': ['busy']})})
    meta = {'playbook': 'users', 'deferred': result.deferred, selector: 'selected'}
    body = render.apply_comment('homelab', 'a' * 40, result, meta, Redactor(environ={}), 65536)
    assert 'make a new plan' in body
    assert "apply it again once they're free" not in body
