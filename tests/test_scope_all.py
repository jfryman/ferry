"""All-host projects retain changed-file expectations and cannot apply a narrowed plan."""

import json

import pytest

from fakes import FakeRunner, FakeVCS, covered, ev_play, ev_result, ev_stats, stats
from ferry import config, render
from ferry.engine import Engine
from ferry.results import parse_events
from ferry.locks import MemoryLocks
from ferry.runner import AnsibleRunner
from test_plan_limit import NOW, SHA, plan_run
from test_defer import guard
from test_project_reach import context_import_project  # noqa: F401 - shared regression fixture


@pytest.fixture
def env(repo):
    path = repo / "ferry.yaml"
    path.write_text("playbooks: [{name: site, path: site.yml, scope: all}]\n" + path.read_text())
    cfg = config.load(path)
    cfg.apply.min_approvals = 0
    vcs, locks = FakeVCS(), MemoryLocks()
    vcs.developers.add("operator")
    vcs.add_cr(1, SHA, author="author", files=["roles/chrony/tasks/main.yml"])

    def make(*runs):
        runner = FakeRunner(*runs)
        return Engine(cfg, repo, runner, vcs, locks, clock=lambda: NOW), runner
    return cfg, vcs, locks, make


@pytest.mark.parametrize("value", ["changed", "ALL", "", None, True, 1, [], {}])
def test_unknown_scope_is_config_error(tmp_path, value):
    path = tmp_path / "ferry.yaml"
    path.write_text(json.dumps({"playbooks": [{"name": "db", "path": "db.yml", "scope": value}]}))
    with pytest.raises(ValueError, match="scope must be all"):
        config.load(path)


def test_absent_scope_preserves_old_named_digest_and_enabled_changes_it(tmp_path):
    path = tmp_path / "ferry.yaml"
    text = ("playbooks:\n- {name: site, path: site.yml}\n- {name: users, path: users.yml, autoplan: false}\n"
            "inventories: [{name: lab, path: inv}]\n")
    path.write_text(text)
    assert config.load(path).digest() == "f37ec52d591a5d7f"  # what 0.23.0 says of this file: open plans stay valid
    path.write_text(text.replace("site.yml}", "site.yml, scope: all}"))
    assert config.load(path).digest() != "f37ec52d591a5d7f"


def test_all_hosts_plan_apply_and_expectation_stays_changed_roles(env):
    cfg, vcs, _, make = env
    eng, runner = make(plan_run(), plan_run())
    result = eng.plan(1, SHA, "operator")
    assert result.ok and runner.requests[0].limit is None
    assert result.extra["limit"] is None and result.extra["scope_mode"] == "all"
    assert "scope: all" in result.note_body
    expect = eng._expect_of(vcs.crs[1], eng.scope_for(vcs.files[1]))
    assert expect["roles"] == ["chrony"] and not expect.get("hosts") and not expect.get("groups")
    assert eng.apply(1, SHA, "operator").ok
    assert runner.requests[-1].limit is None and not runner.requests[-1].check


def test_limit_refused_before_runner(env):
    *_, make = env
    eng, runner = make()
    out = eng.plan(1, SHA, "operator", limit="one")
    assert not out.ok and "scope: all" in str(out.reasons) and not runner.requests


def test_tags_remain_allowed_and_reused_at_apply(env):
    *_, make = env
    eng, runner = make(plan_run(), plan_run())
    assert eng.plan(1, SHA, "operator", tags="replica").ok
    assert eng.apply(1, SHA, "operator").ok
    assert [(r.tags, r.limit) for r in runner.requests] == [("replica", None), ("replica", None)]


def test_any_deferred_host_refuses_apply_and_plan_gate(env):
    cfg, vcs, _, make = env
    deferred = (guard("one", {"reasons": ["busy"]}) + [ev_result("two", "Update", "changed"),
                 ev_stats(one=stats(), two=stats(changed=1))], 2)
    eng, runner = make(deferred)
    out = eng.plan(1, SHA, "operator")
    assert out.ok and out.extra["deferred"] and "apply_limit" not in out.extra
    assert eng.project_plan_gate(1, SHA, "homelab") == (False, ["site"])
    refused = eng.apply(1, SHA, "operator")
    assert not refused.ok and "no deferred hosts" in str(refused.reasons)
    assert len(runner.requests) == 1


