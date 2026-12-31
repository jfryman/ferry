"""Named-project drift: isolated failures, host coverage, and host-local freshness."""

import json
import os
from pathlib import Path

import pytest

from ferry import audit, config
from ferry.engine import DRIFT_METRICS, Engine, drift_grouped, drift_header, drift_listed_hosts, drift_samples, drift_textfile
from ferry.results import HostResult, RunResult
from ferry.runner import AnsibleRunner, PLAYBOOK_DIR, RunNotStarted, RunRequest
from ferry.service import Job
from test_shared_plans import Side, kind  # noqa: F401


def configured(repo):
    path = repo / "ferry.yaml"
    path.write_text("playbooks:\n  - {name: site, path: site.yml}\n"
                    "  - {name: users, path: users.yml, autoplan: false}\n"
                    "  - {name: disabled, path: disabled.yml, drift: false}\n" + path.read_text())
    return config.load(path)


class DriftRunner:
    def __init__(self, results=None):
        self.requests = []
        self.results = results or {}
        self.report = None

    def run(self, request):
        self.requests.append(request)
        if request.playbook.endswith("drift_report.yml"):
            self.report = json.loads(Path(request.extra_vars_file).read_text())
            return RunResult(rc=0)
        if request.list_hosts:
            return RunResult(rc=0, log="  hosts (1):\n    host1\n")
        result = self.results.get(request.playbook, RunResult(rc=0, hosts={"host1": HostResult("host1")}))
        if isinstance(result, Exception):
            raise result
        return result


@pytest.mark.parametrize("failure", [RunResult(rc=1), RuntimeError("runner failed"),
                                     RunNotStarted("missing executable"),
                                     RunResult(rc=4, hosts={"host1": HostResult("host1", unreachable=True)}),
                                     RunResult(rc=-9, timed_out=True, hosts={"host1": HostResult("host1")})])
def test_unchecked_project_does_not_hide_sibling_or_get_fresh_time(repo, tmp_path, failure):
    cfg = configured(repo)
    runner = DriftRunner({"site.yml": failure})
    engine = Engine(cfg, repo, runner, clock=lambda: 123)
    out = engine.drift("a" * 40, out_dir=tmp_path / "out")
    assert not out.ok and not out.extra["playbooks"]["site"]["ok"]
    assert out.extra["playbooks"]["users"]["ok"]
    assert [r.playbook for r in runner.requests] == ["site.yml", "site.yml", "users.yml", "users.yml",
                                                    str(PLAYBOOK_DIR / "drift_report.yml")]
    assert "site" not in runner.report["ferry_drift_metrics"].get("host1", {})
    assert all('playbook="users"' in line for line in runner.report["ferry_drift_metrics"]["host1"]["users"])
    combined = (tmp_path / "out/drift.prom").read_text()
    assert 'playbook="site"' in combined and 'playbook="users"' in combined
    assert set(json.loads((tmp_path / "out/drift.json").read_text())["playbooks"]) == {"site", "users"}


def test_inventory_binding_and_order(repo):
    cfg = configured(repo)
    cfg.playbooks[0].inventory = "another"
    runner = DriftRunner()
    assert Engine(cfg, repo, runner).drift("a" * 40, write_report=False).ok
    assert [r.playbook for r in runner.requests] == ["users.yml", "users.yml"]


@pytest.mark.parametrize("stop", [1, 2, 3, 4, 5])
def test_ownership_guard_stops_before_every_dispatch(repo, stop):
    runner = DriftRunner()
    calls = []

    def guard(request, execution):
        calls.append(request)
        if len(calls) == stop:
            raise RunNotStarted("ownership lost")

    engine = Engine(configured(repo), repo, runner, start_guard=guard)
    with pytest.raises(RunNotStarted, match="ownership lost"):
        engine.drift("a" * 40)
    assert len(runner.requests) == stop - 1
    assert runner.report is None


@pytest.mark.parametrize("value", ["no", 0, None, []])
def test_drift_config_requires_boolean(repo, value):
    configured(repo)
    path = repo / "ferry.yaml"
    path.write_text(path.read_text().replace("drift: false", "drift: " + json.dumps(value)))
    with pytest.raises(ValueError, match="drift must be true or false"):
        config.load(path)


