"""#154: a guard defers a host by setting one fact (default `ferry_defer`) and then failing.

The fact is {"reasons": [str, ...], "until": ISO-8601 (optional)}. ferry reads it from the JSON task
results; it knows nothing else about why. A deferred host keeps the plan clean and apply skips it.
"""
import json

import pytest

from fakes import ev_stats, stats
from ferry import render
from ferry.report import build, deferred_lines
from ferry.results import parse_defer, parse_events, parse_until
from ferry.sanitize import Redactor

from test_engine import SHA, NOW, env  # noqa: F401 - the engine fixture

MARK = "FERRY_HOST_BUSY"


def ev(host, task, status, msg=None, defer=None, has_defer=False):
    e = {"type": "result", "host": host, "task": task, "role": "guard", "status": status,
         "changed": False, "diff": [], "msg": msg, "no_log": False, "action": "x", "play": "p"}
    if has_defer or defer is not None:
        e["defer"] = defer
    return json.dumps(e)


def guard(host, fact, fail_msg="deferred by guard"):
    """What the generic guard play emits: set_fact (ok, carries the fact), then fail."""
    return [ev(host, "Collect defer reasons", "ok", defer=fact, has_defer=True),
            ev(host, "Defer when anything says so", "failed", msg=fail_msg)]


def run_of(*lines, rc=2):
    return parse_events(list(lines), MARK, rc=rc)


# ---- the fact's shape -----------------------------------------------------------------------------

def test_zero_reasons_is_not_a_defer():
    # An empty list means "nothing to defer": a guard that fails anyway is a plain failure.
    run = run_of(*guard("a", {"reasons": []}), ev_stats(a=stats(failures=1)))
    assert run.hosts["a"].state == "failed" and not run.clean and run.deferred == {}


def test_one_reason():
    run = run_of(*guard("a", {"reasons": ["printing job.gcode"], "until": "2026-12-19T03:10:00Z"}),
                 ev_stats(a=stats()))
    assert run.hosts["a"].state == "deferred"
    assert run.deferred == {"a": {"reasons": ["printing job.gcode"], "until": "2026-12-19T03:10:00Z"}}
    assert run.clean and run.totals()["deferred"] == 1 and run.hosts["a"].failed == 0


def test_two_reasons_keep_order_and_drop_duplicates():
    fact = {"reasons": ["apt lock held", "DAQ acquisition running", "apt lock held"], "until": None}
    run = run_of(*guard("a", fact), ev_stats(a=stats()))
    assert run.deferred["a"]["reasons"] == ["apt lock held", "DAQ acquisition running"]


def test_until_missing_or_bad_means_no_eta():
    run = run_of(*guard("a", {"reasons": ["x"]}), *guard("b", {"reasons": ["y"], "until": "soon"}),
                 ev_stats(a=stats(), b=stats()))
    assert run.deferred["a"]["until"] is None and run.deferred["b"]["until"] is None
    assert run.clean


def test_until_is_normalised_to_utc():
    assert parse_until("2026-12-19T09:10:00+06:00") == "2026-12-19T03:10:00Z"
    assert parse_until("2026-12-19T03:10:00") == "2026-12-19T03:10:00Z"  # no offset: UTC


@pytest.mark.parametrize("fact", [
    "not json", ["printing"], {"reason": "printing"}, {"reasons": "printing"},
    {"reasons": [""]}, {"reasons": [3]}, None,
])
def test_malformed_fact_falls_back_to_failed(fact):
    assert parse_defer(fact) is None
    run = run_of(*guard("a", fact, fail_msg="guard said no"), ev_stats(a=stats(failures=1)))
    assert run.hosts["a"].state == "failed" and run.hosts["a"].failed == 1 and not run.clean


def test_fact_as_json_string_is_accepted():
    # set_fact of a templated string can land as JSON text.
    assert parse_defer('{"reasons": ["x"]}') == {"reasons": ["x"], "until": None}


def test_malformed_fact_with_old_marker_stays_blocked():
    run = run_of(*guard("a", {"reasons": "printing"}, fail_msg=f"{MARK}: printing"), ev_stats(a=stats()))
    assert run.hosts["a"].state == "blocked" and run.hosts["a"].blocked == "printing"


