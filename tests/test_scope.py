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


@pytest.fixture
def playbook_projects(tmp_path):
    files = {
        "alpha.yml": "- import_playbook: plays/alpha.yml\n- import_playbook: shared.yml\n",
        "beta.yml": "- import_playbook: plays/beta.yml\n- import_playbook: shared.yml\n",
        "plays/alpha.yml": "- hosts: alpha\n  roles: [app, shared]\n",
        "plays/beta.yml": "- hosts: beta\n  roles: [database, shared]\n",
        "shared.yml": "- hosts: common\n",
        "roles/app/tasks/main.yml": "- debug: {msg: app}\n",
        "roles/database/tasks/main.yml": "- debug: {msg: database}\n",
        "roles/shared/tasks/main.yml": "- debug: {msg: shared}\n",
        "group_vars/all.yml": "example: true\n",
        "unknown.txt": "example\n",
    }
    for name, content in files.items():
        filename = tmp_path / name
        filename.parent.mkdir(parents=True, exist_ok=True)
        filename.write_text(content)
    return tmp_path


def project_scope(repo, playbook, changed):
    return compute(repo, [changed], "inventory", playbook, [],
                   playbooks=["alpha.yml", "beta.yml"])


def test_another_projects_own_playbook_does_not_widen_this_project(playbook_projects):
    root = playbook_projects
    result = project_scope(root, "alpha.yml", "beta.yml")
    assert result.empty and not result.everything
    assert result.reasons == [("beta.yml", "belongs to playbook beta.yml")]
    assert project_scope(root, "beta.yml", "beta.yml").everything


def test_another_projects_imported_playbook_does_not_widen_this_project(playbook_projects):
    root = playbook_projects
    assert project_scope(root, "alpha.yml", "plays/beta.yml").empty
    assert project_scope(root, "beta.yml", "plays/beta.yml").patterns == {"beta"}


def test_playbook_imported_by_both_projects_affects_both(playbook_projects):
    for playbook in ("alpha.yml", "beta.yml"):
        result = project_scope(playbook_projects, playbook, "shared.yml")
        assert not result.everything and result.patterns == {"common"}


def test_shared_role_affects_both_projects(playbook_projects):
    for playbook, host in (("alpha.yml", "alpha"), ("beta.yml", "beta")):
        result = project_scope(playbook_projects, playbook, "roles/shared/tasks/main.yml")
        assert not result.everything and result.patterns == {host}


def test_role_used_by_only_one_project_does_not_affect_the_other(playbook_projects):
    root = playbook_projects
    assert project_scope(root, "alpha.yml", "roles/app/tasks/main.yml").patterns == {"alpha"}
    assert project_scope(root, "beta.yml", "roles/app/tasks/main.yml").empty


@pytest.mark.parametrize("changed", ["group_vars/all.yml", "unknown.txt"])
def test_global_and_unknown_files_keep_mains_everything_rule(playbook_projects, changed):
    for playbook in ("alpha.yml", "beta.yml"):
        assert project_scope(playbook_projects, playbook, changed).everything


@pytest.mark.parametrize("changed", [
    "alpha.yml", "beta.yml", "plays/alpha.yml", "plays/beta.yml", "shared.yml",
    "roles/app/tasks/main.yml", "roles/shared/tasks/main.yml", "roles/unused/tasks/main.yml",
    "host_vars/alpha.yml", "group_vars/all.yml", "inventory", "ansible.cfg", "unknown.txt",
])
def test_one_playbook_list_is_identical_to_legacy_scope(playbook_projects, changed):
    arguments = (playbook_projects, [changed], "inventory", "alpha.yml", [])
    # Without a foreign graph the new option cannot change any Scope field, including reasons.
    assert compute(*arguments, playbooks=["alpha.yml"]) == compute(*arguments)


@pytest.mark.parametrize('listed', [False, True])
def test_parent_directory_import_plans_its_own_hosts(tmp_path, listed):
    (tmp_path / 'books').mkdir()
    (tmp_path / 'books/edge.yml').write_text('- import_playbook: ../shared.yml\n')
    (tmp_path / 'site.yml').write_text('- import_playbook: shared.yml\n')
    (tmp_path / 'shared.yml').write_text('- hosts: edge\n')
    projects = ['site.yml', 'books/edge.yml'] if listed else None
    result = compute(tmp_path, ['shared.yml'], 'inventory', 'books/edge.yml', [], playbooks=projects)
    assert not result.everything and result.patterns == {'edge'}


@pytest.mark.parametrize('imported', ['{{ missing }}.yml', 'missing.yml', '../outside.yml', 'link.yml'])
@pytest.mark.parametrize('current_unresolved', [False, True])
def test_unresolved_import_disables_foreign_exclusion(tmp_path, imported, current_unresolved):
    outside = tmp_path.parent / 'outside.yml'
    outside.write_text('- hosts: outside\n')
    if imported == 'link.yml':
        (tmp_path / 'link.yml').symlink_to(outside)
    (tmp_path / 'site.yml').write_text('- hosts: site\n')
    (tmp_path / 'other.yml').write_text('- import_playbook: shared.yml\n')
    (tmp_path / 'shared.yml').write_text('- hosts: shared\n')
    uncertain = 'site.yml' if current_unresolved else 'other.yml'
    (tmp_path / uncertain).write_text(f'- import_playbook: "{imported}"\n')
    result = compute(tmp_path, ['other.yml' if not current_unresolved else 'shared.yml'],
                     'inventory', 'site.yml', [], playbooks=['site.yml', 'other.yml'])
    assert result.everything