@pytest.mark.parametrize("text,expected", [("hosts (0):\n", []), ("hosts (1):\n  host1\n", ["host1"]),
                                           ("hosts (2):\n host1\n", None), ("", None),
                                           ("hosts (1):\n {{ unknown }}\n", None)])
def test_target_discovery_fails_closed(text, expected):
    assert drift_listed_hosts(RunResult(rc=0, log=text)) == expected


@pytest.mark.parametrize("run,cause", [
    (RunResult(rc=2, hosts={"host1": HostResult("host1", failed=1)}), "playbook_failed"),
    (RunResult(rc=-9, timed_out=True), "timed_out"),
    (RunResult(rc=-9, ended=False), "cut_off"),
    (RunNotStarted("executor unavailable"), "not_started"),
])
def test_service_holds_one_inventory_lock_and_records_each_project(kind, repo, tmp_path, run, cause):  # noqa: F811
    configured(repo)
    side = Side(kind, repo, tmp_path)
    svc = side.svc
    svc.settings.drift_write_report = True
    runner = DriftRunner({"site.yml": run})
    requests = runner.run

    def run(request):
        assert side.w.locks.get("homelab").holder == "drift"
        return requests(request)

    runner.run = run
    svc.runner_factory = lambda *args: runner
    svc.audit = audit.AuditSink(audit.AuditStore(tmp_path / "audit.db"), "https://example.com", "example/repo")
    from ferry.live import LiveHub
    svc.live = LiveHub(svc.audit.store)
    job = Job("drift")
    result = svc.run_job(job)
    assert not result["ok"] and result["result"] == "failed" and result["cause"] == cause
    assert side.w.locks.get("homelab") is None
    rows = [r for r in svc.state.jobs() if r.get("playbook")]
    assert {(r["playbook"], r["result"]) for r in rows} == {("site", "failed"), ("users", "ok")}
    assert next(r for r in rows if r["playbook"] == "site")["cause"] == cause
    assert job.page is not None
    assert [(i["name"], i["verdict"]) for i in job.page.state["invs"]] == [
        ("homelab/site", "Drift check failed"), ("homelab/users", "Drift checked")]
    records = [svc.audit.store.get(r["id"]).record() for r in svc.audit.store.list("example/repo")]
    assert {r["playbook"] for r in records} == {"site", "users"}
    assert all(r["job_url"].endswith(job.page.id) for r in records)


