"""Named playbooks have independent signed plans and one aggregate inventory gate."""

import pytest

from fakes import FakeRunner, FakeVCS
from ferry import config, render
from ferry.engine import Engine
from ferry.locks import MemoryLocks, new_lock
from test_plan_limit import NOW, SHA, SHA2, plan_run
from test_service import states, clean_run, failed_run
from test_shared_plans import Side, kind  # noqa: F401


@pytest.fixture
def repo(repo):
    (repo / "users.yml").write_text("- name: Users\n  hosts: printers\n  roles: [unused]\n")
    (repo / "ferry.yaml").write_text(
        "playbooks:\n  - {name: site, path: site.yml}\n  - {name: users, path: users.yml}\n"
        + (repo / "ferry.yaml").read_text())
    return repo


@pytest.fixture
def env(repo):
    cfg = config.load(repo / "ferry.yaml")
    cfg.apply.min_approvals = 0
    vcs, locks = FakeVCS(), MemoryLocks()
    vcs.developers.add("operator")
    vcs.add_cr(1, SHA, author="author", files=["roles/chrony/tasks/main.yml", "roles/unused/tasks/main.yml"])

    def make(*runs):
        runner = FakeRunner(*runs)
        return Engine(cfg, repo, runner, vcs, locks, clock=lambda: NOW), runner
    return cfg, vcs, locks, make


def test_replan_keeps_sibling_and_apply_selects_exact_project(env):
    cfg, vcs, locks, make = env
    eng, runner = make(plan_run(), plan_run(), plan_run(), plan_run())
    assert eng.plan(1, SHA, "operator", playbook="site").ok
    site = eng.latest_plan(1, "homelab", "site")
    assert eng.plan(1, SHA, "operator", playbook="users").ok
    assert eng.plan(1, SHA, "operator", playbook="users").ok
    assert eng.latest_plan(1, "homelab", "site") == site
    assert eng.apply(1, SHA, "operator", playbook="users").ok
    assert [r.playbook for r in runner.requests] == ["site.yml", "users.yml", "users.yml", "users.yml"]
    assert not runner.requests[-1].check
    assert eng.project_gate(1, SHA, "homelab") == (False, ["site"])


def test_inventory_gate_requires_all_current_plans_and_applies(env):
    cfg, vcs, locks, make = env
    eng, _ = make(*[plan_run() for _ in range(6)])
    for name in ("site", "users"):
        assert eng.plan(1, SHA, "operator", playbook=name).ok
    assert eng.apply(1, SHA, "operator", playbook="site").ok
    assert eng.project_gate(1, SHA, "homelab") == (False, ["users"])
    assert eng.apply(1, SHA, "operator", playbook="users").ok
    assert eng.project_gate(1, SHA, "homelab") == (True, [])
    assert eng.plan(1, SHA, "operator", playbook="users").ok
    assert eng.project_gate(1, SHA, "homelab") == (False, ["users"])


def test_old_markers_without_identity_belong_to_default_only(env):
    cfg, vcs, locks, make = env
    eng, _ = make(plan_run())
    eng.plan(1, SHA, "operator", playbook="site")
    old = eng.latest_plan(1, "homelab", "site")
    old.pop("playbook")
    vcs.post_note(1, render.marker("plan", old))
    assert eng.latest_plan(1, "homelab", "site") == old
    assert eng.latest_plan(1, "homelab", "users") is None


def test_no_host_sibling_does_not_release_applied_inventory(env):
    cfg, vcs, locks, make = env
    vcs.files[1] = ["roles/unused/tasks/main.yml"]
    eng, _ = make(plan_run(), plan_run())
    eng.plan(1, SHA, "operator", playbook="users")
    assert eng.apply(1, SHA, "operator", playbook="users").ok
    assert eng.plan(1, SHA, "operator", playbook="site").extra["noop"]
    assert locks.get("homelab").holder == 1