@pytest.mark.parametrize("field,value", [("user_limit", "one"), ("run_limit", "one"),
                                        ("apply_limit", "all,!one"), ("limit", "one"),
                                        ("scope_mode", None)])
def test_narrow_or_legacy_record_cannot_apply(env, field, value):
    cfg, vcs, _, make = env
    eng, runner = make(covered(plan_run()))
    assert eng.plan(1, SHA, "operator").ok
    marker = dict(eng.latest_plan(1, "homelab"))
    marker[field] = value
    marker["counts"] = {"hosts": 0, "changed_tasks": 0, "failed_tasks": 0}
    vcs.post_note(1, render.marker("plan", marker))
    assert eng.project_gate(1, SHA, "homelab") == (False, ["site"])
    assert eng.project_plan_gate(1, SHA, "homelab") == (False, ["site"])
    assert not eng.apply(1, SHA, "operator").ok
    assert len(runner.requests) == 1


def test_plan_before_enabling_setting_is_invalidated(env):
    cfg, vcs, _, make = env
    cfg.playbooks[0].scope = None
    eng, runner = make(plan_run())
    assert eng.plan(1, SHA, "operator").ok
    cfg.playbooks[0].scope = "all"
    out = eng.apply(1, SHA, "operator")
    assert not out.ok and "effective config changed" in str(out.reasons)
    assert len(runner.requests) == 1


def test_unused_role_stays_noop_without_runner(env):
    cfg, vcs, _, make = env
    vcs.files[1] = ["roles/unused/tasks/main.yml"]
    eng, runner = make()
    assert eng.plan(1, SHA, "operator").extra["noop"]
    assert not runner.requests


def test_real_two_play_fact_dependency_and_unrelated_host(tmp_path):
    (tmp_path / "ferry.yaml").write_text(
        "playbooks: [{name: database, path: db.yml, scope: all}]\n"
        "inventories: [{name: default, path: inventory.yml}]\napply: {min_approvals: 0}\n")
    (tmp_path / "inventory.yml").write_text(
        "all:\n  children:\n    primary: {hosts: {db-1: {ansible_connection: local}}}\n"
        "    replica: {hosts: {replica-1: {ansible_connection: local}}}\n"
        "    web: {hosts: {web-1: {ansible_connection: local}}}\n")
    (tmp_path / "db.yml").write_text(
        "- hosts: primary\n  connection: local\n  gather_facts: false\n  roles: [primary]\n"
        "- hosts: replica\n  connection: local\n  gather_facts: false\n  roles: [replica]\n")
    for role, task in (
        ("primary", "- name: Set primary capacity\n  ansible.builtin.set_fact: {capacity: 42}\n  tags: [always]\n"),
        ("replica", "- name: Verify primary fact\n  ansible.builtin.assert:\n    that: hostvars['db-1'].capacity == 42\n  tags: [replica]\n"),
    ):
        path = tmp_path / f"roles/{role}/tasks/main.yml"
        path.parent.mkdir(parents=True)
        path.write_text(task)
    for host in ("replica-1", "web-1"):
        path = tmp_path / f"host_vars/{host}.yml"
        path.parent.mkdir(exist_ok=True)
        path.write_text("setting: example\n")
    cfg = config.load(tmp_path / "ferry.yaml")
    vcs = FakeVCS()
    vcs.developers.add("operator")
    vcs.add_cr(1, SHA, author="author", files=["roles/replica/tasks/main.yml"])
    eng = Engine(cfg, tmp_path, AnsibleRunner(tmp_path, "BUSY", echo=lambda line: None), vcs, MemoryLocks())
    out = eng.plan(1, SHA, "operator", tags="replica")
    assert out.ok and set(out.run.hosts) == {"db-1", "replica-1"}
    assert eng.apply(1, SHA, "operator").ok
    vcs.files[1] = ["host_vars/replica-1.yml"]
    out = eng.plan(1, SHA, "operator")
    assert out.ok and set(out.run.hosts) == {"db-1", "replica-1"}
    expect = eng._expect_of(vcs.crs[1], eng.scope_for(vcs.files[1]))
    assert expect["hosts"] == ["replica-1"]
    vcs.files[1] = ["host_vars/web-1.yml"]
    out = eng.plan(1, SHA, "operator")
    assert out.ok and out.extra["noop"] and out.run is None
    assert eng.project_gate(1, SHA, "default") == (True, [])
    out = eng.apply(1, SHA, "operator")
    assert out.ok and "the plan found that the change reaches no host of this project" in out.note_body
    vcs.files[1] = ["host_vars/replica-1.yml"]
    assert not eng.apply(1, SHA, "operator").ok


