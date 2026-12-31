"""CI project selection and whole-batch apply safety."""
from types import SimpleNamespace

import pytest

from ferry import cli
from ferry.engine import Engine as ProjectEngine, Outcome


@pytest.fixture
def driver(monkeypatch):
    projects = [SimpleNamespace(name="base", path="base.yml", inventory="lab", autoplan=True),
                SimpleNamespace(name="manual", path="manual.yml", inventory="lab", autoplan=False),
                SimpleNamespace(name="apps", path="apps.yml", inventory="edge", autoplan=True)]

    class Config:
        inventories = [SimpleNamespace(name="lab"), SimpleNamespace(name="edge")]

        def inventory(self, name):
            return next(inventory for inventory in self.inventories if inventory.name == name)

        def projects(self, inventory=None):
            return [p for p in projects if inventory is None or p.inventory in (None, inventory)]

        def digest(self):
            return "digest"

        def apply_for(self, inventory):
            return SimpleNamespace(auto_pass_unchanged=False)

        def scope_all(self, identity):
            return False

        def select_playbook(self, name):
            if name not in [p.name for p in projects]:
                raise ValueError("unknown project")
            return name

    class Engine:
        project_apply_targets = ProjectEngine.project_apply_targets
        nothing_left_to_apply = ProjectEngine.nothing_left_to_apply
        _uncovered = staticmethod(ProjectEngine._uncovered)
        cfg = Config()
        red = SimpleNamespace(text=lambda text: text)
        calls = []
        refused = None
        failed = None
        complete = True
        vcs = SimpleNamespace(changed_files=lambda mr: [])

        def project_notices(self, mr, inventory, files):
            return []

        def release_unused_lock(self, mr, sha, inventory):
            pass

        def project_targets(self, mr, inventory, playbook=None, autoplan=False, files=None):
            return [p.name for p in self.cfg.projects(inventory)
                    if (p.name == playbook if playbook is not None else not autoplan or p.autoplan)]

        def latest_plan(self, mr, inventory, playbook=None):
            return {"sha": "a" * 40, "playbook": playbook}

        def apply_precheck(self, mr, sha, user, inventory, playbook=None):
            self.calls.append(("precheck", inventory, playbook))
            if playbook == self.refused:
                return Outcome(False, "apply", reasons=["gate refused"])

        def apply(self, mr, sha, user, inventory, expected_plan=None, playbook=None):
            assert expected_plan == self.latest_plan(mr, inventory, playbook)
            self.calls.append(("apply", inventory, playbook))
            return Outcome(playbook != self.failed, "apply")

        def plan(self, mr, sha, user, inventory, **options):
            self.calls.append(("plan", inventory, options))
            return Outcome(True, "plan")

        def bare_apply_reason(self, inventory):
            return None

        def _post(self, mr, body):
            self.notices = getattr(self, "notices", []) + [body]

        def project_gate(self, mr, sha, inventory, files=None):
            return self.complete, [] if self.complete else ["other projects remain unapplied"]

    eng = Engine()
    eng.cfg.playbooks = projects
    monkeypatch.setattr(cli, "build_engine", lambda args: eng)
    monkeypatch.setattr(cli, "_mr_args", lambda args: (1, "a" * 40, "operator"))
    for name in ("FERRY_PLAYBOOK", "FERRY_LIMIT", "FERRY_TAGS", "FERRY_SKIP_TAGS", "CI_PIPELINE_SOURCE"):
        monkeypatch.delenv(name, raising=False)
    return eng


def test_bare_plan_runs_autoplan_projects_in_yaml_order(driver):
    assert cli.main(["plan"]) == 0
    assert [(action, inventory, options["playbook"]) for action, inventory, options in driver.calls] == [
        ("plan", "lab", "base"), ("plan", "edge", "apps")]


@pytest.mark.parametrize("flag", ["-p", "--playbook"])
def test_explicit_plan_includes_manual_project(driver, flag):
    assert cli.main(["plan", flag, "manual"]) == 0
    assert len(driver.calls) == 1
    assert driver.calls[0][2]["playbook"] == "manual"