def test_unplanned_project_refused_and_drift_uses_every_project(env):
    cfg, vcs, locks, make = env
    eng, runner = make(plan_run())
    out = eng.apply(1, SHA, "operator", playbook="users")
    assert not out.ok and not runner.requests
    assert "no ferry plan" in " ".join(out.reasons)
    eng.drift(SHA2, write_report=False)
    assert [r.playbook for r in runner.requests] == ["site.yml", "site.yml", "users.yml", "users.yml"]


@pytest.fixture
def side(kind, repo, tmp_path):  # noqa: F811
    return Side(kind, repo, tmp_path, runs=[clean_run() for _ in range(12)])


def record(side):
    posted = []
    side.svc.settings.commit_status = True
    side.svc.vcs.set_status = lambda sha, name, state, description, url=None: posted.append(
        {"context": name, "state": state, "description": description})
    return posted


def files(side, *names):
    from test_gitlab_service import MR as GL_MR
    from test_service import R
    if side.gitlab:
        side.w.gl.routes[("GET", f"{GL_MR}/diffs")] = [{"old_path": n, "new_path": n} for n in names]
    else:
        side.w.gh.routes[("GET", f"{R}/pulls/1/files")] = [{"filename": n} for n in names]


def approve(side):
    if side.gitlab:
        side.w.approved_by = [{"user": {"username": side.first}, "approved_at": "2026-11-20T12:05:00Z"}]
    else:
        side.approve()


def affected_both(side):
    files(side, "roles/chrony/tasks/main.yml", "roles/unused/tasks/main.yml")


def test_bare_plan_and_apply_every_affected_project_in_order(side):
    affected_both(side)
    posted = record(side)
    side.say("/ferry plan")
    assert side.one()["ok"]
    assert [r.playbook for r in side.runner.requests] == ["site.yml", "users.yml"]
    approve(side)
    side.say("/ferry apply")
    assert side.one()["ok"]
    assert [(r.playbook, r.check) for r in side.runner.requests] == [
        ("site.yml", True), ("users.yml", True), ("site.yml", False), ("users.yml", False)]
    assert states(posted, "ferry/apply: homelab")[-1][0] == "success"


def test_selected_apply_runs_one_and_gate_stays_closed(side):
    affected_both(side)
    posted = record(side)
    side.say("/ferry plan")
    assert side.one()["ok"]
    approve(side)
    side.say("/ferry apply -p users")
    assert side.one()["ok"]
    assert [r.playbook for r in side.runner.requests if not r.check] == ["users.yml"]
    assert states(posted, "ferry/apply: homelab")[-1][0] == "failure"
    side.say("/ferry apply --playbook site")
    assert side.one()["ok"]
    assert states(posted, "ferry/apply: homelab")[-1][0] == "success"


def test_missing_second_plan_refuses_entire_batch_before_credentials(side, monkeypatch):
    from ferry import service
    affected_both(side)
    side.say("/ferry plan -p site")
    assert side.one()["ok"]
    before = len(side.runner.requests)
    approve(side)
    monkeypatch.setattr(service, "job_credentials", lambda *a, **k: pytest.fail("no credentials on refusal"))
    side.say("/ferry apply")
    assert not side.one()["ok"]
    assert len(side.runner.requests) == before


def test_all_approval_gates_checked_before_any_apply(side, monkeypatch):
    from ferry import service
    affected_both(side)
    side.say("/ferry plan")
    assert side.one()["ok"]
    monkeypatch.setattr(service, "job_credentials", lambda *a, **k: pytest.fail("no credentials on refusal"))
    side.say("/ferry apply")
    assert not side.one()["ok"]
    assert all(r.check for r in side.runner.requests)


def test_failure_stops_before_next_project(side):
    affected_both(side)
    posted = record(side)
    side.say("/ferry plan")
    assert side.one()["ok"]
    approve(side)
    side.runner.queue = [failed_run(), clean_run()]
    side.say("/ferry apply")
    assert not side.one()["ok"]
    assert [r.playbook for r in side.runner.requests if not r.check] == ["site.yml"]
    assert states(posted, "ferry/apply: homelab")[-1][0] == "failure"


