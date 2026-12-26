import pytest

from fakes import FakeRunner, FakeVCS, ev_result, ev_stats, stats
from ferry import config, render
from ferry.engine import Engine
from ferry.locks import MemoryLocks, new_lock
from ferry.sanitize import Redactor

SHA = "c0ffee" + "0" * 34
SHA2 = "beef00" + "0" * 34
NOW = 1_800_000_000.0


class Clock:
    def __init__(self, t=NOW):
        self.t = t

    def __call__(self):
        return self.t


def clean_plan_run():
    diff = [{"before": "server old\n", "after": "server 10.0.0.4 iburst prefer trust\n",
             "before_header": "/etc/chrony/chrony.conf", "after_header": "/etc/chrony/chrony.conf"}]
    return ([ev_result("dns-1", "Write chrony.conf", "changed", role="chrony", diff=diff),
             ev_stats(**{"dns-1": stats(ok=5, changed=1)})], 0)


@pytest.fixture
def env(repo):
    cfg = config.load(repo / "ferry.yaml")
    vcs = FakeVCS()
    locks = MemoryLocks()
    clock = Clock()
    red = Redactor(cfg.redact.patterns, cfg.redact.env_vars, cfg.redact.sensitive_paths, environ={})

    def make(*runs):
        runner = FakeRunner(*runs)
        return Engine(cfg, repo, runner, vcs, locks, red, clock), runner

    return cfg, vcs, locks, clock, make


def test_plan_noop_for_docs_only(env):
    cfg, vcs, locks, clock, make = env
    vcs.add_cr(1, SHA, files=["README.md"])
    eng, runner = make()
    out = eng.plan(1, SHA, "pip")
    assert out.ok and runner.requests == []
    assert "Nothing to plan" in vcs.notes[1][-1].body
    assert locks.get("homelab") is None  # noop plans don't lock


def test_plan_runs_check_diff_with_limit_and_comments(env):
    cfg, vcs, locks, clock, make = env
    vcs.add_cr(1, SHA, files=["inventories/homelab/host_vars/dns-1.yml"])
    eng, runner = make(clean_plan_run())
    out = eng.plan(1, SHA, "pip")
    assert out.ok
    req = runner.requests[0]
    assert (req.check, req.diff, req.limit, req.inventory) == (True, True, "dns-1", "inventories/homelab")
    body = vcs.notes[1][-1].body
    assert "+server 10.0.0.4 iburst prefer trust" in body
    kind, meta = render.parse_markers(body)[0]
    assert kind == "plan" and meta["sha"] == SHA and meta["clean"] and meta["limit"] == "dns-1"
    assert locks.get("homelab").holder == 1


def test_plan_refused_while_other_open_mr_holds_lock(env):
    cfg, vcs, locks, clock, make = env
    vcs.add_cr(1, SHA, files=["inventories/homelab/host_vars/dns-1.yml"])
    vcs.add_cr(2, SHA2, files=["inventories/homelab/host_vars/dns-1.yml"])
    locks.try_acquire(new_lock("homelab", 1, SHA, "pip"))
    eng, runner = make()
    out = eng.plan(2, SHA2, "pip")
    assert not out.ok and runner.requests == []
    assert "locked by !1" in vcs.notes[2][-1].body


def test_stale_lock_from_merged_mr_is_taken_over(env):
    cfg, vcs, locks, clock, make = env
    vcs.add_cr(1, SHA, files=[], state="merged")
    vcs.add_cr(2, SHA2, files=["inventories/homelab/host_vars/dns-1.yml"])
    locks.try_acquire(new_lock("homelab", 1, SHA, "pip"))
    eng, _ = make(clean_plan_run())
    assert eng.plan(2, SHA2, "pip").ok
    assert locks.get("homelab").holder == 2


def planned(env, approvals=("james",), author="pip"):
    cfg, vcs, locks, clock, make = env
    vcs.add_cr(1, SHA, author=author, files=["inventories/homelab/host_vars/dns-1.yml"])
    vcs.approvals[1] = list(approvals)
    eng, _ = make(clean_plan_run())
    assert eng.plan(1, SHA, "pip").ok


