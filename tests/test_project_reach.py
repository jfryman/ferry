"""Project reach retains today's scope rules and resolves vars against project play hosts."""

import pytest

from ferry import config
from ferry.engine import Engine
from ferry.locks import MemoryLocks
from ferry.runner import AnsibleRunner
from ferry.scope import compute, project_reach
from fakes import FakeRunner, FakeVCS, resolve_run

SHA = "c0ffee" + "0" * 34


@pytest.fixture
def project(tmp_path):
    (tmp_path / "site.yml").write_text(
        "- hosts: 'db:!old'\n  gather_facts: false\n  roles: [database]\n")
    (tmp_path / "roles/database/tasks").mkdir(parents=True)
    (tmp_path / "roles/database/tasks/main.yml").write_text(
        "- ansible.builtin.debug: {msg: '{{ setting | default(42) }}'}\n")
    (tmp_path / "inventory").mkdir()
    (tmp_path / "inventory/hosts.yml").write_text(
        "all:\n  children:\n    db:\n      children:\n        current: {hosts: {db-1: {}}}\n"
        "        old: {hosts: {db-2: {}}}\n    web: {hosts: {web-1: {}}}\n")
    for kind, name in (("host", "web-1"), ("group", "web"), ("host", "db-1"),
                       ("group", "current"), ("host", "db-2"), ("host", "new-host")):
        path = tmp_path / f"inventory/{kind}_vars/{name}.yml"
        path.parent.mkdir(exist_ok=True)
        path.write_text("setting: literal\n")
    return tmp_path


def reach(project, *files, runner=None):
    return project_reach(project, list(files), "inventory", "site.yml", ["docs/**"],
                         runner or AnsibleRunner(project, "BUSY", echo=lambda line: None))


@pytest.mark.parametrize("file,expected", [
    ("inventory/host_vars/db-1.yml", True),
    ("inventory/group_vars/current.yml", True),
    ("inventory/host_vars/web-1.yml", False),
    ("inventory/group_vars/web.yml", False),
    ("inventory/host_vars/db-2.yml", False),
    ("inventory/host_vars/new-host.yml", True),
    ("inventory/group_vars/missing.yml", True),
])
def test_real_ansible_play_membership(project, file, expected):
    result = reach(project, file)
    assert result.reaches is expected
    assert result.reasons


def test_all_and_imported_plays_use_ansible_membership(project):
    (project / "site.yml").write_text("- import_playbook: imported.yml\n")
    (project / "imported.yml").write_text("- hosts: all\n  gather_facts: false\n")
    assert reach(project, "inventory/host_vars/web-1.yml").reaches


def test_legacy_outside_host_plan_applies_nothing_and_opens_gate(project):
    """Baseline: without scope: all, a known outside host runs no play tasks."""
    (project / "ferry.yaml").write_text(
        "playbooks: [{name: database, path: site.yml}]\n"
        "inventories: [{name: default, path: inventory}]\napply: {min_approvals: 0}\n")
    cfg = config.load(project / "ferry.yaml")
    vcs = FakeVCS()
    vcs.developers.add("operator")
    vcs.add_cr(1, SHA, author="author", files=["inventory/host_vars/web-1.yml"])
    eng = Engine(cfg, project, AnsibleRunner(project, "BUSY", echo=lambda line: None), vcs, MemoryLocks())
    assert compute(project, vcs.files[1], "inventory", "site.yml", []).limit == "web-1"
    plan = eng.plan(1, SHA, "operator", playbook="database")
    assert plan.ok and not plan.run.hosts
    assert plan.extra["counts"]["hosts"] == 0
    assert eng.project_plan_gate(1, SHA, "default") == (True, [])
    assert eng.project_gate(1, SHA, "default") == (True, [])
    applied = eng.apply(1, SHA, "operator", playbook="database")
    assert applied.ok and not applied.run.hosts
    assert eng.project_gate(1, SHA, "default") == (True, [])