def test_report_merges_host_local_old_time_and_removes_inactive_projects(repo, tmp_path):
    cfg = configured(repo)
    runner = DriftRunner({"site.yml": RunResult(rc=1)})
    Engine(cfg, repo, runner, clock=lambda: 123).drift("a" * 40)
    values = runner.report
    values.update(ferry_report_hosts="host1", ferry_textfile_dir=str(tmp_path), ferry_textfile_name="drift.prom",
                  ferry_report_become=False)
    inventory = tmp_path / "hosts.yml"
    inventory.write_text("all:\n  hosts:\n    host1:\n      ansible_connection: local\n")
    report = tmp_path / "drift.prom"
    old = drift_textfile("homelab", "b" * 40, 42, 7, 0, "site")
    report.write_text(old + drift_textfile("homelab", "b" * 40, 42, 0, 0, "removed") +
                      drift_textfile("homelab", "b" * 40, 42, 0, 0, "disabled") + "arbitrary host text\n")
    variables = tmp_path / "vars.json"
    variables.write_text(json.dumps(values))
    local = AnsibleRunner(tmp_path, "FERRY_HOST_BUSY")
    playbook = tmp_path / "report.yml"
    playbook.write_text((PLAYBOOK_DIR / "drift_report.yml").read_text().replace(
        "owner: root", f"owner: \"{os.getuid()}\"").replace("group: root", f"group: \"{os.getgid()}\""))
    request = RunRequest(str(playbook), str(inventory), check=False, diff=False,
                         extra_vars_file=str(variables))
    first = local.run(request)
    assert first.rc == 0, first.log
    text = report.read_text()
    assert text == drift_grouped(old + drift_textfile("homelab", "a" * 40, 123, 0, 0, "users"), DRIFT_METRICS)
    assert_grouped_metrics(text, [name for name, _ in DRIFT_METRICS])
    (tmp_path / "merged.prom").write_text(text)
    # Old project lines are now interleaved with sibling samples, not a contiguous block.
    assert local.run(request).rc == 0
    assert report.read_text() == text
    # Invalid or duplicated host samples must not fabricate a fresh last-run value.
    report.write_text(old + old)
    assert local.run(request).rc == 0
    assert all(line in report.read_text() for line in drift_samples(drift_textfile("homelab", "a" * 40, 0, 0, 0, "site")))
    # Failed checks retain old time (or zero), but changed/failed/info are current.
    fresh = drift_textfile("homelab", "a" * 40, 0, 2, 1, "site")
    values["ferry_drift_metrics"]["host1"]["site"] = drift_samples(fresh)
    values["ferry_drift_failed"] = {"host1": ["site"]}
    variables.write_text(json.dumps(values))
    for previous, expected_time in [(old, 42), ("", 0)]:
        report.write_text(previous)
        assert local.run(request).rc == 0
        text = report.read_text()
        assert all(line in text for line in drift_samples(fresh)[1:])
        assert f'ansible_drift_last_run_timestamp_seconds{{inventory="homelab",playbook="site"}} {expected_time}\n' in text
        assert_grouped_metrics(text, [name for name, _ in DRIFT_METRICS])
    (tmp_path / "failed.prom").write_text(report.read_text())
    # A project with no play targeting this host has no series, even if the old file had one.
    values["ferry_drift_targets"]["site"] = []
    variables.write_text(json.dumps(values))
    assert local.run(request).rc == 0
    assert 'playbook="site"' not in report.read_text()
    # A repository guard must prevent every reporting read/write, even with fresh sibling data.
    values["ferry_drift_blocked"] = ["host1"]
    variables.write_text(json.dumps(values))
    report.write_text("untouched report\n")
    assert local.run(request).rc == 0
    assert report.read_text() == "untouched report\n"


def test_a_machine_with_two_inventory_names_can_have_a_file_for_each(repo, tmp_path):
    """Each name reports only its own projects, so with one file the last name would drop the other's (docs/concepts.md)."""
    metrics = {host: {project: drift_samples(drift_textfile("homelab", "a" * 40, 123, 0, 0, project))}
               for host, project in (("ops", "site"), ("10.0.0.1", "users"))}
    variables = tmp_path / "vars.json"
    variables.write_text(json.dumps({
        "ferry_report_hosts": "ops,10.0.0.1", "ferry_drift_allowed_hosts": ["ops", "10.0.0.1"], "ferry_drift_metrics": metrics,
        "ferry_drift_targets": {"site": ["ops"], "users": ["10.0.0.1"]}, "ferry_drift_patterns": {"site": [], "users": []},
        "ferry_drift_headers": [drift_header(*metric) for metric in DRIFT_METRICS], "ferry_drift_empty": {"site": [], "users": []},
        "ferry_textfile_dir": str(tmp_path), "ferry_textfile_name": "drift_{{ inventory_hostname }}.prom",
        "ferry_report_pre_role": "", "ferry_report_become": False}))
    inventory = tmp_path / "hosts.yml"
    inventory.write_text("all:\n  vars: {ansible_connection: local}\n  hosts: {ops: {}, 10.0.0.1: {}}\n")
    playbook = tmp_path / "report.yml"
    playbook.write_text((PLAYBOOK_DIR / "drift_report.yml").read_text().replace(
        "owner: root", f"owner: \"{os.getuid()}\"").replace("group: root", f"group: \"{os.getgid()}\""))
    run = AnsibleRunner(tmp_path, "FERRY_HOST_BUSY").run(
        RunRequest(str(playbook), str(inventory), check=False, diff=False, extra_vars_file=str(variables)))
    assert run.rc == 0, run.log
    for host, project in (("ops", "site"), ("10.0.0.1", "users")):
        text = (tmp_path / f"drift_{host}.prom").read_text()
        assert text.count("playbook=") == text.count(f'playbook="{project}"') == len(DRIFT_METRICS)