def test_apply_happy_path(env):
    cfg, vcs, locks, clock, make = env
    planned(env)
    eng, runner = make(clean_plan_run())
    out = eng.apply(1, SHA, "james")
    assert out.ok, out.reasons
    req = runner.requests[0]
    assert (req.check, req.limit) == (False, "dns-1")
    assert "ferry apply" in vcs.notes[1][-1].body and "applied" in vcs.notes[1][-1].body
    assert locks.get("homelab").holder == 1  # held until merge


@pytest.mark.parametrize("mutate, expect", [
    (lambda vcs, clock: setattr(vcs.crs[1], "head_sha", SHA2), "MR head"),
    (lambda vcs, clock: vcs.approvals.__setitem__(1, []), "needs 1 approval"),
    (lambda vcs, clock: vcs.approvals.__setitem__(1, ["pip"]), "other than the author"),
    (lambda vcs, clock: setattr(vcs.crs[1], "draft", True), "draft"),
    (lambda vcs, clock: setattr(vcs.crs[1], "has_conflicts", True), "conflicts"),
    (lambda vcs, clock: setattr(vcs.crs[1], "discussions_resolved", False), "discussions"),
    (lambda vcs, clock: setattr(vcs.crs[1], "blocked_reasons", ["need_rebase"]), "need_rebase"),
    (lambda vcs, clock: setattr(vcs.crs[1], "state", "closed"), "MR is closed"),
    (lambda vcs, clock: vcs.rule_blockers.__setitem__(1, ["GitHub requires check `lint`"]), "`lint`"),
    (lambda vcs, clock: setattr(clock, "t", NOW + 25 * 3600), "old"),
    (lambda vcs, clock: vcs.files.__setitem__(1, ["inventories/homelab/host_vars/ntp-1.yml"]), "scope differs"),
])
def test_apply_refusals(env, mutate, expect):
    cfg, vcs, locks, clock, make = env
    planned(env)
    mutate(vcs, clock)
    eng, runner = make()
    sha = SHA
    out = eng.apply(1, sha, "james")
    assert not out.ok
    assert runner.requests == []  # nothing ran
    assert any(expect in r for r in out.reasons), out.reasons
    assert "refused" in vcs.notes[1][-1].body


def test_apply_refused_for_non_developer(env):
    cfg, vcs, locks, clock, make = env
    planned(env)
    eng, runner = make()
    out = eng.apply(1, SHA, "mallory")
    assert not out.ok and runner.requests == []
    assert any("Developer" in r for r in out.reasons)


@pytest.mark.parametrize("approvals", [["mallory"], ["ferry-bot"], ["mallory", "ferry-bot"]])
def test_apply_ignores_approvals_without_write_access(env, approvals):
    # On a public GitHub repo anyone can leave an approving review; ferry's own account never counts.
    cfg, vcs, locks, clock, make = env
    planned(env, approvals=approvals)
    eng, runner = make()
    out = eng.apply(1, SHA, "james")
    assert not out.ok and runner.requests == []
    assert any("needs 1 approval" in r and "has 0" in r for r in out.reasons), out.reasons


def test_apply_counts_approvals_with_write_access(env):
    cfg, vcs, locks, clock, make = env
    planned(env, approvals=["mallory", "james"])
    eng, runner = make(clean_plan_run())
    assert eng.apply(1, SHA, "james").ok


def test_allowed_users_still_needs_write_access(env):
    cfg, vcs, locks, clock, make = env
    cfg.apply.allowed_users = ["james", "ex-member"]
    planned(env)
    eng, runner = make()
    out = eng.apply(1, SHA, "ex-member")
    assert not out.ok and runner.requests == []
    assert any("may not apply" in r for r in out.reasons), out.reasons


def test_apply_ignores_forged_plan_markers(env):
    cfg, vcs, locks, clock, make = env
    vcs.add_cr(1, SHA, files=["inventories/homelab/host_vars/dns-1.yml"])
    vcs.approvals[1] = ["james"]
    forged = render.marker("plan", {"inventory": "homelab", "sha": SHA, "clean": True, "limit": "dns-1",
                                    "config": cfg.digest(), "at": NOW, "noop": False})
    vcs.post_note(1, "looks legit " + forged, author="mallory")
    eng, runner = make()
    out = eng.apply(1, SHA, "james")
    assert not out.ok and "no ferry plan on this MR yet" in out.reasons