@pytest.fixture
def two_plays(tmp_path):
    """Real Ansible, two hosts. Only the replica's task has a tag, and the change is to the primary."""
    (tmp_path / "ferry.yaml").write_text(
        "playbooks: [{name: database, path: db.yml, scope: all}]\n"
        "inventories: [{name: default, path: inventory.yml}]\napply: {min_approvals: 0, auto_pass_unchanged: true}\n")
    (tmp_path / "inventory.yml").write_text(
        "all: {vars: {ansible_connection: local}, children: {primary: {hosts: {db-1: }}, replica: {hosts: {replica-1: }}}}\n")
    (tmp_path / "db.yml").write_text(
        "- hosts: primary\n  gather_facts: false\n  roles: [primary]\n"
        "- hosts: replica\n  gather_facts: false\n  tasks:\n    - ansible.builtin.debug: {msg: replica}\n      tags: [replica]\n")
    (tmp_path / "roles/primary/tasks").mkdir(parents=True)
    (tmp_path / "roles/primary/tasks/main.yml").write_text(
        "- ansible.builtin.debug: {msg: primary}\n  changed_when: true\n  tags: [primary]\n")
    vcs = FakeVCS()
    vcs.developers.add("operator")
    vcs.add_cr(1, SHA, author="author", files=["roles/primary/tasks/main.yml"])
    return vcs, Engine(config.load(tmp_path / "ferry.yaml"), tmp_path,
                       AnsibleRunner(tmp_path, "BUSY", echo=lambda line: None), vcs, MemoryLocks())


@pytest.mark.parametrize("selection, hosts", [
    ({"tags": "replica"}, {"replica-1"}),       # the changed host isn't in it, and nothing changes
    ({"skip_tags": "primary"}, {"replica-1"}),
    ({"skip_tags": "replica"}, {"db-1"}),       # the changed host is, the other one isn't
    ({"tags": "all"}, {"db-1", "replica-1"}),   # every host this time, but the plan doesn't prove it
    ({"tags": "nothing-has-this"}, set()),      # no host at all looks like "nothing to apply"
])
def test_a_plan_with_a_task_filter_never_opens_a_gate(two_plays, selection, hosts):
    vcs, eng = two_plays
    why = "database: planned with a task filter: plan and apply it without --tags or --skip-tags"
    out = eng.plan(1, SHA, "operator", **selection)
    assert out.ok and set(out.run.hosts) == hosts
    assert eng.project_plan_gate(1, SHA, "default") == (False, ["database"])
    assert eng.project_gate(1, SHA, "default") == (False, [why])
    eng.apply(1, SHA, "operator")  # allowed, and it doesn't finish the project
    assert eng.project_gate(1, SHA, "default") == (False, [why])
    # Without a filter, both hosts are planned and applied, and only that opens the gates.
    out = eng.plan(1, SHA, "operator")
    assert out.ok and set(out.run.hosts) == {"db-1", "replica-1"}
    assert eng.project_plan_gate(1, SHA, "default") == (True, [])
    assert not eng.project_gate(1, SHA, "default")[0]
    assert eng.apply(1, SHA, "operator").ok
    assert eng.project_gate(1, SHA, "default") == (True, [])


CONFIGURED = "database: planned with a task filter from ansible.cfg or the environment ([tags] run or skip)"
OTHER_HOSTS = "database: the apply didn't cover the same hosts as its plan: plan and apply again"
UNKNOWN = "database: ferry can't tell which hosts the plan covered: plan again"


@pytest.mark.parametrize("where", ["ansible.cfg", "environment"])
@pytest.mark.parametrize("key, tag, hosts", [
    ("run", "replica", {"replica-1"}), ("skip", "primary", {"replica-1"}), ("run", "nothing-has-this", set())])
