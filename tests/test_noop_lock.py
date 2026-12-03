"""#123: a plan that reaches no host in an inventory doesn't need, take or keep that inventory's lock.

Under `ferry serve` the lock used to be taken for every inventory before scoping, so a no-host plan
(e.g. `fleet` on a base-role MR, #120) held it until the MR merged or closed and refused other MRs'
plans. The invariant stays: a plan that reaches hosts takes the lock, and apply needs a current plan.
"""
from fakes import resolve_run
from ferry.locks import new_lock
from test_scope_patterns import NOW, ROLE, SHA, base_hosts, env, plan_run  # noqa: F401 (fixture)
from test_service import R, World, clean_run

HOST = "inventories/homelab/host_vars/dns-1.yml"  # a real change: reaches dns-1
SHA2 = "d00d" + "0" * 36


# ---- engine --------------------------------------------------------------------------------------

def test_a_no_host_plan_releases_the_lock_its_mr_held(env):
    # serve takes the lock before scoping; the no-host plan gives it back
    vcs, locks, _, make = env
    vcs.add_cr(1, SHA, files=[ROLE])
    locks.try_acquire(new_lock("homelab", 1, SHA, "pip"))
    eng, _ = make(resolve_run([], []))
    out = eng.plan(1, SHA, "pip")
    assert out.ok and out.extra["noop"] and out.extra["resolved_empty"]
    assert locks.get("homelab") is None


def test_a_statically_empty_plan_releases_the_lock_too(env):
    vcs, locks, _, make = env
    vcs.add_cr(1, SHA, files=["README.md"])
    locks.try_acquire(new_lock("homelab", 1, SHA, "pip"))
    eng, runner = make()
    out = eng.plan(1, SHA, "pip")
    assert out.ok and out.extra["noop"] and runner.requests == []
    assert locks.get("homelab") is None


def test_a_no_host_plan_never_releases_another_mrs_lock(env):
    vcs, locks, _, make = env
    locks.try_acquire(new_lock("homelab", 2, SHA, "james"))
    vcs.add_cr(1, SHA, files=[ROLE])
    eng, _ = make(resolve_run([], []))
    assert eng.plan(1, SHA, "pip").extra["noop"]
    assert locks.get("homelab").holder == 2


def test_race_no_host_mr_then_real_mr_the_real_one_gets_the_lock(env):
    vcs, locks, _, make = env
    vcs.add_cr(1, SHA, files=[ROLE])   # A: base role, reaches no host here
    vcs.add_cr(2, SHA2, files=[HOST])  # B: a real change
    locks.try_acquire(new_lock("homelab", 1, SHA, "pip"))  # serve's pre-lock for A
    eng, _ = make(resolve_run([], []))
    assert eng.plan(1, SHA, "pip").extra["noop"]
    eng, _ = make(plan_run())
    out = eng.plan(2, SHA2, "pip")
    assert out.ok and not out.extra["noop"], out.reasons
    assert locks.get("homelab").holder == 2


def test_race_real_mr_first_then_no_host_mr_both_plan(env):
    vcs, locks, _, make = env
    vcs.add_cr(1, SHA, files=[ROLE])
    vcs.add_cr(2, SHA2, files=[HOST])
    eng, _ = make(plan_run())
    assert eng.plan(2, SHA2, "pip").ok
    eng, _ = make(resolve_run([], []))
    out = eng.plan(1, SHA, "pip")
    assert out.ok and out.extra["noop"]
    assert locks.get("homelab").holder == 2


def test_a_no_host_mr_repushed_to_reach_hosts_waits_for_the_lock(env):
    vcs, locks, _, make = env
    vcs.add_cr(1, SHA, files=[ROLE])
    vcs.add_cr(2, SHA2, files=[HOST])
    eng, _ = make(resolve_run([], []))
    assert eng.plan(1, SHA, "pip").extra["noop"]
    eng, _ = make(plan_run())
    assert eng.plan(2, SHA2, "pip").ok  # B holds homelab
    # A is pushed again, now reaching dns-1: it waits for B like any other plan
    new = "e" * 40
    vcs.add_cr(1, new, files=[ROLE, HOST])
    eng, runner = make(resolve_run(["dns-1"], ["dns-1"]), plan_run())
    out = eng.plan(1, new, "pip")
    assert not out.ok and "locked by !2" in " ".join(out.reasons)
    assert locks.get("homelab").holder == 2
    # ... and A's apply is refused: its only plan is the no-host one, for the old head
    eng, runner = make()
    out = eng.apply(1, new, "james", "homelab")
    assert not out.ok and runner.requests == []
    # once B is done, A's plan takes the lock as normal
    locks.release("homelab", 2)
    eng, _ = make(resolve_run(["dns-1"], ["dns-1"]), plan_run())
    out = eng.plan(1, new, "pip")
    assert out.ok and not out.extra["noop"]
    assert locks.get("homelab").holder == 1