def test_apply_refused_when_plan_not_clean(env):
    cfg, vcs, locks, clock, make = env
    vcs.add_cr(1, SHA, files=["inventories/homelab/host_vars/voron.yml"])
    vcs.approvals[1] = ["james"]
    blocked = ([ev_result("voron", "Refuse while printing", "failed", role="printer_guard",
                          msg="FERRY_HOST_BUSY: printer is printing (benchy.gcode)"),
                ev_stats(voron=stats(ok=1, failures=1))], 2)
    eng, _ = make(blocked)
    plan = eng.plan(1, SHA, "pip")
    assert not plan.ok
    assert plan.run.hosts["voron"].state == "blocked"
    assert "printer is printing" in vcs.notes[1][-1].body
    out = eng.apply(1, SHA, "james")
    assert not out.ok and any("not clean" in r for r in out.reasons)


def test_unlock_after_merge(env):
    cfg, vcs, locks, clock, make = env
    planned(env)
    vcs.commit_mrs["m3rge"] = [1]
    eng, _ = make()
    assert eng.unlock_for_commit("m3rge") == [1]
    assert locks.get("homelab") is None


def test_policy_violation_blocks_plan(env, repo):
    cfg, vcs, locks, clock, make = env
    (repo / "roles/base/tasks/main.yml").write_text("- ansible.builtin.command: id\n  check_mode: false\n")
    vcs.add_cr(1, SHA, files=["roles/base/tasks/main.yml"])
    eng, runner = make()
    out = eng.plan(1, SHA, "pip")
    assert not out.ok and runner.requests == []
    assert any("roles/base/tasks/main.yml:2" in r for r in out.reasons)


def test_plan_comment_redacts_and_hides(env):
    cfg, vcs, locks, clock, make = env
    vcs.add_cr(1, SHA, files=["inventories/homelab/host_vars/dns-1.yml"])
    run = ([
        ev_result("dns-1", "Template app config", "changed", diff=[{
            "before": "", "after": "password: hunter2hunter2\napi_token=hvs.CAESIabcdefghijklmnopqrstuvwxyz\n",
            "before_header": "/etc/app.conf", "after_header": "/etc/app.conf"}]),
        ev_result("dns-1", "Install key", "changed", diff=[{
            "before": "", "after": "-----BEGIN OPENSSH PRIVATE KEY-----\nabc\n-----END OPENSSH PRIVATE KEY-----\n",
            "before_header": "/etc/ssl/private/x.key", "after_header": "/etc/ssl/private/x.key"}]),
        ev_result("dns-1", "Secret thing", "changed", no_log=True),
        ev_stats(**{"dns-1": stats(changed=3)}),
    ], 0)
    eng, _ = make(run)
    eng.plan(1, SHA, "pip")
    body = vcs.notes[1][-1].body
    assert "hunter2" not in body and "hvs.CAES" not in body and "BEGIN OPENSSH" not in body
    assert "sensitive path, diff hidden" in body
    assert "no_log task: changed, details hidden" in body


def test_drift_writes_metrics_for_reachable_hosts_only(env, tmp_path):
    cfg, vcs, locks, clock, make = env
    check = ([
        ev_result("dns-1", "chrony.conf", "changed"),
        ev_result("voron", "guard", "failed", msg="FERRY_HOST_BUSY: printing"),
        ev_result("adsb-1", "Gathering Facts", "unreachable", msg="ssh: timeout"),
        ev_stats(**{"dns-1": stats(changed=1), "voron": stats(failures=1), "adsb-1": stats(unreachable=1),
                    "ntp-1": stats(ok=9)}),
    ], 2)
    eng, runner = make(check, ([ev_stats()], 0))
    out = eng.drift("abc123def456", out_dir=tmp_path / "out")
    assert out.extra["drifted"] == ["dns-1"]
    assert not out.ok  # adsb-1 unreachable
    report = runner.requests[1]
    assert report.check is False and report.limit == "dns-1,ntp-1"
    assert report.playbook.endswith("drift_report.yml")
    prom = (tmp_path / "out/drift.prom").read_text()
    assert 'ansible_drift_host_state{inventory="homelab",host="voron",state="blocked"} 1' in prom