def test_a_filter_from_ansibles_own_settings_never_opens_a_gate(two_plays, monkeypatch, where, key, tag, hosts):
    """Nobody typed --tags here, so only Ansible knows of the filter."""
    vcs, eng = two_plays
    settings = eng.repo / "ansible.cfg"
    if where == "environment":
        monkeypatch.setenv({"run": "ANSIBLE_RUN_TAGS", "skip": "ANSIBLE_SKIP_TAGS"}[key], tag)
    else:
        settings.write_text(f"[tags]\n{key} = {tag}\n")
    out = eng.plan(1, SHA, "operator")
    assert out.ok and set(out.run.hosts) == hosts and "ansible.cfg or the environment" in out.note_body
    assert eng.project_plan_gate(1, SHA, "default") == (False, ["database"])
    assert eng.project_gate(1, SHA, "default") == (False, [CONFIGURED])
    eng.apply(1, SHA, "operator")
    assert eng.project_gate(1, SHA, "default") == (False, [CONFIGURED])
    monkeypatch.delenv("ANSIBLE_RUN_TAGS", raising=False)
    monkeypatch.delenv("ANSIBLE_SKIP_TAGS", raising=False)
    settings.unlink(missing_ok=True)
    assert eng.plan(1, SHA, "operator").ok and eng.project_plan_gate(1, SHA, "default") == (True, [])
    assert eng.apply(1, SHA, "operator").ok and eng.project_gate(1, SHA, "default") == (True, [])


def test_a_filter_that_appears_between_plan_and_apply_keeps_the_gate_closed(two_plays, monkeypatch):
    vcs, eng = two_plays
    assert eng.plan(1, SHA, "operator").ok
    monkeypatch.setenv("ANSIBLE_SKIP_TAGS", "primary")
    assert eng.apply(1, SHA, "operator").ok
    assert eng.project_gate(1, SHA, "default") == (False, [OTHER_HOSTS])


@pytest.mark.parametrize("replica", ["{}", "{hosts: {replica-2: }}"])  # one host less; as many, but another one
def test_an_apply_on_other_hosts_than_its_plan_doesnt_open_the_gate(two_plays, replica):
    """An inventory from a script or plugin can answer differently at the apply. Nothing fails then."""
    vcs, eng = two_plays
    inventory = eng.repo / "inventory.yml"
    whole = inventory.read_text()
    assert eng.plan(1, SHA, "operator").ok
    inventory.write_text(whole.replace("{hosts: {replica-1: }}", replica))
    out = eng.apply(1, SHA, "operator")
    assert out.ok and "replica-1" not in out.run.hosts
    assert eng.project_gate(1, SHA, "default") == (False, [OTHER_HOSTS])
    inventory.write_text(whole)
    assert eng.plan(1, SHA, "operator").ok and eng.apply(1, SHA, "operator").ok
    assert eng.project_gate(1, SHA, "default") == (True, [])


@pytest.mark.parametrize("ends_early", ["primary", "primary:replica"])
def test_a_play_that_ends_early_in_check_mode_is_no_proof_of_nothing_to_apply(two_plays, ends_early):
    """Its hosts have no result in the plan, or none has. The apply does reach them, so it has to run."""
    vcs, eng = two_plays
    playbook = eng.repo / "db.yml"
    playbook.write_text(
        f"- hosts: {ends_early}\n  gather_facts: false\n  tasks:\n"
        "    - ansible.builtin.meta: end_play\n      when: ansible_check_mode\n"
        "    - ansible.builtin.debug: {msg: work}\n      changed_when: true\n"
        + ("- hosts: replica\n  gather_facts: false\n  tasks: [{ansible.builtin.debug: {msg: replica}}]\n"
           if ends_early == "primary" else ""))
    vcs.files[1] = ["db.yml"]
    out = eng.plan(1, SHA, "operator")
    assert out.ok and "db-1" not in out.run.hosts and not out.run.counts()["changed_tasks"]
    assert eng.project_plan_gate(1, SHA, "default") == (True, [])
    assert eng.project_gate(1, SHA, "default") == (False, ["database"])
    out = eng.apply(1, SHA, "operator")
    assert out.ok and out.run.counts()["changed_tasks"]
    assert eng.project_gate(1, SHA, "default") == (True, [])