def test_sibling_noop_plan_keeps_lock_after_apply(side):
    files(side, "roles/unused/tasks/main.yml")
    side.say("/ferry plan -p users")
    assert side.one()["ok"]
    approve(side)
    side.say("/ferry apply -p users")
    assert side.one()["ok"]
    side.say("/ferry plan -p site")
    assert side.one()["ok"]
    assert side.w.locks.get("homelab").holder == 1


def test_named_projects_never_catch_up_using_the_default(side):
    side.svc.state.defer_put({"inventory": "homelab", "host": "example-host", "pr": 9,
                              "state": "merge", "sha": "a" * 40})
    before = side.svc.state.defer_rows()
    files(side, "roles/unused/tasks/main.yml")
    side.say("/ferry plan -p users")
    assert side.one()["ok"]
    approve(side)
    side.say("/ferry apply -p users")
    assert side.one()["ok"]
    assert side.svc.state.defer_rows() == before
    assert side.svc.state.applied_get("homelab") is None


@pytest.fixture
def manual_side(kind, repo, tmp_path):
    cfg = repo / "ferry.yaml"
    cfg.write_text(cfg.read_text().replace("name: users, path: users.yml", "name: users, path: users.yml, autoplan: false"))
    return Side(kind, repo, tmp_path, runs=[clean_run() for _ in range(10)])


def test_manual_project_is_named_and_never_silently_passes(manual_side):
    side = manual_side
    affected_both(side)
    posted = record(side)
    side.say("/ferry plan")
    assert side.one()["ok"]
    assert [r.playbook for r in side.runner.requests] == ["site.yml"]
    assert any("/ferry plan homelab -p users" in n["body"] for n in side.said)
    approve(side)
    side.say("/ferry apply -p site")
    assert side.one()["ok"]
    assert states(posted, "ferry/apply: homelab")[-1][0] == "failure"
    side.say("/ferry apply")
    result = side.one()
    assert result["ok"] and not result["complete"]
    side.say("/ferry plan -p users")
    assert side.one()["ok"]
    side.say("/ferry apply -p users")
    assert side.one()["ok"]
    assert states(posted, "ferry/apply: homelab")[-1][0] == "success"


def test_bare_apply_includes_current_planned_manual_in_yaml_order(manual_side):
    side = manual_side
    affected_both(side)
    posted = record(side)
    side.say("/ferry plan -p users")
    assert side.one()["ok"]
    side.say("/ferry plan")
    assert side.one()["ok"]
    approve(side)
    side.say("/ferry apply")
    result = side.one()
    assert result["ok"] and result["complete"]
    assert [r.playbook for r in side.runner.requests if not r.check] == ["site.yml", "users.yml"]
    assert states(posted, "ferry/apply: homelab")[-1][0] == "success"


@pytest.mark.parametrize("manual_plan", ["absent", "stale", "unsigned", "tampered"])
def test_bare_apply_omits_manual_without_trusted_head_plan(manual_side, manual_plan):
    side = manual_side
    affected_both(side)
    posted = record(side)
    if manual_plan != "absent":
        side.say("/ferry plan -p users")
        assert side.one()["ok"]
        for note in reversed(side.said):
            marker = render.trusted_marker(note["body"], side.svc.marker_key())
            if marker and marker[0] == "plan" and marker[1].get("playbook") == "users":
                data = {k: v for k, v in marker[1].items() if k != "mac"}
                if manual_plan == "stale":
                    data["sha"] = "f" * 40
                    note["body"] = render.marker("plan", data, side.svc.marker_key())
                elif manual_plan == "unsigned":
                    note["body"] = render.marker("plan", data)
                else:
                    note["body"] = render.marker("plan", data, b"wrong-key")
                break
        else:
            pytest.fail("manual plan marker missing")
    side.say("/ferry plan")
    assert side.one()["ok"]
    approve(side)
    before = len(side.said)
    side.say("/ferry apply")
    result = side.one()
    assert result["ok"] and not result["complete"]
    assert [r.playbook for r in side.runner.requests if not r.check] == ["site.yml"]
    assert any("/ferry plan homelab -p users" in note["body"] for note in side.said[before:])
    assert states(posted, "ferry/apply: homelab")[-1][0] == "failure"