def cut_run():
    """What the time limit leaves behind: results up to the kill, no final stats."""
    return ([ev_result("dns-1", "chrony.conf", "changed"), ev_result("ntp-1", "Gathering Facts", "ok"),
             ev_result("adsb-1", "Gathering Facts", "unreachable", msg="ssh: timeout")], -9)


def test_a_cut_drift_run_is_not_reported_as_no_drift(env, tmp_path):
    cfg, vcs, locks, clock, make = env
    eng, runner = make(cut_run())
    out = eng.drift("abc123def456", out_dir=tmp_path / "out")
    assert len(runner.requests) == 1  # no host gets a fresh "0 changed": its file goes stale instead
    assert not out.ok and out.extra["finished"] is False
    assert {n: h["state"] for n, h in out.extra["hosts"].items()} == {
        "dns-1": "unfinished", "ntp-1": "unfinished", "adsb-1": "unreachable"}
    assert out.extra["unreported"] == ["adsb-1", "dns-1", "ntp-1"]
    prom = (tmp_path / "out/drift.prom").read_text()
    assert 'host="dns-1",state="unfinished"} 1' in prom and "ansible_drift_changed_tasks{" not in prom


def test_a_drift_report_that_fails_on_a_host_names_it_and_is_not_ok(env):
    cfg, vcs, locks, clock, make = env
    check = ([ev_stats(**{"dns-1": stats(ok=9), "ntp-1": stats(ok=9)})], 0)
    report = ([ev_result("ntp-1", "Write the drift textfile", "failed", msg="Destination directory does not exist"),
               ev_stats(**{"dns-1": stats(ok=1, changed=1), "ntp-1": stats(failures=1)})], 2)
    out = make(check, report)[0].drift("abc123def456")
    assert not out.ok
    assert out.extra["unreported"] == ["ntp-1"] and out.extra["report_rc"] == 2


def test_a_busy_host_is_left_alone_and_is_no_failed_drift_run(env):
    cfg, vcs, locks, clock, make = env
    import json
    busy = json.dumps({**json.loads(ev_result("voron", "guard", "failed", msg="busy")),
                       "defer": {"reasons": ["printing"], "until": None}})
    check = ([busy, ev_stats(**{"dns-1": stats(ok=9), "ntp-1": stats(ok=9), "voron": stats(failures=1)})], 2)
    # ntp-1 got busy between the check and the report: its guard refuses there.
    late = ([ev_result("ntp-1", "guard", "failed", msg="FERRY_HOST_BUSY: printing"),
             ev_stats(**{"dns-1": stats(ok=1, changed=1), "ntp-1": stats(failures=1)})], 2)
    eng, runner = make(check, late)
    out = eng.drift("abc123def456")
    assert runner.requests[1].limit == "dns-1,ntp-1"
    assert out.ok and out.extra["unreported"] == ["ntp-1", "voron"]


def test_the_drift_report_goes_where_each_host_keeps_it(tmp_path):
    """drift.textfile_dir may use the host's own variables (real ansible, check mode, two local hosts)."""
    import json
    from ferry.engine import PLAYBOOK_DIR
    from ferry.runner import AnsibleRunner, RunRequest
    for d in ("one", "two"):
        (tmp_path / d).mkdir()
    (tmp_path / "hosts.yml").write_text(
        "all:\n  vars: {ansible_connection: local, ansible_python_interpreter: '{{ ansible_playbook_python }}'}\n"
        f"  hosts:\n    a: {{}}\n    b: {{textfiles: {tmp_path}/two}}\n")
    (tmp_path / "vars.json").write_text(json.dumps({
        "ferry_report_hosts": "a,b", "ferry_drift_metrics": {"a": "a 1\n", "b": "b 1\n"},
        "ferry_textfile_dir": "{{ textfiles | default('%s/one') }}" % tmp_path,
        "ferry_textfile_name": "drift.prom", "ferry_report_pre_role": "", "ferry_report_become": False}))
    run = AnsibleRunner(tmp_path, "FERRY_HOST_BUSY").run(RunRequest(
        str(PLAYBOOK_DIR / "drift_report.yml"), "hosts.yml", "a,b", check=True, diff=False,
        extra_vars_file=str(tmp_path / "vars.json")))
    assert run.rc == 0, run.log_tail
    assert {c.host: c.target for c in run.changes} == {
        "a": f"{tmp_path}/one/drift.prom", "b": f"{tmp_path}/two/drift.prom"}