def test_automatic_plan_ignores_global_selection(driver, monkeypatch):
    monkeypatch.setenv("CI_PIPELINE_SOURCE", "push")
    monkeypatch.setenv("FERRY_PLAYBOOK", "manual")
    monkeypatch.setenv("FERRY_TAGS", "narrow")
    assert cli.main(["plan"]) == 0
    assert [call[2]["playbook"] for call in driver.calls] == ["base", "apps"]
    assert all(call[2]["tags"] is None for call in driver.calls)


def test_bare_apply_prechecks_entire_batch_before_running(driver):
    assert cli.main(["apply"]) == 0
    assert driver.calls == [(action, inventory, name)
                            for action in ("precheck", "apply")
                            for inventory, name in (("lab", "base"), ("lab", "manual"), ("edge", "apps"))]


def test_failed_precheck_prevents_all_applies(driver):
    driver.refused = "manual"
    assert cli.main(["apply"]) == 1
    assert len(driver.calls) == 3
    assert all(call[0] == "precheck" for call in driver.calls)


def test_apply_stops_at_first_failed_project(driver):
    driver.failed = "manual"
    assert cli.main(["apply"]) == 1
    assert [call[2] for call in driver.calls if call[0] == "apply"] == ["base", "manual"]


def test_partial_selected_apply_does_not_pass_ci(driver):
    driver.complete = False
    assert cli.main(["apply", "-p", "manual"]) == 1
    assert driver.calls == [("precheck", "lab", "manual"), ("apply", "lab", "manual")]


def test_inventory_filter_and_summary(driver, tmp_path):
    import json

    summary = tmp_path / "summary.json"
    assert cli.main(["apply", "--inventory", "edge", "--summary", str(summary)]) == 0
    assert driver.calls == [("precheck", "edge", "apps"), ("apply", "edge", "apps")]
    assert json.loads(summary.read_text())["projects"][0]["playbook"] == "apps"


def test_unbound_project_runs_on_each_inventory_in_project_order(driver, monkeypatch):
    original = driver.cfg.projects
    shared = SimpleNamespace(name="shared", path="shared.yml", inventory=None, autoplan=True)
    monkeypatch.setattr(driver.cfg, "projects", lambda inventory=None: [shared, *original(inventory)])
    assert cli.main(["apply"]) == 0
    applied = [(inventory, name) for action, inventory, name in driver.calls if action == "apply"]
    assert applied == [("lab", "shared"), ("edge", "shared"), ("lab", "base"),
                       ("lab", "manual"), ("edge", "apps")]


def test_project_cannot_select_another_inventory(driver):
    assert cli.main(["apply", "--inventory", "edge", "-p", "manual"]) == 1
    assert not driver.calls


def test_legacy_apply_preserves_single_run_call(monkeypatch):
    from ferry.config import Config

    class Legacy:
        cfg = Config()

        def apply(self, mr, sha, user, inventory):
            assert (mr, sha, user, inventory) == (1, "a" * 40, "operator", None)
            return Outcome(True, "apply")

    monkeypatch.setattr(cli, "build_engine", lambda args: Legacy())
    monkeypatch.setattr(cli, "_mr_args", lambda args: (1, "a" * 40, "operator"))
    monkeypatch.delenv("FERRY_PLAYBOOK", raising=False)
    assert cli.main(["apply"]) == 0


def test_unknown_project_refuses_without_running(driver):
    assert cli.main(["apply", "-p", "missing"]) == 1
    assert not driver.calls


@pytest.mark.parametrize("flag", ["--limit", "--tags", "--skip-tags"])
def test_apply_still_refuses_task_options(driver, flag):
    with pytest.raises(SystemExit) as error:
        cli.main(["apply", flag, "all"])
    assert error.value.code == 2
    assert not driver.calls


def test_require_inventory_refuses_before_batch_prechecks(driver):
    driver.bare_apply_reason = lambda inventory: "name the inventory" if inventory is None else None
    assert cli.main(["apply"]) == 1
    assert driver.calls == []


def test_bare_plan_names_manual_projects(driver):
    assert cli.main(["plan"]) == 0
    assert any("/ferry plan lab -p manual" in note for note in driver.notices)