def test_old_marker_string_is_still_blocked():
    run = run_of(ev("a", "Refuse", "failed", msg=f"{MARK}: printing job.gcode"), ev_stats(a=stats()))
    assert run.hosts["a"].state == "blocked" and run.hosts["a"].blocked == "printing job.gcode"
    assert not run.clean and run.deferred == {}


def test_fact_without_a_failure_is_ignored():
    # Only a host that failed in the guard is deferred; the fact alone changes nothing.
    run = run_of(ev("a", "Collect", "ok", defer={"reasons": ["x"]}), ev_stats(a=stats()), rc=0)
    assert run.hosts["a"].state == "ok" and run.clean


def test_other_hosts_still_fail_the_plan():
    run = run_of(*guard("a", {"reasons": ["x"]}), ev("b", "Install", "failed", msg="boom"),
                 ev_stats(a=stats(), b=stats(failures=1)))
    assert run.hosts["a"].state == "deferred" and run.hosts["b"].state == "failed" and not run.clean


# ---- rendering ------------------------------------------------------------------------------------

def test_comment_lists_every_reason_and_the_eta():
    red = Redactor([], [], [], environ={})
    fact = {"reasons": ["printing *job*.gcode", "apt lock held"], "until": "2026-12-19T03:10:00Z"}
    run = run_of(*guard("printer-1", fact), ev_stats(**{"printer-1": stats()}))
    now = 1_797_643_800.0  # 2026-12-19T01:30:00Z
    line = deferred_lines(run.deferred, red, now=now)[0]
    assert "apt lock held" in line and "&#42;job&#42;" in line and "~1h 40m left" in line
    rep = build(run, None, [], red)
    assert rep.items == []  # deferred is not "unexpected"
    from ferry.report import verdict
    assert "plan is clean" in verdict(rep) and "⏳ 1 deferred" in verdict(rep)


def test_no_eta_says_so():
    red = Redactor([], [], [], environ={})
    assert "no ETA" in deferred_lines({"a": {"reasons": ["x"], "until": None}}, red)[0]


# ---- plan and apply -------------------------------------------------------------------------------

def deferred_plan_run():
    return ([*guard("voron", {"reasons": ["check defer_flag_a: flag a set"], "until": "2026-12-19T03:10:00Z"}),
             ev("dns-1", "Write chrony.conf", "changed"),
             ev_stats(voron=stats(), **{"dns-1": stats(changed=1)})], 2)


def test_plan_with_a_deferred_host_is_clean_and_apply_skips_it(env):  # noqa: F811
    cfg, vcs, locks, clock, make = env
    vcs.add_cr(1, SHA, author="pip", files=["roles/chrony/tasks/main.yml"])
    vcs.approvals[1] = ["james"]
    eng, runner = make(deferred_plan_run())
    out = eng.plan(1, SHA, "pip")
    assert out.ok
    body = vcs.notes[1][-1].body
    assert "plan is clean" in body and "⏳ Deferred (1)" in body and "flag a set" in body
    kind, meta = render.parse_markers(body)[0]
    assert meta["clean"] and meta["deferred"]["voron"]["until"] == "2026-12-19T03:10:00Z"
    assert meta["apply_limit"].endswith(",!voron")

    eng, runner = make(([ev("dns-1", "Write chrony.conf", "changed"), ev_stats(**{"dns-1": stats(changed=1)})], 0))
    out = eng.apply(1, SHA, "james")
    assert out.ok, out.reasons
    assert runner.requests[0].limit == meta["apply_limit"]
    applied = vcs.notes[1][-1].body
    assert "Skipped 1 host(s) the plan deferred" in applied and "voron" in applied