def test_the_drift_report_names_no_group():
    """root's group is `wheel` on macOS and the BSDs: `group: root` fails there."""
    import yaml
    from ferry.engine import PLAYBOOK_DIR
    [play] = yaml.safe_load((PLAYBOOK_DIR / "drift_report.yml").read_text())
    [copy] = [t["ansible.builtin.copy"] for t in play["tasks"] if "ansible.builtin.copy" in t]
    assert copy["owner"] == "root" and "group" not in copy


# ---- #21: the lock fails closed; closed PRs aren't planned ------------------------------------

from ferry.vcs.base import NotFound  # noqa: E402
from ferry.vcs.github import GitHubError  # noqa: E402
from ferry.vcs.gitlab import GitLabError  # noqa: E402


def held_by_2(env, **cr2):
    cfg, vcs, locks, clock, make = env
    vcs.add_cr(1, SHA, files=["inventories/homelab/host_vars/dns-1.yml"])
    vcs.add_cr(2, SHA2, files=["inventories/homelab/host_vars/dns-1.yml"], **cr2)
    locks.try_acquire(new_lock("homelab", 2, SHA2, "james"))
    return cfg, vcs, locks, clock, make


@pytest.mark.parametrize("error", [
    GitHubError(500, "GET", "/pulls/2", "boom"),
    GitHubError(403, "GET", "/pulls/2", "rate limit exceeded"),
    GitHubError(401, "GET", "/pulls/2", "Bad credentials"),
    GitLabError(502, "GET", "/merge_requests/2", "bad gateway"),
    TimeoutError("timed out"),
    ConnectionResetError("reset"),
    RuntimeError("anything else"),
])
def test_an_error_reading_the_lock_holder_refuses_and_keeps_the_lock(env, error):
    cfg, vcs, locks, clock, make = held_by_2(env)
    vcs.lookup_errors[2] = error
    eng, runner = make(clean_plan_run())
    out = eng.plan(1, SHA, "pip")
    assert not out.ok and runner.requests == []
    assert any("couldn't check whether !2" in r for r in out.reasons), out.reasons
    held = locks.get("homelab")
    assert (held.holder, held.sha) == (2, SHA2)
    assert "boom" not in vcs.notes[1][-1].body  # the API's error text isn't posted


def test_an_error_reading_the_lock_holder_refuses_apply_too(env):
    cfg, vcs, locks, clock, make = env
    planned(env)
    locks.release("homelab", 1)
    vcs.add_cr(2, SHA2, files=["inventories/homelab/host_vars/dns-1.yml"])
    locks.try_acquire(new_lock("homelab", 2, SHA2, "james"))
    vcs.lookup_errors[2] = GitHubError(503, "GET", "/pulls/2", "unavailable")
    eng, runner = make(clean_plan_run())
    out = eng.apply(1, SHA, "james")
    assert not out.ok and runner.requests == []
    assert locks.get("homelab").holder == 2


@pytest.mark.parametrize("error", [
    NotFound("gone"),
    GitHubError(404, "GET", "/pulls/2", "Not Found"),
    GitHubError(410, "GET", "/pulls/2", "Gone"),
    GitLabError(404, "GET", "/merge_requests/2", "404 Not found"),
])
def test_a_deleted_lock_holder_is_taken_over(env, error):
    cfg, vcs, locks, clock, make = held_by_2(env)
    vcs.lookup_errors[2] = error
    eng, _ = make(clean_plan_run())
    assert eng.plan(1, SHA, "pip").ok
    assert locks.get("homelab").holder == 1