def test_real_local_ansible_lists_targets_without_running_tasks(tmp_path):
    inventory = tmp_path / "hosts.yml"
    inventory.write_text("all: {hosts: {host1: {ansible_connection: local}}}\n")
    playbook = tmp_path / "site.yml"
    playbook.write_text("- hosts: all\n  gather_facts: false\n  tasks:\n    - ansible.builtin.fail: {msg: must not run}\n")
    run = AnsibleRunner(tmp_path, "FERRY_HOST_BUSY").run(
        RunRequest(str(playbook), str(inventory), list_hosts=True))
    assert run.rc == 0 and drift_listed_hosts(run) == ["host1"], run.log



@pytest.mark.parametrize("lose", [False, True, "report"])
def test_named_drift_s3_handover_and_between_project_lease_loss(kind, repo, tmp_path, lose):  # noqa: F811
    from test_s3serve import owner
    from test_s3serve_audit import AuditS3, configure
    configured(repo)
    side = Side(kind, repo, tmp_path)
    svc = side.svc
    store = AuditS3()
    current = configure(side.w, store)
    runner = DriftRunner()
    run = runner.run
    owns = current.remote.may_start

    def execute(request):
        assert svc.locks.get("homelab").holder == "drift"
        result = run(request)
        if not request.list_hosts and (lose is True or (lose == "report" and request.playbook == "users.yml")):
            current.remote.may_start = lambda: False
        return result

    runner.run = execute
    svc.runner_factory = lambda *args: runner
    svc.settings.drift_write_report = True
    try:
        result = svc.run_job(Job("drift"))
        assert result["ok"] == (not lose), result
        assert svc.locks.get("homelab") is None
        expected = ["site.yml", "site.yml"]
        if lose is not True:
            expected += ["users.yml", "users.yml"]
        if not lose:
            expected += [str(PLAYBOOK_DIR / "drift_report.yml")]
        assert [r.playbook for r in runner.requests] == expected
        assert (runner.report is not None) == (not lose)
    finally:
        current.remote.may_start = owns
        current.release()
    restored = owner(store)
    try:
        assert restored.claim()
        rows = [r for r in restored.state.jobs() if r.get("playbook")]
        assert {r["playbook"] for r in rows} == ({"site"} if lose is True else {"site", "users"})
        assert restored.locks.get("homelab") is None
    finally:
        restored.release()


def test_discovery_failure_still_checks_siblings_without_fresh_claims(repo):
    cfg, runner = configured(repo), DriftRunner()
    original = runner.run

    def run(request):
        if request.playbook == "site.yml" and request.list_hosts:
            runner.requests.append(request)
            return RunResult(rc=1)
        return original(request)

    runner.run = run
    out = Engine(cfg, repo, runner).drift("a" * 40)
    assert not out.ok and out.extra["playbooks"]["site"]["coverage"] == "unknown"
    assert out.extra["playbooks"]["users"]["ok"]
    assert runner.report["ferry_drift_targets"]["site"] is None
    assert "site" not in runner.report["ferry_drift_metrics"]["host1"]


@pytest.mark.parametrize("named", [False, True])
def test_cli_covers_all_projects_without_code_host_or_lock_store(repo, tmp_path, monkeypatch, named):
    from ferry import cli
    from ferry.locks import MemoryLocks
    cfg = configured(repo) if named else config.load(repo / "ferry.yaml")
    runner = DriftRunner()
    calls = []
    locks = MemoryLocks()

    def build(args, need_vcs=True):
        calls.append(need_vcs)
        return Engine(cfg, repo, runner, locks=locks if need_vcs else None)

    monkeypatch.setattr(cli, "build_engine", build)
    assert cli.main(["drift", "--sha", "a" * 40, "--no-report", "--out", str(tmp_path / "out")]) == 0
    assert calls == [False]
    assert [r.playbook for r in runner.requests] == (["site.yml", "site.yml", "users.yml", "users.yml"]
                                                    if named else ["site.yml"])
    assert locks.get("homelab") is None