def test_missing_automatic_plan_with_planned_manual_refuses_before_credentials(manual_side, monkeypatch):
    from ferry import service
    side = manual_side
    affected_both(side)
    side.say("/ferry plan -p users")
    assert side.one()["ok"]
    approve(side)
    monkeypatch.setattr(service, "job_credentials", lambda *a, **k: pytest.fail("no credentials on refusal"))
    side.say("/ferry apply")
    assert not side.one()["ok"]
    assert all(r.check for r in side.runner.requests)


@pytest.mark.parametrize("field,value,reason", [
    ("sha", "f" * 40, "not the MR head"),
    ("config", "obsolete", "config changed"),
    ("clean", False, "not clean"),
    ("at", 1, "old"),
    ("limit", "wrong-group", "scope differs"),
    ("tags", "-bad", "tags can't be read"),
])
def test_second_project_gates_refuse_before_any_credential_or_apply(side, monkeypatch, field, value, reason):
    from ferry import service
    affected_both(side)
    side.say("/ferry plan")
    assert side.one()["ok"]
    for note in reversed(side.said):
        marker = render.trusted_marker(note["body"], side.svc.marker_key())
        if marker and marker[0] == "plan" and marker[1].get("playbook") == "users":
            data = {k: v for k, v in marker[1].items() if k != "mac"}
            data[field] = value
            note["body"] = render.marker("plan", data, side.svc.marker_key())
            break
    else:
        pytest.fail("users signed plan missing")
    approve(side)
    monkeypatch.setattr(service, "job_credentials", lambda *a, **k: pytest.fail("no credentials on refusal"))
    side.say("/ferry apply")
    result = side.one()
    assert not result["ok"]
    assert all(r.check for r in side.runner.requests)
    assert any(reason in n["body"] for n in side.said)


def test_unlock_invalidates_every_project(side, monkeypatch):
    from ferry import service
    affected_both(side)
    side.say("/ferry plan")
    assert side.one()["ok"]
    approve(side)
    side.say("/ferry unlock")
    if not side.svc.jobs.empty():
        side.one()
    monkeypatch.setattr(service, "job_credentials", lambda *a, **k: pytest.fail("no credentials after unlock"))
    side.say("/ferry apply -p users")
    assert not side.one()["ok"]
    assert all(r.check for r in side.runner.requests)


def test_failed_retry_closes_previously_successful_gate(side):
    files(side, "roles/unused/tasks/main.yml")
    posted = record(side)
    side.say("/ferry plan -p users")
    assert side.one()["ok"]
    approve(side)
    side.say("/ferry apply -p users")
    assert side.one()["ok"]
    assert states(posted, "ferry/apply: homelab")[-1][0] == "success"
    side.runner.queue = [failed_run()]
    side.say("/ferry apply -p users")
    assert not side.one()["ok"]
    assert states(posted, "ferry/apply: homelab")[-1][0] == "failure"
    # A later sibling result must not forget that the latest retry failed.
    side.say("/ferry plan -p site")
    assert side.one()["ok"]
    assert states(posted, "ferry/apply: homelab")[-1][0] != "success"


def test_inventory_bound_project_refused_before_credentials(side, monkeypatch):
    from ferry import service
    monkeypatch.setattr(service, "job_credentials", lambda *a, **k: pytest.fail("no credentials for unknown project"))
    side.say("/ferry plan -p unknown")
    assert not side.one()["ok"]
    assert not side.runner.requests


def test_named_catchup_does_not_replay_legacy_pending_rows(side, monkeypatch):
    from ferry import service
    side.svc.state.defer_put({"inventory": "homelab", "host": "example-host", "pr": 1,
                              "state": "pending", "sha": side.w.sha, "next_check": 0})
    side.svc.state.applied_put("homelab", {"history": [{"sha": side.w.sha}]})
    monkeypatch.setattr(service, "job_credentials", lambda *a, **k: pytest.fail("no catch-up credentials"))
    result = side.svc._catchup_run("homelab")
    assert result["ok"] and "named projects" in result.get("skipped", "")
    assert not side.runner.requests and side.svc.state.defer_rows() == []