def test_replan_after_clearing_applies_everything(env):  # noqa: F811
    cfg, vcs, locks, clock, make = env
    vcs.add_cr(1, SHA, author="pip", files=["roles/chrony/tasks/main.yml"])
    vcs.approvals[1] = ["james"]
    eng, _ = make(deferred_plan_run())
    assert eng.plan(1, SHA, "pip").ok
    clock.t = NOW + 60
    eng, _ = make(([ev("dns-1", "Write chrony.conf", "changed"), ev("voron", "Write chrony.conf", "changed"),
                    ev_stats(voron=stats(changed=1), **{"dns-1": stats(changed=1)})], 0))
    assert eng.plan(1, SHA, "pip").ok
    _, meta = render.parse_markers(vcs.notes[1][-1].body)[0]
    assert "deferred" not in meta and "apply_limit" not in meta
    eng, runner = make()
    assert eng.apply(1, SHA, "james").ok
    assert runner.requests[0].limit == meta.get("limit")


# ---- real ansible: the callback reports the fact ------------------------------------------------

GUARD_PLAY = """
- hosts: all
  gather_facts: false
  tasks:
    - name: Collect defer reasons
      ansible.builtin.set_fact:
        {fact}: {{reasons: ["{reason}"], until: "2026-12-19T03:10:00Z"}}
        other_fact: never reported
      when: inventory_hostname == "busy"
    - name: Defer
      ansible.builtin.fail:
        msg: "FERRY_HOST_BUSY: {reason}"
      when: {fact} is defined
    - name: Work
      ansible.builtin.debug: {{msg: hi}}
"""


@pytest.mark.parametrize("fact", ["ferry_defer", "site_defer"])
def test_real_ansible_guard_defers(tmp_path, fact):
    import shutil
    from ferry.runner import AnsibleRunner, RunRequest
    if not shutil.which("ansible-playbook"):
        pytest.skip("ansible-playbook not installed")
    (tmp_path / "site.yml").write_text(GUARD_PLAY.format(fact=fact, reason="flag a set"))
    (tmp_path / "hosts").write_text("busy ansible_connection=local\nfree ansible_connection=local\n")
    env = {} if fact == "ferry_defer" else {"FERRY_DEFER_FACT": fact}
    run = AnsibleRunner(tmp_path, MARK, env=env).run(RunRequest("site.yml", "hosts", None, check=True))
    assert run.hosts["busy"].state == "deferred", run.log_tail
    assert run.deferred["busy"] == {"reasons": ["flag a set"], "until": "2026-12-19T03:10:00Z"}
    assert run.hosts["free"].state == "ok" and run.clean
    assert "never reported" not in json.dumps(run.events)  # only the defer fact leaves the host


def test_apply_refused_when_every_host_is_deferred(env):  # noqa: F811
    cfg, vcs, locks, clock, make = env
    vcs.add_cr(1, SHA, author="pip", files=["roles/chrony/tasks/main.yml"])
    vcs.approvals[1] = ["james"]
    eng, _ = make(([*guard("voron", {"reasons": ["busy"]}), ev_stats(voron=stats())], 2))
    assert eng.plan(1, SHA, "pip").ok
    eng, runner = make()
    out = eng.apply(1, SHA, "james")
    assert not out.ok and runner.requests == []
    assert "every planned host is deferred" in vcs.notes[1][-1].body


def test_audit_page_shows_deferred_host_with_reasons(tmp_path):
    from ferry import audit
    from ferry.report import full
    red = Redactor([], [], [], environ={})
    run = run_of(*guard("printer-1", {"reasons": ["printing <x>", "apt lock held"], "until": "2026-12-19T03:10:00Z"}),
                 ev_stats(**{"printer-1": stats()}))
    rep = build(run, None, [], red)
    rec = audit.build_record(run_id="01MA5S2KVKDYB9RMC85EKJFE0R", action="plan", repo="example/ansible", change=1,
                             sha=SHA, inventory="lab", user="alice", at=NOW, result={"clean": run.clean},
                             rollup=full(rep, "plan", red), run=run, red=red)
    assert rec["hosts"]["printer-1"]["deferred"] == {"reasons": ["printing <x>", "apt lock held"],
                                                     "until": "2026-12-19T03:10:00Z"}
    store = audit.AuditStore(tmp_path / "audit.db")
    store.put(rec)
    page = audit.render_run(store.get("01MA5S2KVKDYB9RMC85EKJFE0R"))
    assert "<details open><summary><strong>printer-1</strong>" in page
    assert "Deferred until 2026-12-19T03:10:00Z" in page and "<li>printing &lt;x&gt;</li>" in page