def test_a_real_plan_then_a_no_host_push_gives_the_lock_back(env):
    vcs, locks, _, make = env
    vcs.add_cr(1, SHA, files=[HOST])
    eng, _ = make(plan_run())
    assert eng.plan(1, SHA, "pip").ok and locks.get("homelab").holder == 1
    vcs.add_cr(1, SHA2, files=[ROLE])  # pushed: the host change is reverted, only the base role is left
    eng, _ = make(resolve_run([], []))
    assert eng.plan(1, SHA2, "pip").extra["noop"]
    assert locks.get("homelab") is None
    # the old real plan can't be applied: it's for another head
    eng, runner = make()
    out = eng.apply(1, SHA, "james", "homelab")
    assert not out.ok and runner.requests == []


# ---- serve ---------------------------------------------------------------------------------------

def _world(repo, tmp_path, files, runs):
    base_hosts(repo, "'all:!macos_build:!puppet_era'")
    w = World(repo, tmp_path / "world", runs=runs)
    w.gh.routes[("GET", f"{R}/pulls/1/files")] = [{"filename": f} for f in files]
    return w


def _other_mr_holds_homelab(w):
    w.locks.try_acquire(new_lock("homelab", 7, "c" * 40, "pip"))
    w.gh.routes[("GET", f"{R}/pulls/7")] = __import__("test_service").pr_json(number=7, sha="c" * 40)


def test_serve_a_no_host_plan_leaves_no_lock(repo, tmp_path):
    w = _world(repo, tmp_path, [ROLE], (resolve_run([], []),))
    w.deliver("issue_comment", w.comment_event("/ferry plan"))
    [r] = w.drain()
    assert r["ok"], r
    assert w.locks.get("homelab") is None
    assert "no host" in w.comments[-1]["body"]


def test_serve_a_no_host_plan_is_not_refused_by_another_mrs_lock(repo, tmp_path):
    w = _world(repo, tmp_path, [ROLE], (resolve_run([], []),))
    _other_mr_holds_homelab(w)
    w.deliver("issue_comment", w.comment_event("/ferry plan"))
    [r] = w.drain()
    assert r["ok"], r
    assert "locked by" not in w.comments[-1]["body"]
    assert w.locks.get("homelab").holder == 7


def test_serve_a_statically_empty_plan_is_not_refused_by_another_mrs_lock(repo, tmp_path):
    w = _world(repo, tmp_path, ["README.md"], ())
    _other_mr_holds_homelab(w)
    w.deliver("issue_comment", w.comment_event("/ferry plan"))
    [r] = w.drain()
    assert r["ok"], r
    assert w.locks.get("homelab").holder == 7 and w.runner.requests == []


def test_serve_resolves_once_and_mints_no_credentials_for_a_refused_plan(repo, tmp_path, monkeypatch):
    # reaches hosts, another MR holds the lock: refused before credentials, as before
    w = _world(repo, tmp_path, [ROLE], (resolve_run(["dns-1"], ["dns-1"]),))
    _other_mr_holds_homelab(w)
    import ferry.service as service
    minted = []
    monkeypatch.setattr(service, "job_credentials", lambda *a, **k: minted.append(a) or (_ for _ in ()).throw(
        AssertionError("credentials minted")))
    w.deliver("issue_comment", w.comment_event("/ferry plan"))
    w.drain()
    assert minted == []
    assert "locked by !7" in w.comments[-1]["body"]
    assert w.locks.get("homelab").holder == 7
    [req] = w.runner.requests
    assert req.playbook.endswith("resolve_limit.yml")


def test_serve_a_plan_that_reaches_hosts_takes_the_lock(repo, tmp_path):
    w = _world(repo, tmp_path, [ROLE], (resolve_run(["dns-1"], ["dns-1"]), clean_run()))
    w.deliver("issue_comment", w.comment_event("/ferry plan"))
    [r] = w.drain()
    assert r["ok"], r
    assert w.locks.get("homelab").holder == 1
    # one resolution (before credentials), handed to the plan; then the check-mode run
    assert [q.playbook.endswith("resolve_limit.yml") for q in w.runner.requests] == [True, False]