def test_bare_apply_reports_the_missing_project_name(side):
    affected_both(side)
    side.say("/ferry plan -p site")
    assert side.one()["ok"]
    approve(side)
    side.say("/ferry apply")
    assert not side.one()["ok"]
    assert any("no ferry plan" in n["body"] and "users" in n["body"] for n in side.said)


def test_inventory_lock_conflict_prevents_any_project_apply(side, monkeypatch):
    from ferry import service
    affected_both(side)
    side.say("/ferry plan")
    assert side.one()["ok"]
    approve(side)
    side.w.locks.release("homelab", 1)
    side.w.locks.try_acquire(new_lock("homelab", "run:other", side.w.sha, "operator"))
    monkeypatch.setattr(service, "job_credentials", lambda *a, **k: pytest.fail("no credentials with lock conflict"))
    side.say("/ferry apply")
    assert not side.one()["ok"]
    assert all(r.check for r in side.runner.requests)


def test_project_yaml_order_is_primary_across_inventories(kind, repo, tmp_path):
    cfg = repo / "ferry.yaml"
    text = cfg.read_text().replace("name: site, path: site.yml", "name: site, path: site.yml, inventory: homelab")
    text = text.replace("name: users, path: users.yml", "name: users, path: users.yml, inventory: edge")
    text = text.replace("  - {name: site, path: site.yml, inventory: homelab}\n  - {name: users, path: users.yml, inventory: edge}",
                        "  - {name: users, path: users.yml, inventory: edge}\n  - {name: site, path: site.yml, inventory: homelab}")
    text = text.replace("  - {name: homelab, path: inventories/homelab}",
                        "  - {name: homelab, path: inventories/homelab}\n  - {name: edge, path: inventories/edge}")
    cfg.write_text(text)
    directory = repo / "inventories/edge"
    directory.mkdir(parents=True)
    (directory / "hosts.yml").write_text("all: {children: {printers: {hosts: {example: {}}}}}\n")
    side = Side(kind, repo, tmp_path, runs=[clean_run() for _ in range(6)])
    affected_both(side)
    side.say("/ferry plan")
    assert side.one()["ok"]
    approve(side)
    side.say("/ferry apply")
    assert side.one()["ok"]
    assert [(r.playbook, r.inventory, r.check) for r in side.runner.requests] == [
        ("users.yml", "inventories/edge", True), ("site.yml", "inventories/homelab", True),
        ("users.yml", "inventories/edge", False), ("site.yml", "inventories/homelab", False)]


def test_wrong_inventory_binding_refused_without_credentials(kind, repo, tmp_path, monkeypatch):
    from ferry import service
    cfg = repo / "ferry.yaml"
    cfg.write_text(cfg.read_text().replace("name: users, path: users.yml", "name: users, path: users.yml, inventory: homelab")
                   .replace("  - {name: homelab, path: inventories/homelab}",
                            "  - {name: homelab, path: inventories/homelab}\n  - {name: edge, path: inventories/edge}"))
    side = Side(kind, repo, tmp_path)
    monkeypatch.setattr(service, "job_credentials", lambda *a, **k: pytest.fail("wrong inventory must not mint"))
    side.say("/ferry plan edge -p users")
    assert not side.one()["ok"]
    assert not side.runner.requests
    assert any("does not run on this inventory" in n["body"] for n in side.said)


def test_no_host_new_head_keeps_previously_applied_inventory_lock(side):
    files(side, "roles/unused/tasks/main.yml")
    side.say("/ferry plan -p users")
    assert side.one()["ok"]
    approve(side)
    side.say("/ferry apply -p users")
    assert side.one()["ok"]
    files(side, "README.md")
    side.force_push()
    assert side.one()["ok"]
    assert side.w.locks.get("homelab").holder == 1


