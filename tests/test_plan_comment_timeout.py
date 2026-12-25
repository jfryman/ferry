"""#165: a plan that already has host results, but was killed by the runner job timeout, says so.

The comment shows the timeout and its duration only. It must not quote the playbook log: that tail is
untrusted and can carry secrets. A run with no hosts, a normal rc, and any other non-zero rc keep the
rendering they already had, and host/change classification does not depend on the timeout line.
"""

from fakes import ev_result, ev_stats, stats

from ferry import render, report
from ferry.results import parse_events
from ferry.sanitize import Redactor
from ferry.scope import Scope

SHA = "c0ffee" + "0" * 34
RED = Redactor([], [], [])
SECRET = "super-secret-log-line"
MARKER = "\nferry: killed after 60s (job timeout)\n"


def _scope() -> Scope:
    return Scope(patterns={"dns-1"}, hosts={"dns-1"},
                 reasons=[("inventories/homelab/host_vars/dns-1.yml", "host dns-1")])


def _run(rc: int, log_tail: str, *, with_host: bool = True):
    lines = []
    if with_host:
        lines = [
            ev_result("dns-1", "Write chrony.conf", "changed", role="chrony"),
            ev_stats(**{"dns-1": stats(ok=1, changed=1)}),
        ]
    return parse_events(lines, "FERRY_HOST_BUSY", rc=rc, log_tail=log_tail)


def _comment(run) -> str:
    meta = {"v": 1, "inventory": "homelab", "sha": SHA, "clean": run.clean}
    return render.plan_comment("homelab", SHA, _scope(), run, meta, RED, 60000)


def test_timeout_with_host_results_shows_duration_not_the_log():
    run = _run(-9, f"{SECRET}\nTASK exploded near the secret\n{MARKER}")
    assert run.hosts and run.rc not in (0, 2)
    assert not run.clean  # rc outside 0/2 is not a clean plan; timeout does not reclassify hosts
    body = _comment(run)
    assert "Job timed out after 60s" in body
    assert SECRET not in body
    assert "TASK exploded" not in body
    assert "Write chrony.conf" in body
    assert "failed before any host ran" not in body
    assert "plan is not clean" in body


def test_no_host_failure_still_fences_the_log_tail():
    run = _run(4, f"{SECRET}\n{MARKER}", with_host=False)
    assert not run.hosts
    body = _comment(run)
    assert "failed before any host ran" in body
    assert SECRET in body
    assert "job timeout" in body
    assert "Job timed out after" not in body


def test_normal_and_other_rc_rendering_is_unchanged():
    clean = _run(0, "")
    assert clean.clean
    body = _comment(clean)
    assert "plan is clean" in body
    assert "Job timed out" not in body

    other = _run(1, f"{SECRET}\nansible failed for another reason\n")
    assert not other.clean
    body = _comment(other)
    assert "plan is not clean" in body
    assert SECRET not in body
    assert "ansible failed for another reason" not in body
    assert "Job timed out" not in body

    # The marker only counts as the runner's own last line, and only when rc is outside 0/2.
    buried = _run(-9, f"ferry: killed after 60s (job timeout)\n{SECRET}\n")
    body = _comment(buried)
    assert "Job timed out" not in body and SECRET not in body

    host_rc = _run(2, f"{SECRET}{MARKER}")
    assert host_rc.clean  # rc 2 with no failed host stays clean
    body = _comment(host_rc)
    assert "plan is clean" in body
    assert "Job timed out" not in body
    assert SECRET not in body


def test_timeout_does_not_change_change_classification():
    sc = _scope()
    base = report.build(_run(0, ""), sc, [], RED)
    timed = report.build(_run(-9, f"{SECRET}{MARKER}"), sc, [], RED)
    assert [(c.status, c.task, c.role, tuple(c.hosts)) for c in base.changes] == [
        (c.status, c.task, c.role, tuple(c.hosts)) for c in timed.changes
    ]
    assert not timed.items and not base.items
