"""#165: a plan or drift run that ferry killed at the time limit says so first, with the limit and the hosts
that had not finished; and a run that Ansible itself broke off gives a reason too."""

import json
import shutil
import textwrap

import pytest
import test_gitlab_service
import test_service
from fakes import FakeRunner, FakeVCS, ev_result, ev_stats, stats

from ferry import config, render
from ferry.engine import Engine
from ferry.locks import MemoryLocks
from ferry.results import parse_events
from ferry.runner import AnsibleRunner
from ferry.service import Job

SHA = "c0ffee" + "0" * 34
DNS = "inventories/homelab/host_vars/dns-1.yml"
HANGS = "Read the version"


def play(*hosts):
    return json.dumps({"type": "play", "play": "p", "hosts": list(hosts)})


def task(name):
    return json.dumps({"type": "task", "play": "p", "task": name})


# The issue's case: every host that answered is ok, and one task hangs on one of them.
CUT = [play("dns-1", "ntp-1"), task("Gathering Facts"), ev_result("dns-1", "Gathering Facts", "ok"),
       ev_result("ntp-1", "Gathering Facts", "ok"), task(HANGS), ev_result("dns-1", HANGS, "ok")]
WHY = (f"Job timed out after 900s: ferry killed it at the time limit, so it is not complete. It was in task {HANGS}. "
       "1 host(s) had not finished it: ntp-1.")


class CutRunner(FakeRunner):
    """A runner whose runs are killed at the limit, as AnsibleRunner and ExecutorRunner report it."""

    def run(self, req):
        self.requests.append(req)
        run = parse_events(CUT, self.busy_marker, rc=-9, log_tail="s3cret\n\nferry: killed after 900s (job timeout)\n")
        run.timed_out, run.ended = True, False
        return run


def engine(repo, runner):
    vcs = FakeVCS()
    vcs.add_cr(1, SHA, files=[DNS])
    vcs.approvals[1] = ["james"]
    return Engine(config.load(repo / "ferry.yaml"), repo, runner, vcs, MemoryLocks()), vcs


def test_a_plan_cut_at_the_limit_says_so_first(repo):
    eng, vcs = engine(repo, CutRunner())
    out = eng.plan(1, SHA, "pip")
    assert not out.ok and out.reasons == [f"plan is not clean: {WHY}"]
    body = vcs.notes[1][-1].body
    first = body.split("\n\n")[1]
    assert first == ("⏱️ **Job timed out after 900s.** ferry killed it at the time limit, so it is not complete. "
                     f"It was in task `{HANGS}`. 1 host(s) had not finished it: `ntp-1`.")
    assert "plan is not clean: it was cut off at the time limit" in body and "s3cret" not in body
    assert eng.apply(1, SHA, "james").reasons == [
        "latest plan was not clean: it was cut off at the time limit. Its comment names the hosts that had not "
        "finished; re-run the plan"]


def test_a_real_run_with_one_hanging_task(repo):
    """The same with Ansible: two hosts, all ok, and a check-mode-safe task that never ends on one."""
    if not shutil.which("ansible-playbook"):
        pytest.skip("needs ansible-playbook")
    (repo / "inventories/homelab/hosts.yml").write_text(
        "all:\n  vars: {ansible_connection: local, ansible_python_interpreter: '{{ ansible_playbook_python }}'}\n"
        "  hosts: {dns-1: {}, ntp-1: {}}\n")
    (repo / "site.yml").write_text(textwrap.dedent(f"""
        - name: Base
          hosts: all
          gather_facts: false
          tasks:
            - name: First
              ansible.builtin.debug: {{msg: hi}}
            - name: {HANGS}
              ansible.builtin.command: "sleep {{{{ 25 if inventory_hostname == 'ntp-1' else 0 }}}}"
              changed_when: false
              check_mode: false
            - name: Never reached
              ansible.builtin.debug: {{msg: hi}}
        """))
    (repo / "ferry.yaml").write_text((repo / "ferry.yaml").read_text().replace("roles/printer_guard/**", "**"))
    eng, vcs = engine(repo, AnsibleRunner(repo, "FERRY_HOST_BUSY", timeout=10))
    vcs.files[1] = ["inventories/homelab/group_vars/all.yml"]
    out = eng.plan(1, SHA, "pip")
    assert {n: h.state for n, h in out.run.hosts.items()} == {"dns-1": "ok", "ntp-1": "ok"}, out.run.log_tail
    assert out.reasons == ["plan is not clean: " + WHY.replace("900s", "10s")]
    assert "had not finished it: `ntp-1`." in vcs.notes[1][-1].body.split("\n\n")[1]


