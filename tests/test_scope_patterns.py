"""#120: a play's host pattern is resolved the way Ansible resolves it (`:` union, `:&` intersection,
`:!` exclusion, groups, wildcards), against each inventory. An inventory where the changed plays
match no host is out of scope: a "no host" plan, nothing to apply, no lock, no approval."""

import textwrap

import pytest

from fakes import FakeRunner, FakeVCS, ev_result, ev_stats, resolve_run, stats
from ferry import config, limits, render
from ferry.engine import Engine, nothing_to_apply
from ferry.locks import MemoryLocks, new_lock
from ferry.runner import AnsibleRunner
from ferry.sanitize import Redactor
from ferry.scope import compute

SHA = "c0ffee" + "0" * 34
NOW = 1_800_000_000.0
BASE = "playbooks/base.yml"
ROLE = "roles/base/tasks/main.yml"


def base_hosts(repo, hosts):
    (repo / BASE).write_text(f"- name: Base\n  hosts: {hosts}\n  roles: [base, chrony]\n")


def scope(repo, *files):
    cfg = config.load(repo / "ferry.yaml")
    return compute(repo, list(files), "inventories/homelab", "site.yml", cfg.scope.ignore)


# ---- scoping keeps the play's whole pattern ---------------------------------------------------------

def test_an_exclusion_pattern_is_kept_for_resolution(repo):
    base_hosts(repo, "'all:!macos_build:!puppet_era'")
    s = scope(repo, ROLE)
    # Statically it is still "everything" (apply re-checks this without a runner) ...
    assert s.everything and s.limit is None
    # ... but the plan can narrow it: the exact play pattern, for Ansible to resolve.
    assert s.narrow == ["all:!macos_build:!puppet_era"]
    assert any("all:!macos_build:!puppet_era" in why for _, why in s.reasons)


def test_narrow_carries_the_plain_patterns_too(repo):
    base_hosts(repo, "'all:!puppet_era'")
    s = scope(repo, ROLE, "inventories/homelab/host_vars/voron.yml", "roles/klipper_extras/tasks/main.yml")
    assert s.narrow == ["all:!puppet_era", "printers", "voron"]


@pytest.mark.parametrize("hosts,narrow", [
    ("all", None),  # a plain `all` can't narrow: no resolution run
    ("'printers:&canary'", ["printers:&canary"]),
    ("[printers, '!voron']", ["printers,!voron"]),
    ("'web-*'", ["web-*"]),
])
def test_play_patterns(repo, hosts, narrow):
    base_hosts(repo, hosts)
    assert scope(repo, ROLE).narrow == narrow


@pytest.mark.parametrize("extra", ["inventories/homelab/group_vars/all.yml", "ansible.cfg", "site.yml"])
def test_non_play_reasons_still_mean_every_host(repo, extra):
    base_hosts(repo, "'all:!puppet_era'")
    s = scope(repo, ROLE, extra)
    assert s.everything and s.narrow is None


def test_a_templated_pattern_is_not_resolved(repo):
    base_hosts(repo, "'{{ target }}'")
    s = scope(repo, ROLE)
    assert s.everything and s.narrow is None


def test_plain_scopes_have_no_narrow(repo):
    assert scope(repo, "roles/klipper_extras/tasks/main.yml").narrow is None
    assert scope(repo, "README.md").narrow is None


# ---- Ansible resolves the patterns (real ansible-playbook) ------------------------------------------

@pytest.fixture
def inventories(tmp_path):
    # fleet: every host is still puppet_era; homelab: none is
    (tmp_path / "fleet.yml").write_text(textwrap.dedent("""
        all:
          children:
            puppet_era:
              children:
                macs: {hosts: {mac-1: {}, mac-2: {}}}
                linux: {hosts: {nuc-1: {}}}
            macos_build: {hosts: {mac-2: {}}}
    """))
    (tmp_path / "homelab.yml").write_text(textwrap.dedent("""
        all:
          children:
            kiosk: {hosts: {office-kiosk: {}}}
            dns: {hosts: {dns-1: {}, dns-2: {}}}
            canary: {hosts: {dns-1: {}, office-kiosk: {}}}
    """))
    return AnsibleRunner(tmp_path, "BUSY", echo=lambda line: None)


@pytest.mark.parametrize("inv,patterns,hosts", [
    # the #120 case: the base play excludes every fleet host
    ("fleet.yml", ["all:!macos_build:!puppet_era"], []),
    ("fleet.yml", ["all:!puppet_era"], []),
    # a change that really targets fleet hosts stays in scope
    ("fleet.yml", ["all:!puppet_era", "puppet_era"], ["mac-1", "mac-2", "nuc-1"]),
    ("fleet.yml", ["macs:!macos_build"], ["mac-1"]),
    ("fleet.yml", ["all"], ["mac-1", "mac-2", "nuc-1"]),
    # the same base play in homelab keeps every host
    ("homelab.yml", ["all:!macos_build:!puppet_era"], ["dns-1", "dns-2", "office-kiosk"]),
    ("homelab.yml", ["kiosk"], ["office-kiosk"]),                       # plain group
    ("homelab.yml", ["kiosk:dns"], ["dns-1", "dns-2", "office-kiosk"]),  # union
    ("homelab.yml", ["dns:&canary"], ["dns-1"]),                         # intersection
    ("homelab.yml", ["all:!canary"], ["dns-2"]),                         # exclusion
    ("homelab.yml", ["dns-*"], ["dns-1", "dns-2"]),                      # wildcard
    ("homelab.yml", ["nosuchgroup"], []),
    # each pattern is resolved on its own: an exclusion in one doesn't apply to another
    ("homelab.yml", ["all:!kiosk", "kiosk"], ["dns-1", "dns-2", "office-kiosk"]),
    ("homelab.yml", ["dns", "kiosk", "all:!dns:!kiosk"], ["dns-1", "dns-2", "office-kiosk"]),
])
def test_ansible_resolves_play_patterns(inventories, capsys, inv, patterns, hosts):
    assert limits.resolve_hosts(inventories, inv, patterns) == hosts