def test_an_unchanged_result_from_every_host_and_plays_without_hosts_need_no_apply(two_plays):
    vcs, eng = two_plays
    tasks = eng.repo / "roles/primary/tasks/main.yml"
    tasks.write_text(tasks.read_text().replace("changed_when: true", "changed_when: false"))
    assert eng.plan(1, SHA, "operator").ok
    assert eng.project_gate(1, SHA, "default") == (True, [])
    (eng.repo / "inventory.yml").write_text("all: {children: {primary: {}, replica: {}}}\n")
    vcs.files[1] = ["db.yml"]
    out = eng.plan(1, SHA, "operator")
    assert out.ok and not out.run.hosts
    assert eng.project_gate(1, SHA, "default") == (True, [])


def test_serial_batches_count_as_all_their_hosts(two_plays):
    vcs, eng = two_plays
    (eng.repo / "db.yml").write_text(
        "- hosts: all\n  serial: 1\n  gather_facts: false\n  tasks: [{ansible.builtin.debug: {msg: one by one}}]\n")
    vcs.files[1] = ["db.yml"]
    assert eng.plan(1, SHA, "operator").run.coverage["hosts"] == 2
    assert eng.apply(1, SHA, "operator").ok and eng.project_gate(1, SHA, "default") == (True, [])


@pytest.mark.parametrize("coverage", [None, {}, [], "all", {"filtered": False}, {"filtered": False, "hosts": True},
                                      {"filtered": False, "hosts": "2"}])
def test_a_plan_without_readable_proof_opens_no_gate(two_plays, coverage):
    """Such as a plan by a version without it, or a play too large to list."""
    vcs, eng = two_plays
    assert eng.plan(1, SHA, "operator").ok
    marker = {**eng.latest_plan(1, "default"), "coverage": coverage}
    vcs.post_note(1, render.marker("plan", marker))
    assert eng.project_plan_gate(1, SHA, "default") == (False, ["database"])
    assert eng.project_gate(1, SHA, "default") == (False, [UNKNOWN])
    assert eng.apply(1, SHA, "operator").ok
    assert eng.project_gate(1, SHA, "default") == (False, [UNKNOWN])


def test_an_apply_without_readable_proof_doesnt_open_the_gate(env):
    *_, make = env
    eng, _ = make(covered(plan_run()), plan_run())
    assert eng.plan(1, SHA, "operator").ok and eng.apply(1, SHA, "operator").ok
    assert eng.project_gate(1, SHA, "homelab") == (False, [OTHER_HOSTS.replace("database", "site")])


def test_coverage_needs_the_whole_list_of_every_play():
    def coverage(*lines):
        return parse_events(list(lines), "BUSY", rc=0, log_tail="").coverage
    both = coverage(ev_play("one", "two"))
    assert both["hosts"] == 2 and both["filtered"] is False
    assert both == coverage(ev_play("two"), ev_play("one"), ev_play())  # the order and the number of plays don't matter
    assert both["names"] != coverage(ev_play("one", "three"))["names"]
    assert coverage(ev_play("one", tags=["web"]))["filtered"] and coverage(ev_play("one", skip_tags=["web"]))["filtered"]
    assert coverage(ev_play("one"), ev_play("two", skip_tags=["web"]))["filtered"]
    assert coverage() is None and coverage(ev_stats(one=stats())) is None
    whole = json.loads(ev_play("one", "two"))
    for wrong in ({"hosts_total": 5001}, {"hosts_total": None}, {"hosts": None}, {"tags": None}, {"skip_tags": None}):
        assert coverage(ev_play("one"), json.dumps({**whole, **wrong})) is None


@pytest.mark.parametrize("proof", [True, False])
def test_only_a_whole_apply_makes_up_for_skipped_hosts(env, proof):
    """Hosts skipped by an apply stay owed when a later commit no longer touches the project."""
    cfg, vcs, _, make = env
    skipped = (guard("one", {"reasons": ["busy"]}) + [ev_result("two", "Update", "changed"),
               ev_stats(one=stats(), two=stats(changed=1))], 2)
    later = covered(plan_run()) if proof else plan_run()
    eng, _ = make(covered(plan_run()), covered(skipped), later, later)
    assert eng.plan(1, SHA, "operator").ok and eng.apply(1, SHA, "operator").ok
    assert eng.plan(1, SHA, "operator").ok and eng.apply(1, SHA, "operator").ok
    vcs.files[1] = ["docs/readme.md"]
    vcs.crs[1].head_sha = other = "b" * 40
    complete, missing = eng.project_gate(1, other, "homelab")
    assert complete is proof, missing