@pytest.mark.parametrize("state", ["closed", "merged"])
def test_a_closed_or_merged_lock_holder_is_taken_over(env, state):
    cfg, vcs, locks, clock, make = held_by_2(env, state=state)
    eng, _ = make(clean_plan_run())
    assert eng.plan(1, SHA, "pip").ok
    assert locks.get("homelab").holder == 1


@pytest.mark.parametrize("state", ["closed", "merged"])
def test_a_closed_or_merged_pr_is_not_planned(env, state):
    cfg, vcs, locks, clock, make = env
    vcs.add_cr(1, SHA, files=["inventories/homelab/host_vars/dns-1.yml"], state=state)
    eng, runner = make(clean_plan_run())
    out = eng.plan(1, SHA, "pip")
    assert not out.ok and runner.requests == []
    assert any(f"is {state}" in r for r in out.reasons)
    assert locks.get("homelab") is None
    assert render.parse_markers(vcs.notes[1][-1].body) == [] or \
        all(k != "plan" for k, _ in render.parse_markers(vcs.notes[1][-1].body))


# ---- #22: only PRs into the default branch (or ferry.yaml's base_branches) ----------------------

def based(env, target="main", base_branches=None):
    cfg, vcs, locks, clock, make = env
    if base_branches is not None:
        cfg.base_branches = base_branches
    vcs.add_cr(1, SHA, files=["inventories/homelab/host_vars/dns-1.yml"], target=target)
    vcs.approvals[1] = ["james"]

    def eng(*runs):
        e, runner = make(*runs)
        e.default_branch = "main"
        return e, runner
    return cfg, vcs, locks, eng


def test_a_pr_into_another_branch_is_not_planned(env):
    cfg, vcs, locks, eng = based(env, target="feature-x")
    e, runner = eng(clean_plan_run())
    out = e.plan(1, SHA, "pip")
    assert not out.ok and runner.requests == [] and locks.get("homelab") is None
    assert any("`feature-x`" in r and "`main`" in r for r in out.reasons), out.reasons


def test_a_pr_retargeted_after_its_plan_is_not_applied(env):
    cfg, vcs, locks, eng = based(env)
    e, _ = eng(clean_plan_run())
    assert e.plan(1, SHA, "pip").ok
    vcs.crs[1].target_branch = "feature-x"
    e, runner = eng(clean_plan_run())
    out = e.apply(1, SHA, "james")
    assert not out.ok and runner.requests == []
    assert any("`feature-x`" in r for r in out.reasons)


def test_an_allowed_extra_base_is_planned_and_applied(env):
    cfg, vcs, locks, eng = based(env, target="release", base_branches=["release"])
    e, _ = eng(clean_plan_run())
    assert e.plan(1, SHA, "pip").ok
    e, runner = eng(clean_plan_run())
    out = e.apply(1, SHA, "james")
    assert out.ok, out.reasons


def test_base_branches_is_in_the_config_digest(repo):
    a = config.load(repo / "ferry.yaml")
    b = config.load(repo / "ferry.yaml")
    b.base_branches = ["release"]
    assert a.digest() != b.digest()


def test_base_branches_must_be_a_list_of_names(repo):
    (repo / "ferry.yaml").write_text("base_branches: release\n")
    with pytest.raises(ValueError, match="base_branches"):
        config.load(repo / "ferry.yaml")


# ---- #23: apply needs the PR up to date with its base ------------------------------------------

def test_a_pr_behind_its_base_is_planned_with_a_warning_and_not_applied(env):
    cfg, vcs, locks, clock, make = env
    planned_behind = vcs.behind
    vcs.add_cr(1, SHA, files=["inventories/homelab/host_vars/dns-1.yml"])
    vcs.approvals[1] = ["james"]
    planned_behind[1] = 1
    eng, _ = make(clean_plan_run())
    out = eng.plan(1, SHA, "pip")
    body = vcs.notes[1][-1].body
    assert "1 commit(s) behind `main`" in body and "rebase" in body
    eng, runner = make(clean_plan_run())
    out = eng.apply(1, SHA, "james")
    assert not out.ok and runner.requests == []
    assert any("rebase or merge `main`" in r for r in out.reasons), out.reasons