def test_a_broken_inventory_does_not_resolve(inventories, tmp_path, capsys):
    (tmp_path / "fleet.yml").write_text("all: [not, an, inventory\n")
    assert limits.resolve_hosts(inventories, "fleet.yml", ["all:!puppet_era"]) is None


def test_unsafe_patterns_are_not_sent_to_ansible():
    runner = FakeRunner()
    assert limits.resolve_hosts(runner, "inv", ["{{ lookup('pipe','id') }}"]) is None
    assert limits.resolve_hosts(runner, "inv", ["@/etc/passwd"]) is None
    assert limits.resolve_hosts(runner, "inv", [f"g{i}" for i in range(limits.MAX_PATTERNS + 1)]) is None
    assert runner.requests == []


# ---- plan and apply -----------------------------------------------------------------------------------

@pytest.fixture
def env(repo):
    (repo / "ferry.yaml").write_text((repo / "ferry.yaml").read_text() + "  min_approvals: 0\n")
    base_hosts(repo, "'all:!macos_build:!puppet_era'")
    cfg = config.load(repo / "ferry.yaml")
    vcs = FakeVCS()
    locks = MemoryLocks()
    red = Redactor(cfg.redact.patterns, cfg.redact.env_vars, cfg.redact.sensitive_paths, environ={})

    def make(*runs):
        runner = FakeRunner(*runs)
        return Engine(cfg, repo, runner, vcs, locks, red, lambda: NOW), runner

    return vcs, locks, cfg, make


def plan_run(hosts=("dns-1",)):
    evs = [ev_result(h, "Write chrony.conf", "changed", role="chrony") for h in hosts]
    return (evs + [ev_stats(**{h: stats(ok=3, changed=1) for h in hosts})], 0)


def test_no_host_matched_is_a_noop_plan_without_lock_or_apply(env):
    vcs, locks, cfg, make = env
    vcs.add_cr(1, SHA, files=[ROLE])
    eng, runner = make(resolve_run([], []))
    out = eng.plan(1, SHA, "pip")
    assert out.ok
    [req] = runner.requests  # only the resolution ran; no check-mode run of the playbook
    assert req.playbook.endswith("resolve_limit.yml") and req.check and req.limit is None
    meta = out.extra
    assert meta["noop"] and meta["clean"] and meta["resolved_empty"]
    assert locks.get("homelab") is None
    body = vcs.notes[1][-1].body
    assert "no host" in body and "all:!macos_build:!puppet_era" in body
    assert nothing_to_apply(render.trusted_marker(body)[1], SHA, cfg.digest())
    # a named apply runs nothing and passes (not "scope differs")
    eng, runner = make()
    out = eng.apply(1, SHA, "james", "homelab")
    assert out.ok, out.reasons
    assert runner.requests == [] and "Nothing to apply" in vcs.notes[1][-1].body


def test_no_host_matched_does_not_wait_on_another_mrs_lock(env):
    vcs, locks, _, make = env
    locks.try_acquire(new_lock("homelab", 2, SHA, "james"))
    vcs.add_cr(1, SHA, files=[ROLE])
    eng, _ = make(resolve_run([], []))
    out = eng.plan(1, SHA, "pip")
    assert out.ok and out.extra["noop"]
    assert locks.get("homelab").holder == 2


def test_hosts_matched_plans_as_before(env):
    vcs, locks, _, make = env
    vcs.add_cr(1, SHA, files=[ROLE])
    eng, runner = make(resolve_run(["dns-1"], ["dns-1"]), plan_run())
    out = eng.plan(1, SHA, "pip")
    assert out.ok and not out.extra["noop"] and "resolved_empty" not in out.extra
    resolve_req, plan_req = runner.requests
    assert plan_req.limit is None and plan_req.check
    assert locks.get("homelab").holder == 1
    eng, runner = make(plan_run())
    assert eng.apply(1, SHA, "james").ok
    [req] = runner.requests
    assert req.limit is None and not req.check


def test_a_failed_resolution_plans_every_host(env):
    vcs, _, _, make = env
    vcs.add_cr(1, SHA, files=[ROLE])
    eng, runner = make(resolve_run([], [], rc=4), plan_run())
    out = eng.plan(1, SHA, "pip")
    assert out.ok and not out.extra["noop"]
    assert len(runner.requests) == 2 and runner.requests[1].limit is None


def test_a_forged_resolved_empty_marker_is_not_applied_as_noop_for_another_scope(env):
    vcs, _, _, make = env
    vcs.add_cr(1, SHA, files=[ROLE])
    eng, _ = make(resolve_run([], []))
    assert eng.plan(1, SHA, "pip").extra["resolved_empty"]
    # the change now also touches group_vars/all: the static scope is no longer narrowable
    vcs.files[1] = [ROLE, "inventories/homelab/group_vars/all.yml"]
    eng, runner = make()
    out = eng.apply(1, SHA, "james", "homelab")
    assert not out.ok and any("scope differs" in r for r in out.reasons)
    assert runner.requests == []