def test_entire_batch_rechecked_after_credentials_before_first_apply(side, monkeypatch):
    from contextlib import contextmanager
    from ferry import service

    affected_both(side)
    side.say("/ferry plan")
    assert side.one()["ok"]
    approve(side)
    original = service.job_credentials

    @contextmanager
    def change_second_plan(*args, **kwargs):
        with original(*args, **kwargs) as creds:
            for note in reversed(side.said):
                marker = render.trusted_marker(note["body"], side.svc.marker_key())
                if marker and marker[0] == "plan" and marker[1].get("playbook") == "users":
                    data = {k: v for k, v in marker[1].items() if k != "mac"}
                    data["tags"] = "changed-selection"
                    note["body"] = render.marker("plan", data, side.svc.marker_key())
                    break
            yield creds

    monkeypatch.setattr(service, "job_credentials", change_second_plan)
    side.say("/ferry apply")
    assert not side.one()["ok"]
    assert all(r.check for r in side.runner.requests)


def test_replan_expected_binding_refuses_changed_selection(env):
    cfg, vcs, locks, make = env
    eng, runner = make(plan_run(), plan_run())
    eng.plan(1, SHA, "operator", playbook="users")
    expected = eng.latest_plan(1, "homelab", "users")
    eng.plan(1, SHA, "operator", playbook="users", tags="selected")
    before = len(runner.requests)
    refused = eng.apply(1, SHA, "operator", playbook="users", expected_plan=expected)
    assert not refused.ok and "latest plan changed" in " ".join(refused.reasons)
    assert len(runner.requests) == before


def test_old_apply_cannot_complete_new_plan_even_at_same_timestamp(env):
    cfg, vcs, locks, make = env
    vcs.files[1] = ["roles/unused/tasks/main.yml"]
    eng, _ = make(plan_run(), plan_run(), plan_run())
    eng.plan(1, SHA, "operator", playbook="users")
    eng.apply(1, SHA, "operator", playbook="users")
    old_apply = vcs.notes[1][-1].body
    eng.plan(1, SHA, "operator", playbook="users", tags="new-selection")
    vcs.post_note(1, old_apply)
    assert eng.project_gate(1, SHA, "homelab") == (False, ["users"])


def test_interrupted_retry_keeps_gate_closed_after_sibling_refresh(side, monkeypatch):
    files(side, "roles/unused/tasks/main.yml")
    posted = record(side)
    side.say("/ferry plan -p users")
    assert side.one()["ok"]
    approve(side)
    side.say("/ferry apply -p users")
    assert side.one()["ok"]
    assert states(posted, "ferry/apply: homelab")[-1][0] == "success"
    original = side.runner.run

    def interrupted(request):
        if not request.check:
            raise RuntimeError("executor connection closed")
        return original(request)

    monkeypatch.setattr(side.runner, "run", interrupted)
    side.say("/ferry apply -p users")
    assert not side.one()["ok"]
    side.say("/ferry plan -p site")
    assert side.one()["ok"]
    assert states(posted, "ferry/apply: homelab")[-1][0] != "success"
    starts = [render.trusted_marker(n["body"], side.svc.marker_key()) for n in side.said]
    assert any(marker and marker[0] == "apply_start" for marker in starts)
    assert side.w.locks.get("homelab").holder == 1


def test_bare_apply_skips_current_unchanged_projects_without_credentials(kind, repo, tmp_path, monkeypatch):
    from ferry import service
    from fakes import ev_result, ev_stats, stats

    cfg = repo / "ferry.yaml"
    cfg.write_text(cfg.read_text() + "  auto_pass_unchanged: true\n")
    unchanged_run = ([ev_result("example-host", "No changes", "ok"),
                      ev_stats(**{"example-host": stats()})], 0)
    side = Side(kind, repo, tmp_path, runs=[unchanged_run, unchanged_run])
    affected_both(side)
    posted = record(side)
    side.say("/ferry plan")
    assert side.one()["ok"]
    assert states(posted, "ferry/apply: homelab")[-1][0] == "success"
    monkeypatch.setattr(service, "job_credentials", lambda *a, **k: pytest.fail("unchanged batch needs no credentials"))
    side.say("/ferry apply")
    assert side.one()["ok"]
    assert all(request.check for request in side.runner.requests)