@pytest.mark.parametrize("play", [
    "- hosts: '{{ target }}'\n  roles: [database]\n",
    "- import_playbook: missing.yml\n",
    "- hosts: [\n",
    "- hosts: db\n  tasks:\n    - ansible.builtin.add_host: {name: web-1}\n",
    "- hosts: db\n  tasks:\n    - ansible.builtin.group_by: {key: dynamic}\n",
])
def test_uncertain_inventory_membership_stays_wide(project, play):
    (project / "site.yml").write_text(play)
    runner = FakeRunner(resolve_run(["db-1"], ["db-1"]), resolve_run(["web-1"], ["web-1"]))
    assert reach(project, "inventory/host_vars/web-1.yml", runner=runner).reaches


def test_hostvars_of_outside_host_is_existing_known_limit(project):
    (project / "roles/database/tasks/main.yml").write_text(
        "- ansible.builtin.debug: {msg: '{{ hostvars[\"web-1\"].setting }}'}\n")
    result = reach(project, "inventory/host_vars/web-1.yml")
    assert not result.reaches
    assert "hostvars" in str(result.reasons)


def test_broken_inventory_stays_wide(project):
    (project / "inventory/hosts.yml").write_text("all: [broken\n")
    assert reach(project, "inventory/host_vars/web-1.yml").reaches


def test_inventory_move_in_same_change_stays_wide_without_resolving(project):
    runner = FakeRunner()
    assert reach(project, "inventory/host_vars/web-1.yml", "inventory/hosts.yml", runner=runner).reaches
    assert not runner.requests


@pytest.mark.parametrize("file", ["docs/guide.md", "roles/unused/tasks/main.yml"])
def test_existing_empty_scope_needs_no_resolver(project, file):
    runner = FakeRunner()
    assert not reach(project, file, runner=runner).reaches
    assert not runner.requests


@pytest.mark.parametrize("value", [{}, {"limit": [], "scope": None},
                                  {"limit": [], "scope": [None]}])
def test_incomplete_resolver_evidence_stays_wide(project, value):
    from ferry.results import RunResult

    class IncompleteRunner:
        def run(self, request):
            result = RunResult(0)
            result.values["ferry_resolve_limit"] = value
            return result

    assert reach(project, "inventory/host_vars/web-1.yml", runner=IncompleteRunner()).reaches


def test_unrelated_role_grouping_does_not_widen(project):
    path = project / "roles/unrelated/tasks/main.yml"
    path.parent.mkdir(parents=True)
    path.write_text("- ansible.builtin.add_host: {name: web-1}\n")
    assert not reach(project, "inventory/host_vars/web-1.yml").reaches


def test_role_dependency_grouping_retains_reach(project):
    path = project / "roles/database/meta/main.yml"
    path.parent.mkdir()
    path.write_text("dependencies: [membership]\n")
    path = project / "roles/membership/tasks/main.yml"
    path.parent.mkdir(parents=True)
    path.write_text("- ansible.builtin.group_by: {key: dynamic}\n")
    assert reach(project, "inventory/host_vars/web-1.yml").reaches


@pytest.mark.parametrize("tag", ["!vault", "!vault-encrypted", "!unsafe"])
def test_role_ansible_data_tags_do_not_widen_reach(project, tag):
    path = project / "roles/database/vars/main.yml"
    path.parent.mkdir()
    path.write_text(f"setting: {tag} example-data\n")
    assert not reach(project, "inventory/host_vars/web-1.yml").reaches


def test_unknown_role_data_tag_still_retains_reach(project):
    path = project / "roles/database/vars/main.yml"
    path.parent.mkdir()
    path.write_text("setting: !unrecognized example-data\n")
    assert reach(project, "inventory/host_vars/web-1.yml").reaches


def test_existing_inline_vault_tag_hides_play_graph(project):
    """Existing compute behavior, not fixed here: inline Ansible tags hide used roles."""
    (project / "site.yml").write_text(
        "- hosts: db\n  roles: [database]\n  vars:\n    setting: !vault example-data\n")
    from ferry.scope import RepoGraph
    assert RepoGraph(project, "site.yml").plays == []
    assert compute(project, ["roles/database/tasks/main.yml"], "inventory", "site.yml", []).empty


def test_unknown_play_group_stays_wide(project):
    (project / "site.yml").write_text("- hosts: missing\n  roles: [database]\n")
    assert reach(project, "inventory/host_vars/web-1.yml").reaches