@pytest.mark.parametrize("host", [test_service, test_gitlab_service], ids=["github", "gitlab"])
def test_the_job_line_and_the_status_carry_the_reason(repo, tmp_path, host, caplog, monkeypatch):
    caplog.set_level("INFO")
    world = host.World(repo, tmp_path / "world")
    world.runner = CutRunner()
    said = []
    monkeypatch.setattr(world.svc, "_status", lambda sha, kind, inv, state, text: said.append((kind, state, text)))
    if host is test_service:
        world.deliver("pull_request", world.pr_event())
    else:
        world.deliver("Merge Request Hook", world.mr_event())
    [result] = world.drain()
    assert result["result"] == "failed"  # it ran: a reason doesn't make it "refused"
    assert result["inventories"]["homelab"]["reasons"] == [f"plan is not clean: {WHY}"]
    [line] = [r.getMessage() for r in caplog.records if r.getMessage().startswith("job done:")]
    assert WHY in line
    assert ("plan", "failure", "plan was cut off at the time limit") in said
    comments = world.comments if host is test_service else world.notes
    [body] = [c["body"] for c in comments if "ferry:plan" in c["body"]]
    assert "Job timed out after 900s" in body.split("\n\n")[1]
    _, meta = render.trusted_marker(body, world.svc.marker_key())
    assert meta["killed_at_limit"] is True and meta["end"] == "failed"


@pytest.mark.parametrize("host", [test_service, test_gitlab_service], ids=["github", "gitlab"])
def test_a_drift_run_cut_at_the_limit_says_so(repo, tmp_path, host, caplog):
    caplog.set_level("INFO")
    world = host.World(repo, tmp_path / "world")
    world.runner = CutRunner()
    world.svc.jobs.put(Job("drift"))
    [result] = world.drain()
    drift = result["drift"]["homelab"]
    assert next(iter(drift)) == "reasons" and drift["reasons"] == [f"drift run is not complete: {WHY}"]
    assert not result["ok"] and result["result"] == "failed"
    assert f"drift of homelab: drift run is not complete: {WHY}" in caplog.messages
    [line] = [m for m in caplog.messages if m.startswith("job done:")]
    assert WHY in line


@pytest.mark.parametrize("events,expected", [
    ([], (None, [])),
    ([play("a", "b")], (None, ["a", "b"])),
    (CUT, (HANGS, ["ntp-1"])),
    (CUT + [ev_stats(**{"dns-1": stats()})], (None, [])),
    # A host that is out isn't waited for; a rescue goes on with one that failed.
    ([play("a", "b", "c"), task("T1"), ev_result("a", "T1", "unreachable"), ev_result("b", "T1", "failed"),
      ev_result("c", "T1", "ok"), task("T2")], ("T2", ["c"])),
    ([play("a", "b"), task("T1"), ev_result("a", "T1", "failed"), task("R1"), ev_result("a", "R1", "ok"),
      task("R2")], ("R2", ["a", "b"])),
    # strategy: free answers to an earlier task while a later one has started; a templated name counts.
    ([play("a", "b"), task("T1"), task("T2"), ev_result("a", "T1", "ok"), ev_result("b", "T2", "ok")], ("T2", ["a"])),
    ([play("a", "b"), task("Set up web"), ev_result("a", "Set up {{ x }}", "ok")], ("Set up web", ["b"])),
    # The next play starts anew.
    ([play("a"), task("T1"), ev_result("a", "T1", "ok"), play("a", "b"), task("T1")], ("T1", ["a", "b"])),
])
def test_the_hosts_that_had_not_answered(events, expected):
    assert parse_events(events, "BUSY", rc=-9).unanswered == expected


def test_names_from_the_run_are_escaped_and_many_hosts_are_counted(repo):
    class Runner(CutRunner):
        def run(self, req):
            run = super().run(req)
            run.events = [json.loads(e) for e in (play(*(f"h{n:02}" for n in range(25))), task("<b> @james `x`"))]
            return run
    eng, vcs = engine(repo, Runner())
    eng.plan(1, SHA, "pip")
    first = vcs.notes[1][-1].body.split("\n\n")[1]
    assert "<b>" not in first and "@james" not in first
    assert "25 host(s) had not finished it: `h00`" in first and first.endswith("`h19` +5 more.")


@pytest.mark.parametrize("rc,ended,how", [
    (1, None, "ansible-playbook ended with exit code 1"),
    (-11, None, "ansible-playbook was killed (signal 11)"),
    (0, False, "Ansible's final results are missing"),
])
def test_another_broken_run_whose_hosts_are_ok_gives_its_reason(repo, rc, ended, how):
    class Runner(FakeRunner):
        def run(self, req):
            run = parse_events(CUT, self.busy_marker, rc=rc, log_tail="s3cret\n")
            run.ended = ended
            return run
    eng, vcs = engine(repo, Runner())
    out = eng.plan(1, SHA, "pip")
    assert not out.ok and how in out.reasons[0]
    body = vcs.notes[1][-1].body
    assert how in body.split("\n\n")[1] and "s3cret" not in body and "timed out" not in body


def test_a_failed_host_is_its_own_reason(repo):
    eng, vcs = engine(repo, FakeRunner(([ev_result("dns-1", "T", "failed", msg="no"),
                                         ev_stats(**{"dns-1": stats(failures=1)})], 2)))
    out = eng.plan(1, SHA, "pip")
    assert not out.ok and out.reasons == []


def test_cut_before_any_host_answered(repo):
    class Runner(CutRunner):
        def run(self, req):
            run = super().run(req)
            run.hosts, run.events = {}, [json.loads(play("dns-1")), json.loads(task("Gathering Facts"))]
            return run
    eng, vcs = engine(repo, Runner())
    eng.plan(1, SHA, "pip")
    parts = vcs.notes[1][-1].body.split("\n\n")
    assert "had not finished it: `dns-1`." in parts[1] and "No host had answered yet" in vcs.notes[1][-1].body
