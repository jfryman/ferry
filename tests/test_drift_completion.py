"""Local-only drift completion controls and literal reporting boundaries."""

import json
import os

import pytest

from ferry.engine import Engine, drift_listed_hosts
from ferry.results import HostResult, RunResult
from ferry.runner import AnsibleRunner, PLAYBOOK_DIR, RunRequest
from test_drift_projects import DriftRunner, configured


@pytest.mark.parametrize("scenario", ["empty", "meta_only", "skipped", "second_play", "early_end",
                                      "fatal_peer", "fatal_missing"])
def test_local_completion_semantics(repo, scenario):
    cfg = configured(repo)
    cfg.inventories[0].path = "local.yml"
    (repo / "local.yml").write_text("all: {hosts: {host1: {ansible_connection: local}, host2: {ansible_connection: local}}}\n")
    (repo / "users.yml").write_text("- hosts: all\n  gather_facts: false\n  tasks:\n    - debug: {msg: checked}\n")
    content = {
        "empty": "- hosts: host1\n  gather_facts: false\n  tasks: []\n",
        "meta_only": "- hosts: host1\n  gather_facts: false\n  tasks:\n    - meta: noop\n",
        "skipped": "- hosts: host1\n  gather_facts: false\n  tasks:\n    - debug: {msg: skipped}\n      when: false\n",
        "second_play": "- hosts: host1\n  gather_facts: false\n  tasks:\n    - debug: {msg: first}\n- hosts: host2\n  gather_facts: false\n  tasks:\n    - debug: {msg: second}\n",
        "early_end": "- hosts: all\n  gather_facts: false\n  tasks:\n    - debug: {msg: preparation}\n    - meta: end_play\n    - debug: {msg: not_reached}\n      changed_when: true\n",
        "fatal_peer": "- hosts: all\n  gather_facts: false\n  any_errors_fatal: true\n  tasks:\n    - debug: {msg: preparation}\n    - fail: {msg: stopped}\n      when: inventory_hostname == 'host1'\n    - debug: {msg: not_reached}\n      changed_when: true\n",
        "fatal_missing": "- hosts: all\n  gather_facts: false\n  serial: 1\n  any_errors_fatal: true\n  tasks:\n    - fail: {msg: stopped}\n",
    }[scenario]
    (repo / "site.yml").write_text(content)
    local, capture, raw_hosts = AnsibleRunner(repo, "BUSY"), DriftRunner(), {}

    class Runner:
        def run(self, request):
            if request.playbook.endswith("drift_report.yml"):
                return capture.run(request)
            result = local.run(request)
            if not request.list_hosts:
                raw_hosts[request.playbook] = set(result.hosts)
            return result

    out = Engine(cfg, repo, Runner(), clock=lambda: 123).drift("a" * 40)
    assert out.ok == (not scenario.startswith("fatal")), out.extra
    metrics = capture.report["ferry_drift_metrics"]
    expected_time = 0 if scenario.startswith("fatal") else 123
    assert f'ansible_drift_last_run_timestamp_seconds{{inventory="homelab",playbook="site"}} {expected_time}' in metrics["host1"]["site"]
    if scenario in ("empty", "meta_only"):
        assert 'ansible_drift_changed_tasks{inventory="homelab",playbook="site"} 0' in metrics["host1"]["site"]
        assert 'ansible_drift_failed_tasks{inventory="homelab",playbook="site"} 0' in metrics["host1"]["site"]
        assert not out.extra["playbooks"]["site"]["not_reached"]
    if scenario == "empty":
        assert not raw_hosts["site.yml"]  # The checked zero target is inferred from ended rc 0.
    if scenario == "fatal_missing":
        assert "host2" not in raw_hosts["site.yml"]
        assert "site" not in metrics["host2"]
        assert out.extra["playbooks"]["site"]["not_reached"] == ["host2"]
    elif scenario in ("second_play", "early_end", "fatal_peer"):
        # Healthy results retain legacy early-end/fatal-peer semantics, not task-level completion proof.
        assert 'ansible_drift_last_run_timestamp_seconds{inventory="homelab",playbook="site"} 123' in metrics["host2"]["site"]


@pytest.mark.parametrize("unknown", [False, True])
def test_literal_alias_gate_precedes_role_and_files(repo, tmp_path, unknown):
    cfg = configured(repo)
    cfg.playbooks[1].drift = False
    alias = "node:outside"
    runner = DriftRunner({"site.yml": RunResult(rc=0, hosts={alias: HostResult(alias)})})
    original = runner.run

    def run(request):
        if request.list_hosts:
            runner.requests.append(request)
            return RunResult(rc=1) if unknown else RunResult(rc=0, log=f"  hosts (1):\n    {alias}\n")
        return original(request)

    runner.run = run
    Engine(cfg, repo, runner, clock=lambda: 123).drift("a" * 40)
    values = runner.report
    assert values["ferry_drift_allowed_hosts"] == [alias]
    markers = tmp_path / "markers"
    markers.mkdir()
    role = repo / "roles" / "scope_marker" / "tasks"
    role.mkdir(parents=True)
    (role / "main.yml").write_text("- copy:\n    content: selected\n    dest: '{{ marker_root }}/{{ inventory_hostname }}'\n")
    inventory = tmp_path / "odd.yml"
    inventory.write_text(json.dumps({"all": {"hosts": {
        name: {"ansible_connection": "local"} for name in ("node", "outside", alias)}}}))
    values.update(ferry_report_become=False, ferry_report_pre_role="scope_marker", marker_root=str(markers),
                  ferry_textfile_dir=str(tmp_path), ferry_textfile_name="drift.prom")
    variables = tmp_path / "vars.json"
    variables.write_text(json.dumps(values))
    playbook = tmp_path / "report.yml"
    playbook.write_text((PLAYBOOK_DIR / "drift_report.yml").read_text().replace(
        "owner: root", f'owner: "{os.getuid()}"').replace("group: root", f'group: "{os.getgid()}"'))
    local = AnsibleRunner(repo, "BUSY")
    request = RunRequest(str(playbook), str(inventory), limit=alias, check=False, diff=False,
                         extra_vars_file=str(variables), extra_env={"ANSIBLE_ROLES_PATH": str(repo / "roles")})
    listed = local.run(RunRequest(str(playbook), str(inventory), limit=alias, list_hosts=True,
                                  extra_vars_file=str(variables)))
    assert set(drift_listed_hosts(listed) or []) == {"node", "outside"}, listed.log
    result = local.run(request)
    assert result.rc == 0, result.log
    assert not list(markers.iterdir())
    assert not (tmp_path / "drift.prom").exists()