def test_legacy_artifacts_are_byte_compatible(repo, tmp_path):
    from ferry.engine import drift_combined
    cfg = config.load(repo / "ferry.yaml")
    run = RunResult(rc=0, hosts={"host1": HostResult("host1", changed=2)})
    runner = DriftRunner({"site.yml": run})
    Engine(cfg, repo, runner, clock=lambda: 123).drift("a" * 40, out_dir=tmp_path / "out")
    assert (tmp_path / "out/drift.json").read_text() == json.dumps({
        "sha": "a" * 40, "inventory": "homelab", "at": 123,
        "hosts": {"host1": {"state": "changed", "changed": 2, "failed": 0, "blocked": None}}},
        indent=2, sort_keys=True)
    assert (tmp_path / "out/drift.prom").read_text() == (
        '# TYPE ansible_drift_host_state gauge\n'
        'ansible_drift_host_state{inventory="homelab",host="host1",state="changed"} 1\n'
        'ansible_drift_changed_tasks{inventory="homelab",host="host1"} 2\n'
        'ansible_drift_run_timestamp_seconds{inventory="homelab",commit="aaaaaaaaaaaa"} 123\n')
    assert runner.report["ferry_drift_metrics"]["host1"] == drift_textfile("homelab", "a" * 40, 123, 2, 0)
    assert drift_combined("homelab", "a" * 40, 123, run) == (tmp_path / "out/drift.prom").read_text()


def assert_grouped_metrics(text, metrics):
    for metric in metrics:
        assert text.count(f"# HELP {metric} ") == 1
        assert text.count(f"# TYPE {metric} gauge\n") == 1
        block = text.split(f"# TYPE {metric} gauge\n", 1)[1].split("# HELP", 1)[0]
        assert block and all(line.startswith(metric + "{") for line in block.splitlines())


def test_failed_task_preserves_time_and_updates_counts(repo, tmp_path):
    runner = DriftRunner({"site.yml": RunResult(rc=2, hosts={"host1": HostResult("host1", changed=2, failed=1)})})
    out = Engine(configured(repo), repo, runner, clock=lambda: 123).drift("a" * 40, out_dir=tmp_path / "out")
    assert not out.ok and out.extra["cause"] == "playbook_failed"
    samples = runner.report["ferry_drift_metrics"]["host1"]["site"]
    assert 'ansible_drift_failed_tasks{inventory="homelab",playbook="site"} 1' in samples
    assert 'ansible_drift_last_run_timestamp_seconds{inventory="homelab",playbook="site"} 0' in samples
    combined = (tmp_path / "out/drift.prom").read_text()
    assert_grouped_metrics(combined, ["ansible_drift_host_state", "ansible_drift_changed_tasks",
                                      "ansible_drift_run_timestamp_seconds"])


def test_drift_config_never_invalidates_named_plans(repo):
    path = repo / "ferry.yaml"
    configured(repo)
    # Computed from this fixture with config.py at base revision 3916a23, before the drift field existed.
    assert config.load(path).digest() == "e63720f4259c6922"
    path.write_text(path.read_text().replace(", drift: false", ""))
    assert config.load(path).digest() == "e63720f4259c6922"
    path.write_text(path.read_text().replace("path: site.yml}", "path: site.yml, drift: false}"))
    assert config.load(path).digest() == "e63720f4259c6922"


@pytest.mark.parametrize("broken", ["missing", "syntax"])
def test_real_broken_playbook_does_not_stop_sibling(repo, broken):
    cfg = configured(repo)
    inventory = repo / "hosts.yml"
    inventory.write_text("all: {hosts: {host1: {ansible_connection: local}}}\n")
    cfg.inventories[0].path = "hosts.yml"
    if broken == "missing":
        (repo / "site.yml").unlink()
    else:
        (repo / "site.yml").write_text("- hosts: [broken syntax\n")
    (repo / "users.yml").write_text("- hosts: all\n  gather_facts: false\n  tasks:\n    - ansible.builtin.debug: {msg: checked}\n")
    out = Engine(cfg, repo, AnsibleRunner(repo, "FERRY_HOST_BUSY")).drift("a" * 40, write_report=False)
    assert not out.ok and not out.extra["playbooks"]["site"]["ok"]
    assert out.extra["playbooks"]["users"]["ok"]