def test_apply_start_survives_restart_ack_recovery(side, monkeypatch):
    files(side, "roles/unused/tasks/main.yml")
    posted = record(side)
    side.say("/ferry plan -p users")
    assert side.one()["ok"]
    approve(side)
    side.say("/ferry apply -p users")
    assert side.one()["ok"]
    original = side.runner.run

    def process_exit(request):
        if not request.check:
            raise SystemExit("simulated process termination")
        return original(request)

    monkeypatch.setattr(side.runner, "run", process_exit)
    side.say("/ferry apply -p users")
    with pytest.raises(SystemExit, match="simulated process termination"):
        side.one()
    assert side.svc.state.unfinished_jobs()
    side.svc.recover_acks()
    assert not side.svc.state.unfinished_jobs()
    side.say("/ferry plan -p site")
    assert side.one()["ok"]
    assert states(posted, "ferry/apply: homelab")[-1][0] != "success"


@pytest.mark.parametrize('when', ['plan', 'apply'])
def test_named_deferred_hosts_close_gate_and_require_new_plan(side, when):
    from test_defer import guard
    from fakes import ev_stats, stats
    files(side, 'roles/unused/tasks/main.yml')
    # FakeRunner accepts raw events, so retain the guard's input rather than its parsed result.
    events = (guard('busy-host', {'reasons': ['busy']}) +
              [ev_stats(**{'busy-host': stats(), 'active-host': stats()})], 2)
    side.runner.queue = [events if when == 'plan' else clean_run(),
                         events if when == 'apply' else clean_run()]
    posted = record(side)
    side.say('/ferry plan -p users')
    assert side.one()['ok']
    approve(side)
    side.say('/ferry apply -p users')
    result = side.one()
    assert result['ok'], result
    assert not result['complete']
    assert states(posted, 'ferry/apply: homelab')[-1][0] != 'success'
    body = '\n'.join(n['body'] for n in side.said)
    assert 'busy-host' in body and 'before merg' in body.lower()
    assert ('new plan' if when == 'plan' else "apply it again once they're free") in body.lower()


@pytest.mark.parametrize('history', ['none', 'sibling', 'apply', 'apply_start'])
def test_ci_no_host_plan_releases_only_unused_inventory_lock(env, history, monkeypatch):
    from ferry import cli
    cfg, vcs, locks, make = env
    eng, _ = make(*[plan_run() for _ in range(4)])
    assert eng.plan(1, SHA, 'operator', playbook='users').ok
    if history == 'sibling':
        assert eng.plan(1, SHA, 'operator', playbook='site').ok
    elif history == 'apply':
        assert eng.apply(1, SHA, 'operator', playbook='users').ok
    elif history == 'apply_start':
        vcs.post_note(1, render.marker('apply_start', {'inventory': 'homelab', 'playbook': 'users'}))
    vcs.files[1] = ['README.md']
    monkeypatch.setattr(cli, 'build_engine', lambda args: eng)
    monkeypatch.setattr(cli, '_mr_args', lambda args: (1, SHA, 'operator'))
    assert cli.main(['plan', '-p', 'users']) == 0
    assert (locks.get('homelab') is None) == (history == 'none')


def test_push_dropping_project_never_greens_old_head(side, monkeypatch):
    affected_both(side)
    posted = record(side)
    side.say('/ferry plan')
    assert side.one()['ok']
    approve(side)
    posted.clear()
    run = side.runner.run
    def moved(req):
        result = run(req)
        if not req.check:
            files(side, 'README.md')
            side.w.sha = 'd' * 40
        return result
    monkeypatch.setattr(side.runner, 'run', moved)
    side.say('/ferry apply')
    side.one()
    assert not any(state == 'success' for state, _ in states(posted, 'ferry/apply: homelab'))


