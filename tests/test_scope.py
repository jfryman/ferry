import pytest

from ferry import config
from ferry.scope import compute


def scope(repo, *files):
    cfg = config.load(repo / "ferry.yaml")
    return compute(repo, list(files), "inventories/homelab", "site.yml", cfg.scope.ignore)


def test_docs_only_is_noop(repo):
    s = scope(repo, "README.md", "lode/summary.md", ".gitlab-ci.yml", "tests/x.py")
    assert s.empty and s.limit == ""


def test_host_and_group_vars(repo):
    s = scope(repo, "inventories/homelab/host_vars/voron.yml", "inventories/homelab/group_vars/dns/main.yml")
    assert s.patterns == {"voron", "dns"} and s.limit == "dns:voron"


def test_group_all_is_everything(repo):
    s = scope(repo, "inventories/homelab/group_vars/all.yml")
    assert s.everything and s.limit is None


def test_role_used_by_all_play(repo):
    assert scope(repo, "roles/chrony/templates/chrony.conf.j2").everything


def test_role_used_by_group_play_only(repo):
    s = scope(repo, "roles/printer_guard/tasks/main.yml")
    assert not s.everything and s.patterns == {"printers"}


def test_include_role_and_transitive_dependency(repo):
    assert scope(repo, "roles/klipper_extras/tasks/main.yml").patterns == {"printers"}
    # moonraker_common is only reached through klipper_extras' meta dependency
    assert scope(repo, "roles/moonraker_common/defaults/main.yml").patterns == {"printers"}


def test_unused_role_affects_nothing(repo):
    s = scope(repo, "roles/unused/tasks/main.yml")
    assert s.empty
    assert "not used" in s.reasons[0][1]


def test_imported_playbook(repo):
    assert scope(repo, "playbooks/printers.yml").patterns == {"printers"}
    assert scope(repo, "playbooks/base.yml").everything
    assert scope(repo, "site.yml").everything


def test_unknown_files_are_everything(repo):
    for f in ("ansible.cfg", "inventories/homelab/hosts.yml", "requirements.yml", "ferry.yaml", "filter_plugins/x.py"):
        assert scope(repo, f).everything, f


def test_complex_host_pattern_widens(repo):
    (repo / "playbooks/printers.yml").write_text("- hosts: 'printers:&canary'\n  roles: [klipper_extras]\n")
    assert scope(repo, "roles/klipper_extras/tasks/main.yml").everything


def project_repo(tmp_path):
    """Two independent entry points, with a shared import and role dependency."""
    from conftest import write

    write(tmp_path, "east.yml", """
        - import_playbook: playbooks/east.yml
        - import_playbook: shared.yml
    """)
    write(tmp_path, "west.yml", """
        - hosts: west
          roles: [west_role]
          vars_files: [west_vars.yml, shared_vars.yml]
        - import_playbook: shared.yml
    """)
    write(tmp_path, "playbooks/east.yml", """
        - import_playbook: nested.yml
    """)
    write(tmp_path, "playbooks/nested.yml", """
        - hosts: east
          roles: [east_role]
          vars_files: [east_vars.yml, ../shared_vars.yml]
    """)
    write(tmp_path, "shared.yml", "- hosts: common\n  roles: [shared_role]\n")
    write(tmp_path, "roles/east_role/meta/main.yml", "dependencies: [dependency]\n")
    write(tmp_path, "roles/west_role/meta/main.yml", "dependencies: [dependency]\n")
    return tmp_path


def project_scope(repo, playbook, *files):
    return compute(repo, list(files), "inventory", playbook, [], playbooks=["east.yml", "west.yml"])


def test_listed_foreign_entry_and_imports_are_inert(tmp_path):
    repo = project_repo(tmp_path)
    assert project_scope(repo, "east.yml", "west.yml").empty
    assert project_scope(repo, "west.yml", "east.yml", "playbooks/east.yml", "playbooks/nested.yml").empty
    assert project_scope(repo, "east.yml", "east.yml").everything
    assert project_scope(repo, "west.yml", "west.yml").everything


def test_foreign_roles_do_not_expand_selected_project(tmp_path):
    repo = project_repo(tmp_path)
    assert project_scope(repo, "east.yml", "roles/west_role/tasks/main.yml").empty
    assert project_scope(repo, "west.yml", "roles/east_role/tasks/main.yml").empty
    assert project_scope(repo, "east.yml", "roles/dependency/tasks/main.yml").patterns == {"east"}
    assert project_scope(repo, "west.yml", "roles/dependency/tasks/main.yml").patterns == {"west"}


def test_nested_import_wrapper_affects_descendant_hosts(tmp_path):
    repo = project_repo(tmp_path)
    assert project_scope(repo, "east.yml", "playbooks/east.yml").patterns == {"east"}
    assert project_scope(repo, "east.yml", "playbooks/nested.yml").patterns == {"east"}


def test_shared_import_and_role_affect_each_owning_project(tmp_path):
    repo = project_repo(tmp_path)
    for playbook in ("east.yml", "west.yml"):
        assert project_scope(repo, playbook, "shared.yml").patterns == {"common"}
        assert project_scope(repo, playbook, "roles/shared_role/tasks/main.yml").patterns == {"common"}


def test_variable_file_ownership_is_project_specific(tmp_path):
    repo = project_repo(tmp_path)
    assert project_scope(repo, "east.yml", "playbooks/east_vars.yml").patterns == {"east"}
    assert project_scope(repo, "west.yml", "playbooks/east_vars.yml").empty
    assert project_scope(repo, "east.yml", "west_vars.yml").empty
    assert project_scope(repo, "west.yml", "west_vars.yml").patterns == {"west"}
    assert project_scope(repo, "east.yml", "shared_vars.yml").patterns == {"east"}
    assert project_scope(repo, "west.yml", "shared_vars.yml").patterns == {"west"}