def test_a_later_plan_with_a_task_filter_closes_the_gate_again(two_plays):
    vcs, eng = two_plays
    assert eng.plan(1, SHA, "operator").ok and eng.apply(1, SHA, "operator").ok
    assert eng.project_gate(1, SHA, "default")[0]
    assert eng.plan(1, SHA, "operator", tags="replica").ok
    assert not eng.project_gate(1, SHA, "default")[0] and not eng.project_plan_gate(1, SHA, "default")[0]


def test_a_task_filter_doesnt_matter_when_the_change_reaches_no_host(two_plays):
    vcs, eng = two_plays
    vcs.files[1] = ["docs/readme.md"]
    assert eng.plan(1, SHA, "operator", tags="replica").extra["noop"]
    assert eng.project_gate(1, SHA, "default") == eng.project_plan_gate(1, SHA, "default") == (True, [])


def test_expanded_host_difference_stays_not_from_this_change(env):
    from fakes import resolve_run
    from ferry import report
    cfg, vcs, _, make = env
    vcs.files[1] = ["inventories/homelab/host_vars/one.yml"]
    events = ([ev_result(host, "Configure", "changed", role="base") for host in ("one", "two")] +
              [ev_stats(one=stats(changed=1), two=stats(changed=1))], 0)
    eng, runner = make(resolve_run(["one", "two"], ["one", "two"]),
                       resolve_run(["one"], ["one"]), events)
    out = eng.plan(1, SHA, "operator")
    assert out.ok and runner.requests[-1].limit is None
    rep = report.build(out.run, eng.scope_for(vcs.files[1]), [], eng.red)
    assert [(item.kind, item.hosts) for item in rep.unexpected] == [("drift", ["two"])]
    assert "not from this change" in out.note_body


def test_absent_setting_adds_no_plan_fields_or_explanation(env):
    cfg, vcs, _, make = env
    cfg.playbooks[0].scope = None
    eng, _ = make(plan_run())
    out = eng.plan(1, SHA, "operator")
    assert out.ok and "scope_mode" not in out.extra and "scope_files" not in out.extra
    assert "scope: all" not in out.note_body


@pytest.mark.parametrize("reverse", [False, True])
def test_mixed_unrelated_and_reaching_files_plan_all_hosts(tmp_path, reverse):
    (tmp_path / "ferry.yaml").write_text(
        "playbooks: [{name: db, path: db.yml, scope: all}]\n"
        "inventories: [{name: default, path: inventory.yml}]\n")
    (tmp_path / "db.yml").write_text(
        "- hosts: db\n  connection: local\n  gather_facts: false\n  tasks:\n"
        "    - ansible.builtin.debug: {msg: example}\n")
    (tmp_path / "inventory.yml").write_text(
        "all:\n  children:\n    db: {hosts: {db-1: {}, db-2: {}}}\n    web: {hosts: {web-1: {}}}\n")
    files = ["host_vars/web-1.yml", "host_vars/db-1.yml"]
    (tmp_path / "host_vars").mkdir()
    for file in files:
        (tmp_path / file).write_text("setting: example\n")
    if reverse:
        files.reverse()
    vcs = FakeVCS()
    vcs.add_cr(1, SHA, files=files)
    eng = Engine(config.load(tmp_path / "ferry.yaml"), tmp_path,
                 AnsibleRunner(tmp_path, "BUSY", echo=lambda line: None), vcs, MemoryLocks())
    out = eng.plan(1, SHA, "operator")
    assert out.ok and out.extra["limit"] is None and not out.extra.get("noop")
    assert set(out.run.hosts) == {"db-1", "db-2"}