def test_selected_apply_checks_all_unfiltered_inventory_gates(driver):
    checked = []

    def gate(mr, sha, inventory, files=None):
        checked.append(inventory)
        return inventory == "edge", [] if inventory == "edge" else ["base"]

    driver.project_gate = gate
    assert cli.main(["apply", "-p", "apps"]) == 1
    assert checked == ["lab", "edge"]
    assert [call for call in driver.calls if call[0] == "apply"] == [("apply", "edge", "apps")]


def test_bare_apply_skips_unchanged_projects(driver):
    driver.cfg.apply_for = lambda inventory: SimpleNamespace(auto_pass_unchanged=True)
    driver.latest_plan = lambda mr, inventory, playbook=None: {
        "sha": "a" * 40, "config": "digest", "clean": True,
        "counts": {"hosts": 1, "changed_tasks": 0, "failed_tasks": 0}}
    assert cli.main(["apply"]) == 0
    assert driver.calls == []


def test_bare_apply_runs_an_all_host_project_without_proof_of_nothing_to_apply(driver):
    driver.cfg.scope_all = lambda name: name == "manual"
    driver.latest_plan = lambda mr, inventory, playbook=None: {
        "sha": "a" * 40, "config": "digest", "clean": True, "playbook": playbook,
        "counts": {"hosts": 0, "changed_tasks": 0, "failed_tasks": 0}}
    assert cli.main(["apply"]) == 0
    assert driver.calls == [("precheck", "lab", "manual"), ("apply", "lab", "manual")]


@pytest.mark.parametrize("manual_plan", [None, {"sha": "b" * 40}])
def test_bare_apply_omits_unplanned_manual_and_keeps_ci_gate_closed(driver, manual_plan):
    latest = driver.latest_plan
    driver.latest_plan = lambda mr, inventory, playbook=None: (
        manual_plan if playbook == "manual" else latest(mr, inventory, playbook))
    driver.complete = False
    assert cli.main(["apply"]) == 1
    assert driver.calls == [(action, inventory, name)
                            for action in ("precheck", "apply")
                            for inventory, name in (("lab", "base"), ("edge", "apps"))]
    assert any("/ferry plan lab -p manual" in note for note in driver.notices)


def test_missing_automatic_plan_still_prechecks_and_refuses_entire_ci_batch(driver):
    latest = driver.latest_plan
    driver.latest_plan = lambda mr, inventory, playbook=None: (
        None if playbook == "apps" else latest(mr, inventory, playbook))
    driver.refused = "apps"
    assert cli.main(["apply"]) == 1
    assert driver.calls == [("precheck", "lab", "base"), ("precheck", "lab", "manual"),
                            ("precheck", "edge", "apps")]


def test_explicit_manual_selector_survives_merge_request_pipeline(driver, monkeypatch):
    monkeypatch.setenv('CI_PIPELINE_SOURCE', 'merge_request_event')
    monkeypatch.setenv('FERRY_PLAYBOOK', 'apps')
    assert cli.main(['plan', '-p', 'manual']) == 0
    assert [call[2]['playbook'] for call in driver.calls] == ['manual']


def test_failed_plan_does_not_stop_later_projects(driver, monkeypatch):
    def plan(mr, sha, user, inventory, **options):
        driver.calls.append(('plan', inventory, options))
        return Outcome(options['playbook'] != 'base', 'plan')
    monkeypatch.setattr(driver, 'plan', plan)
    assert cli.main(['plan']) == 1
    assert [call[2]['playbook'] for call in driver.calls] == ['base', 'apps']


@pytest.mark.parametrize('failure', ['apply', 'precheck'])
def test_failed_apply_names_projects_not_run(driver, tmp_path, failure):
    import json
    if failure == 'apply':
        driver.failed = 'manual'
    else:
        driver.refused = 'manual'
    summary = tmp_path / 'summary.json'
    assert cli.main(['apply', '--summary', str(summary)]) == 1
    projects = json.loads(summary.read_text())['projects']
    assert any(p['playbook'] == 'apps' and not p['ok'] and 'not run' in ' '.join(p['reasons'])
               for p in projects)