def test_unknown_files_still_widen_even_with_project_isolation(tmp_path):
    repo = project_repo(tmp_path)
    for file in ("unlisted.yml", "ansible.cfg", "inventory", "group_vars/all.yml"):
        assert project_scope(repo, "east.yml", file).everything


def test_import_cycles_terminate(tmp_path):
    from conftest import write

    write(tmp_path, "east.yml", "- import_playbook: shared.yml\n")
    write(tmp_path, "shared.yml", "- import_playbook: east.yml\n- hosts: east\n")
    assert project_scope(tmp_path, "east.yml", "shared.yml").patterns == {"east"}


def test_shared_include_vars_is_not_exclusive_foreign_ownership(tmp_path):
    from conftest import write

    write(tmp_path, "east.yml", "- hosts: east\n  tasks:\n    - ansible.builtin.include_vars: shared.yml\n")
    write(tmp_path, "west.yml", "- hosts: west\n  vars_files: [shared.yml]\n")
    write(tmp_path, "shared.yml", "setting: value\n")
    assert project_scope(tmp_path, "east.yml", "shared.yml").patterns == {"east"}


def test_dynamic_include_vars_cannot_prove_foreign_exclusivity(tmp_path):
    from conftest import write

    write(tmp_path, "east.yml", "- hosts: east\n  tasks:\n    - include_vars: '{{ selected }}.yml'\n")
    write(tmp_path, "west.yml", "- hosts: west\n  vars_files: [shared.yml]\n")
    write(tmp_path, "shared.yml", "setting: value\n")
    assert not project_scope(tmp_path, "east.yml", "shared.yml").empty


def test_include_vars_directory_keeps_shared_files_in_scope(tmp_path):
    from conftest import write

    write(tmp_path, "east.yml", "- hosts: east\n  tasks:\n    - include_vars: {dir: vars}\n")
    write(tmp_path, "west.yml", "- hosts: west\n  vars_files: [vars/shared.yml]\n")
    write(tmp_path, "vars/shared.yml", "setting: value\n")
    assert project_scope(tmp_path, "east.yml", "vars/shared.yml").patterns == {"east"}


def test_inline_copy_content_does_not_disable_project_file_isolation(tmp_path):
    from conftest import write

    write(tmp_path, "east.yml", "- hosts: east\n  tasks:\n    - copy: {content: example, dest: /tmp/example}\n")
    write(tmp_path, "west.yml", "- hosts: west\n")
    assert project_scope(tmp_path, "east.yml", "west.yml").empty


def test_roles_in_imported_tasks_are_project_dependencies(tmp_path):
    from conftest import write

    write(tmp_path, "east.yml", "- hosts: east\n  tasks:\n    - import_tasks: tasks.yml\n")
    write(tmp_path, "west.yml", "- hosts: west\n")
    write(tmp_path, "tasks.yml", "- include_role: {name: common}\n")
    write(tmp_path, "roles/common/tasks/main.yml", "- debug: {msg: example}\n")
    assert project_scope(tmp_path, "east.yml", "roles/common/tasks/main.yml").patterns == {"east"}


@pytest.mark.parametrize("module,options", [("include_vars", "{dir: vars}"), ("copy", "{src: vars/, dest: /tmp/example}")])
def test_deleted_directory_dependency_cannot_be_excluded_as_foreign(tmp_path, module, options):
    from conftest import write

    write(tmp_path, "east.yml", f"- hosts: east\n  tasks:\n    - {module}: {options}\n")
    write(tmp_path, "west.yml", "- hosts: west\n  vars_files: [[vars/shared.yml, vars/fallback.yml]]\n")
    write(tmp_path, "vars/fallback.yml", "setting: value\n")
    assert project_scope(tmp_path, "east.yml", "vars/shared.yml").patterns == {"east"}


@pytest.mark.parametrize("task", [
    "action: {module: include_vars, file: shared.yml}",
    "action: include_vars shared.yml",
    "local_action: {module: include_vars, file: shared.yml}",
    "local_action: include_vars file=shared.yml",
])
def test_alternate_action_syntax_cannot_prove_foreign_exclusivity(tmp_path, task):
    from conftest import write

    write(tmp_path, "east.yml", f"- hosts: east\n  tasks:\n    - {task}\n")
    write(tmp_path, "west.yml", "- hosts: west\n  vars_files: [shared.yml]\n")
    write(tmp_path, "shared.yml", "setting: value\n")
    assert not project_scope(tmp_path, "east.yml", "shared.yml").empty


@pytest.mark.parametrize("task", ["action: include_role name=common", "include_role: {name: '{{ selected_role }}'}"])
def test_uncertain_role_dependencies_cannot_omit_changed_roles(tmp_path, task):
    from conftest import write

    write(tmp_path, "east.yml", f"- hosts: east\n  tasks:\n    - {task}\n")
    write(tmp_path, "west.yml", "- hosts: west\n  roles: [common]\n")
    write(tmp_path, "roles/common/tasks/main.yml", "- debug: {msg: example}\n")
    assert not project_scope(tmp_path, "east.yml", "roles/common/tasks/main.yml").empty


def test_mixed_static_and_alternate_role_users_cannot_omit_hosts(tmp_path):
    from conftest import write

    write(tmp_path, "east.yml", "- hosts: east\n  roles: [common]\n- hosts: west\n  tasks:\n    - action: include_role name=common\n")
    write(tmp_path, "west.yml", "- hosts: other\n")
    write(tmp_path, "roles/common/tasks/main.yml", "- debug: {msg: example}\n")
    assert project_scope(tmp_path, "east.yml", "roles/common/tasks/main.yml").everything