def test_host_reaches_project_in_only_one_inventory(tmp_path):
    (tmp_path / "ferry.yaml").write_text(
        "playbooks: [{name: db, path: db.yml, scope: all}]\n"
        "inventories: [{name: east, path: east.yml}, {name: west, path: west.yml}]\n")
    (tmp_path / "db.yml").write_text(
        "- hosts: db\n  connection: local\n  gather_facts: false\n  tasks:\n"
        "    - ansible.builtin.debug: {msg: example}\n")
    (tmp_path / "east.yml").write_text("all: {children: {db: {hosts: {target: {}, peer: {}}}}}\n")
    (tmp_path / "west.yml").write_text(
        "all: {children: {db: {hosts: {other: {}}}, web: {hosts: {target: {}}}}}\n")
    (tmp_path / "host_vars").mkdir()
    (tmp_path / "host_vars/target.yml").write_text("setting: example\n")
    vcs = FakeVCS()
    vcs.add_cr(1, SHA, files=["host_vars/target.yml"])
    eng = Engine(config.load(tmp_path / "ferry.yaml"), tmp_path,
                 AnsibleRunner(tmp_path, "BUSY", echo=lambda line: None), vcs, MemoryLocks())
    east = eng.plan(1, SHA, "operator", "east")
    west = eng.plan(1, SHA, "operator", "west")
    assert east.ok and set(east.run.hosts) == {"target", "peer"}
    assert west.ok and west.extra["noop"] and west.run is None


@pytest.mark.parametrize("fatal,changed", [(False, 1), (True, 0)])
def test_initial_guard_play_requires_global_abort_to_stop_peer_work(tmp_path, fatal, changed):
    (tmp_path / "inventory.yml").write_text(
        "all: {hosts: {one: {ansible_connection: local}, two: {ansible_connection: local}}}\n")
    (tmp_path / "ferry.yaml").write_text(
        "inventories: [{name: example, path: inventory.yml}]\n"
        "playbooks: [{name: site, path: site.yml, scope: all}]\napply: {min_approvals: 0}\n")
    abort = "  any_errors_fatal: true\n" if fatal else ""
    (tmp_path / "site.yml").write_text(
        "- name: Read-only guards for every project host\n  hosts: all\n"
        "  connection: local\n  gather_facts: false\n  strategy: linear\n" + abort +
        "  tasks:\n    - name: Collect defer reason during apply only\n"
        "      ansible.builtin.set_fact:\n        ferry_defer: {reasons: [busy]}\n"
        "      when: not ansible_check_mode and inventory_hostname == 'two'\n"
        "    - name: Defer busy host\n      ansible.builtin.fail: {msg: busy}\n"
        "      when: not ansible_check_mode and inventory_hostname == 'two'\n"
        "- name: Work only after all guards pass\n  hosts: all\n"
        "  connection: local\n  gather_facts: false\n  tasks:\n"
        "    - name: Harmless configuration stand-in\n"
        "      ansible.builtin.debug: {msg: reached configuration}\n      changed_when: true\n")
    vcs = FakeVCS()
    vcs.developers.add("operator")
    vcs.add_cr(1, SHA, files=["site.yml"])
    eng = Engine(config.load(tmp_path / "ferry.yaml"), tmp_path,
                 AnsibleRunner(tmp_path, "BUSY", echo=lambda line: None), vcs, MemoryLocks())
    assert eng.plan(1, SHA, "operator").ok
    applied = eng.apply(1, SHA, "operator")
    assert applied.ok and applied.extra["counts"]["changed_tasks"] == changed
    assert "two" in applied.extra["deferred"]
    assert eng.project_gate(1, SHA, "example")[0] is False


def test_static_import_previously_read_as_data_plans_created_host(context_import_project):
    root = context_import_project
    (root / "ferry.yaml").write_text(
        "inventories: [{name: example, path: inventory.yml}]\n"
        "playbooks: [{name: db_primary, path: site.yml, scope: all}]\n")
    vcs = FakeVCS()
    vcs.add_cr(1, SHA, files=["host_vars/web-1.yml"])
    eng = Engine(config.load(root / "ferry.yaml"), root,
                 AnsibleRunner(root, "BUSY", echo=lambda line: None), vcs, MemoryLocks())
    plan = eng.plan(1, SHA, "operator", playbook="db_primary")
    assert plan.ok and not plan.extra["noop"] and not plan.extra.get("resolved_empty")
    assert set(plan.run.hosts) == {"db-1", "web-1"}
    assert eng.project_gate(1, SHA, "example") == (False, ["db_primary"])