def test_legacy_service_drift_return_is_unchanged(kind, repo, tmp_path):  # noqa: F811
    side = Side(kind, repo, tmp_path)
    svc = side.svc
    svc.runner_factory = lambda *args: DriftRunner({"site.yml": RunResult(rc=1)})
    svc.settings.drift_write_report = False
    _, sha = svc.workspace.main(svc.settings.default_branch)
    assert svc._drift() == {"ok": True, "sha": sha[:12], "drift": {
        "homelab": {"drifted": [], "hosts": {}, "report_rc": None}}}


@pytest.mark.parametrize("unknown", [False, True])
def test_report_limit_excludes_hosts_outside_all_projects(repo, unknown):
    cfg = configured(repo)
    cfg.inventories[0].path = "hosts.yml"
    (repo / "hosts.yml").write_text("all: {hosts: {host1: {ansible_connection: local}, host2: {ansible_connection: local}, outside: {ansible_connection: local}}}\n")
    (repo / "site.yml").write_text("- hosts: host1\n  gather_facts: false\n  tasks: []\n")
    (repo / "users.yml").write_text("- hosts: host2\n  gather_facts: false\n  tasks: []\n")
    runner = DriftRunner({"site.yml": RunResult(rc=0, hosts={"host1": HostResult("host1")}),
                          "users.yml": RunResult(rc=0, hosts={"host2": HostResult("host2")})})
    original = runner.run

    def run(request):
        if request.list_hosts:
            runner.requests.append(request)
            if unknown and request.playbook == "site.yml":
                return RunResult(rc=1)
            name = "host1" if request.playbook == "site.yml" else "host2"
            return RunResult(rc=0, log=f"  hosts (1):\n    {name}\n")
        return original(request)

    runner.run = run
    out = Engine(cfg, repo, runner).drift("a" * 40)
    assert out.ok is not unknown
    request = runner.requests[-1]
    assert request.playbook.endswith("drift_report.yml")
    assert set(request.limit.split(",")) == {"host1", "host2"}
    assert runner.report["ferry_report_hosts"] == request.limit
    assert "outside" not in request.limit


@pytest.mark.parametrize("reachable_sibling", [False, True])
def test_report_skips_hosts_unreachable_in_every_check(repo, reachable_sibling):
    unreachable = RunResult(rc=4, hosts={"host1": HostResult("host1", unreachable=True)})
    runner = DriftRunner({"site.yml": unreachable, "users.yml": (
        RunResult(rc=0, hosts={"host1": HostResult("host1")}) if reachable_sibling else unreachable)})
    out = Engine(configured(repo), repo, runner).drift("a" * 40)
    assert not out.ok
    if reachable_sibling:
        assert runner.requests[-1].limit == "host1"
    else:
        assert runner.report is None and len(runner.requests) == 4


@pytest.mark.parametrize("guard", ["blocked", "deferred"])
def test_busy_drift_is_successful_and_does_not_report(kind, repo, tmp_path, guard):  # noqa: F811
    configured(repo)
    side = Side(kind, repo, tmp_path)
    host = HostResult("host1", blocked="busy") if guard == "blocked" else HostResult(
        "host1", deferred={"reasons": ["busy"], "until": None})
    runner = DriftRunner({"site.yml": RunResult(rc=2, hosts={"host1": host})})
    side.svc.runner_factory = lambda *args: runner
    side.svc.settings.drift_write_report = True
    result = side.svc.run_job(Job("drift"))
    assert result["ok"] and result["result"] == "ok" and result["cause"] is None
    assert result["drift"]["homelab"]["playbooks"]["site"]["not_checked"] == ["host1"]
    assert runner.report is None and len(runner.requests) == 4
    assert side.w.locks.get("homelab") is None
    assert all(row["result"] == "ok" for row in side.svc.state.jobs() if row.get("playbook"))


def test_no_projects_means_no_report_invocation(repo):
    cfg = configured(repo)
    for project in cfg.playbooks:
        project.drift = False
    runner = DriftRunner()
    assert Engine(cfg, repo, runner).drift("a" * 40).ok
    assert not runner.requests and runner.report is None