def test_the_base_moving_between_plan_and_apply_refuses(env):
    cfg, vcs, locks, clock, make = env
    planned(env)
    vcs.behind[1] = 2  # someone merged to main after the plan
    eng, runner = make(clean_plan_run())
    out = eng.apply(1, SHA, "james")
    assert not out.ok and runner.requests == [] and any("2 commit(s) behind" in r for r in out.reasons)


def test_after_a_rebase_it_applies(env):
    cfg, vcs, locks, clock, make = env
    vcs.behind[1] = 0
    planned(env)
    eng, _ = make(clean_plan_run())
    assert eng.apply(1, SHA, "james").ok


def test_require_up_to_date_false_restores_the_old_behaviour(env):
    cfg, vcs, locks, clock, make = env
    cfg.apply.require_up_to_date = False
    vcs.behind[1] = 3
    planned(env)
    assert "behind" not in vcs.notes[1][-1].body
    eng, _ = make(clean_plan_run())
    assert eng.apply(1, SHA, "james").ok


@pytest.mark.parametrize("error", [GitHubError(500, "GET", "/compare", "x"), TimeoutError("slow"),
                                   GitLabError(403, "GET", "/merge_requests/1", "x")])
def test_an_unknown_divergence_refuses_apply(env, error):
    cfg, vcs, locks, clock, make = env
    planned(env)
    vcs.behind[1] = error
    eng, runner = make(clean_plan_run())
    out = eng.apply(1, SHA, "james")
    assert not out.ok and runner.requests == []
    assert any("couldn't tell whether" in r for r in out.reasons)


# ---- #25: an approval from someone who pushed to the PR doesn't count ----------------------------

def contributed(env, contributors, approvals, author="alice", allow_author=False, pushers=()):
    cfg, vcs, locks, clock, make = env
    cfg.apply.allow_author_approval = allow_author
    vcs.developers |= {"alice", "bob", "carol"}
    vcs.add_cr(1, SHA, author=author, files=["inventories/homelab/host_vars/dns-1.yml"])
    vcs.approvals[1] = list(approvals)
    vcs.contributors_of[1] = contributors
    eng, _ = make(clean_plan_run())
    assert eng.plan(1, SHA, "pip").ok
    eng, runner = make(clean_plan_run())
    eng.pushers = lambda cr_id: set(pushers)
    return eng.apply(1, SHA, "carol"), runner


def test_an_approval_from_a_committer_is_refused_and_named(env):
    out, runner = contributed(env, {"alice", "bob"}, ["bob"])
    assert not out.ok and runner.requests == []
    assert any("`bob`" in r and "pushed or authored" in r for r in out.reasons), out.reasons


def test_an_approval_from_someone_else_counts(env):
    out, _ = contributed(env, {"alice", "bob"}, ["carol"])
    assert out.ok, out.reasons


def test_author_only_with_another_approver_applies(env):
    out, _ = contributed(env, {"alice"}, ["bob"])
    assert out.ok, out.reasons


def test_allow_author_approval_lets_contributors_count(env):
    out, _ = contributed(env, {"alice", "bob"}, ["bob"], allow_author=True)
    assert out.ok, out.reasons


def test_a_pusher_ferry_saw_in_a_webhook_counts_as_a_contributor(env):
    # bob pushed alice's commits (authorship says alice): the push is what ferry saw.
    out, _ = contributed(env, {"alice"}, ["bob"], pushers={"bob"})
    assert not out.ok and any("`bob`" in r for r in out.reasons)


@pytest.mark.parametrize("error", [GitHubError(502, "GET", "/pulls/1/commits", "x"), TimeoutError("slow"),
                                   GitLabError(403, "GET", "/events", "forbidden")])
def test_unknown_contributors_refuse(env, error):
    out, runner = contributed(env, error, ["carol"])
    assert not out.ok and runner.requests == []
    assert any("couldn't tell who pushed" in r for r in out.reasons)


# ---- #27: per-inventory apply rules; require_inventory ----------------------------------------------