def test_tagged_metadata_still_follows_role_dependencies(project):
    path = project / "roles/database/meta/main.yml"
    path.parent.mkdir()
    path.write_text("dependencies: [membership]\nsetting: !vault example-data\n")
    path = project / "roles/membership/tasks/main.yml"
    path.parent.mkdir(parents=True)
    path.write_text("- ansible.builtin.group_by: {key: dynamic}\n")
    assert reach(project, "inventory/host_vars/web-1.yml").reaches


def test_role_data_alias_cycle_does_not_loop_or_widen(project):
    path = project / "roles/database/vars/main.yml"
    path.parent.mkdir()
    path.write_text("setting: &cycle {self: *cycle}\n")
    assert not reach(project, "inventory/host_vars/web-1.yml").reaches


def test_unreadable_graph_counts_as_reaching(project):
    (project / "site.yml").write_bytes(b"\xff")
    assert reach(project, "inventory/host_vars/web-1.yml").reaches


@pytest.mark.parametrize("namespace", ["", "ansible.legacy."])
@pytest.mark.parametrize("module", ["add_host", "group_by"])
def test_runtime_membership_module_namespaces_stay_wide(project, namespace, module):
    (project / "roles/database/tasks/main.yml").write_text(f"- {namespace}{module}: {{name: dynamic}}\n")
    runner = FakeRunner(resolve_run(["db-1"], ["db-1"]), resolve_run(["web-1"], ["web-1"]))
    assert reach(project, "inventory/host_vars/web-1.yml", runner=runner).reaches


def test_module_name_in_plain_data_does_not_widen(project):
    path = project / "roles/database/vars/main.yml"
    path.parent.mkdir()
    path.write_text("add_host: example-data\n")
    (project / "roles/database/tasks/main.yml").write_text(
        "# group_by: is mentioned, not executed\n- ansible.builtin.debug: {msg: 'add_host: example'}\n")
    assert not reach(project, "inventory/host_vars/web-1.yml").reaches


def test_nested_static_mutation_task_counts_as_reaching(project):
    (project / "roles/database/tasks/main.yml").write_text(
        "- block:\n    - ansible.legacy.add_host: {name: dynamic}\n")
    assert reach(project, "inventory/host_vars/web-1.yml").reaches


@pytest.fixture
def context_import_project(tmp_path):
    (tmp_path / "inventory.yml").write_text(
        "all: {children: {db: {hosts: {db-1: {ansible_connection: local}}}, "
        "web: {hosts: {web-1: {ansible_connection: local}}}}}\n")
    (tmp_path / "site.yml").write_text(
        "- hosts: db\n  connection: local\n  gather_facts: false\n  roles: [database]\n"
        "  tasks:\n    - ansible.builtin.include_tasks: roles/database/vars/imported_tasks.yml\n"
        "- hosts: created\n  connection: local\n  gather_facts: false\n  tasks:\n"
        "    - ansible.builtin.debug: {msg: example}\n")
    for file, body in (
        ("roles/database/tasks/main.yml", "- ansible.builtin.debug: {msg: example}\n"),
        ("roles/database/vars/imported_tasks.yml", "- ansible.builtin.add_host: {name: web-1, groups: created}\n"),
        ("host_vars/web-1.yml", "setting: example\n"),
    ):
        path = tmp_path / file
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body)
    return tmp_path


def test_file_read_as_data_is_later_inspected_as_tasks(context_import_project):
    result = project_reach(context_import_project, ["host_vars/web-1.yml"], "inventory.yml", "site.yml", [],
                           FakeRunner(resolve_run(["db-1"], ["db-1"]), resolve_run(["web-1"], ["web-1"])))
    assert result.reaches


@pytest.mark.parametrize("form", [
    "action: add_host name=dynamic groups=created",
    "action: {module: ansible.legacy.add_host, name: dynamic, groups: created}",
    "local_action: group_by key=created",
    "local_action: {module: ansible.builtin.group_by, key: created}",
])
def test_action_forms_count_as_reaching(project, form):
    (project / "roles/database/tasks/main.yml").write_text(f"- {form}\n")
    runner = FakeRunner(resolve_run(["db-1"], ["db-1"]), resolve_run(["web-1"], ["web-1"]))
    assert reach(project, "inventory/host_vars/web-1.yml", runner=runner).reaches
