"""#151: a scope of plain patterns (a role's play group, host_vars, group_vars) that matches no host in
an inventory is a no-op plan there, not a failed one.

A role used only by `hosts: macos_build` plans `--limit macos_build` in every inventory; one without that
group makes ansible-playbook refuse ("... leaves us with no hosts to target") before any host runs.
"""
from fakes import ev_stats
from ferry.locks import new_lock
from test_engine import SHA, env  # noqa: F401 - the engine fixture

NO_HOSTS = ("[WARNING]: Could not match supplied host pattern, ignoring: printers\n"
            "[ERROR]: Specified inventory, host pattern and/or --limit leaves us with no hosts to target.\n")
ROLE = "roles/klipper_extras/tasks/main.yml"  # used by `hosts: printers` only


def test_a_plain_pattern_matching_no_host_is_a_noop_plan(env):
    cfg, vcs, locks, clock, make = env
    vcs.add_cr(1, SHA, files=[ROLE])
    locks.try_acquire(new_lock("homelab", 1, SHA, "pip"))  # serve's pre-lock
    eng, runner = make(([], 1, NO_HOSTS))
    out = eng.plan(1, SHA, "pip")
    assert out.ok and out.extra["noop"] and out.extra["resolved_empty"] and out.extra["clean"]
    assert out.extra["narrow"] == ["printers"] and out.extra["limit"] == "printers"
    body = vcs.notes[1][-1].body
    assert "Nothing to plan" in body and "printers match no host in this inventory" in body
    assert "failed before any host ran" not in body
    assert locks.get("homelab") is None  # #123: no host, no lock
    # Apply of that plan: nothing to apply, no run.
    vcs.approvals[1] = ["james"]
    out = eng.apply(1, SHA, "james")
    assert out.ok and "Nothing to apply" in vcs.notes[1][-1].body
    assert len(runner.requests) == 1


def test_another_early_failure_is_still_a_failed_plan(env):
    cfg, vcs, locks, clock, make = env
    vcs.add_cr(1, SHA, files=[ROLE])
    eng, _ = make(([], 4, "[ERROR]: Unable to parse /x/hosts.yml as an inventory source\n"))
    out = eng.plan(1, SHA, "pip")
    assert not out.ok and not out.extra.get("noop")
    assert "failed before any host ran" in vcs.notes[1][-1].body


def test_hosts_that_ran_are_never_turned_into_a_noop(env):
    cfg, vcs, locks, clock, make = env
    vcs.add_cr(1, SHA, files=[ROLE])
    eng, _ = make(([ev_stats(voron={"ok": 1, "changed": 0, "failures": 0, "unreachable": 0, "skipped": 0})], 0,
                   NO_HOSTS))
    out = eng.plan(1, SHA, "pip")
    assert out.ok and not out.extra["noop"]