def two_inventories(repo, extra=""):
    (repo / "inventories/prod").mkdir(parents=True, exist_ok=True)
    (repo / "inventories/prod/hosts.yml").write_text("all: {hosts: {db-1: {}}}\n")
    (repo / "ferry.yaml").write_text(
        "inventories:\n  - {name: homelab, path: inventories/homelab}\n"
        "  - name: prod\n    path: inventories/prod\n" + extra
        + "policy:\n  check_mode_false_allow: ['roles/printer_guard/**']\n")
    return config.load(repo / "ferry.yaml")


def test_per_inventory_allowed_users(repo):
    cfg = two_inventories(repo, "    apply: {allowed_users: [james]}\n")
    assert cfg.apply_for("prod").allowed_users == ["james"]
    assert cfg.apply_for("homelab").allowed_users == []
    vcs = FakeVCS()
    vcs.developers |= {"carol"}
    vcs.add_cr(1, SHA, files=["inventories/homelab/host_vars/dns-1.yml", "inventories/prod/host_vars/db-1.yml"])
    vcs.approvals[1] = ["james"]
    red = Redactor([], [], [], environ={})
    locks = MemoryLocks()
    for inv in ("homelab", "prod"):
        assert Engine(cfg, repo, FakeRunner(clean_plan_run()), vcs, locks, red, Clock()).plan(1, SHA, "pip", inv).ok
    ok = Engine(cfg, repo, FakeRunner(clean_plan_run()), vcs, locks, red, Clock()).apply(1, SHA, "carol", "homelab")
    assert ok.ok, ok.reasons
    refused = Engine(cfg, repo, FakeRunner(), vcs, locks, red, Clock()).apply(1, SHA, "carol", "prod")
    assert not refused.ok and any("`carol` is not in apply.allowed_users for `prod`" in r for r in refused.reasons)


def test_per_inventory_min_approvals_and_the_digest(repo):
    a = two_inventories(repo)
    b = two_inventories(repo, "    apply: {min_approvals: 2}\n")
    assert b.apply_for("prod").min_approvals == 2 and b.apply_for("homelab").min_approvals == 1
    assert a.digest() != b.digest()


@pytest.mark.parametrize("bad", ["    apply: {require_clean_plan: false}\n", "    apply: {min_approvals: -1}\n",
                                 "    apply: {allowed_users: carol}\n", "    apply: [x]\n"])
def test_per_inventory_overrides_are_limited(repo, bad):
    with pytest.raises(ValueError, match="apply"):
        two_inventories(repo, bad)


def test_require_inventory_refuses_a_bare_apply_with_several_inventories(repo):
    cfg = two_inventories(repo, "apply: {require_inventory: true}\n")
    vcs = FakeVCS()
    vcs.add_cr(1, SHA, files=["inventories/homelab/host_vars/dns-1.yml"])
    runner = FakeRunner()
    out = Engine(cfg, repo, runner, vcs, MemoryLocks(), Redactor([], [], [], environ={}), Clock()).apply(1, SHA, "james")
    assert not out.ok and runner.requests == []
    assert any("`homelab`, `prod`" in r for r in out.reasons)


# ---- #117: a plan that matched no hosts leaves nothing to apply ------------------------------------

def test_nothing_to_apply_needs_a_clean_no_host_plan_of_this_head_and_config():
    from ferry.engine import nothing_to_apply
    base = {"sha": SHA, "config": "d", "clean": True, "counts": {"changed_tasks": 0, "failed_tasks": 0, "hosts": 0}}
    assert nothing_to_apply(base, SHA, "d")
    assert nothing_to_apply({"sha": SHA, "config": "d", "clean": True, "noop": True}, SHA, "d")
    assert not nothing_to_apply(None, SHA, "d")
    assert not nothing_to_apply({**base, "sha": "0" * 40}, SHA, "d")  # an older head
    assert not nothing_to_apply({**base, "config": "e"}, SHA, "d")  # ferry.yaml changed since
    assert not nothing_to_apply({**base, "clean": False}, SHA, "d")
    assert not nothing_to_apply({**base, "counts": {"hosts": 1}}, SHA, "d")
    assert not nothing_to_apply({**base, "counts": "0"}, SHA, "d")
    assert not nothing_to_apply({**base, "counts": {"hosts": True}}, SHA, "d")
    assert not nothing_to_apply({k: v for k, v in base.items() if k != "counts"}, SHA, "d")