def test_unused_role_omission_explains_why_no_project_runs(side):
    files(side, 'roles/unreferenced/tasks/main.yml')
    side.say('/ferry plan')
    assert side.one()['ok']
    assert not side.runner.requests
    body = '\n'.join(n['body'] for n in side.said)
    assert 'unreferenced' in body and 'not used' in body


def test_failed_apply_visibly_names_not_run_projects(side):
    affected_both(side)
    side.say('/ferry plan')
    assert side.one()['ok']
    approve(side)
    side.runner.queue = [failed_run(), clean_run()]
    before = len(side.said)
    side.say('/ferry apply')
    assert not side.one()['ok']
    assert any('users' in n['body'] and 'not run' in n['body'] for n in side.said[before:])


def test_selected_clean_plan_does_not_green_failed_sibling(side):
    affected_both(side)
    posted = record(side)
    side.runner.queue = [failed_run(), clean_run(), clean_run(), clean_run()]
    side.say('/ferry plan')
    assert not side.one()['ok']
    side.say('/ferry plan -p users')
    assert side.one()['ok']
    assert states(posted, 'ferry/plan: homelab')[-1][0] != 'success'
    side.say('/ferry plan -p site')
    assert side.one()['ok']
    assert states(posted, 'ferry/plan: homelab')[-1][0] == 'success'


def test_project_added_only_on_change_is_named_but_never_run(side):
    import yaml
    path = side.repo / 'ferry.yaml'
    cfg = yaml.safe_load(path.read_text())
    cfg['playbooks'].append({'name': 'new-project', 'path': 'new.yml'})
    path.write_text(yaml.safe_dump(cfg))
    (side.repo / 'new.yml').write_text('- hosts: all\n')
    from test_service import git
    git(side.repo, 'add', 'ferry.yaml', 'new.yml')
    files(side, 'ferry.yaml', 'new.yml')
    side.force_push()
    assert side.one()['ok']
    assert all(r.playbook != 'new.yml' for r in side.runner.requests)
    body = '\n'.join(n['body'] for n in side.said)
    assert 'new-project' in body and 'not planned' in body and 'default branch' in body


def test_0182_single_playbook_plan_still_applies(tmp_path):
    (tmp_path / 'site.yml').write_text('- hosts: all\n  tasks: [{debug: {msg: example}}]\n')
    cfg = config.Config()
    vcs, locks = FakeVCS(), MemoryLocks()
    vcs.developers.update({'operator', 'reviewer'})
    vcs.add_cr(1, SHA, author='author', files=['site.yml'])
    vcs.approvals[1] = ['reviewer']
    eng = Engine(cfg, tmp_path, FakeRunner(plan_run(), plan_run()), vcs, locks, clock=lambda: NOW)
    assert eng.plan(1, SHA, 'operator').ok
    plan = eng.latest_plan(1, 'default')
    # Exact digest produced by 0.18.2's Config().digest(), not this version's implementation.
    plan['config'] = '383648bf3eede255'
    vcs.post_note(1, render.marker('plan', plan))
    assert eng.apply(1, SHA, 'operator').ok


def test_first_named_configuration_is_reported_without_trusting_it(kind, repo, tmp_path):
    import yaml
    from test_service import git
    path = repo / 'ferry.yaml'
    cfg = yaml.safe_load(path.read_text())
    cfg.pop('playbooks')
    cfg['playbook'] = 'site.yml'
    path.write_text(yaml.safe_dump(cfg))
    side = Side(kind, repo, tmp_path, runs=[clean_run() for _ in range(4)])
    cfg.pop('playbook')
    cfg['playbooks'] = [{'name': 'new-project', 'path': 'users.yml'}]
    path.write_text(yaml.safe_dump(cfg))
    git(repo, 'add', 'ferry.yaml')
    files(side, 'ferry.yaml')
    side.force_push()
    assert side.one()['ok']
    assert all(r.playbook == 'site.yml' for r in side.runner.requests)
    assert any('new-project' in n['body'] and 'not planned' in n['body'] for n in side.said)
