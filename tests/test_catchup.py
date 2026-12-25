"""#154: catch-up of hosts an apply skipped because a guard deferred them.

The service end to end (test_service.World: real git remote and Workspace, fake GitHub, canned ansible
runs): plan with one host deferred, apply (skips it), merge, then the catch-up job plans the default
branch on just that host and applies it once it's free; or records "superseded" when the default branch
moved on to something ferry never applied, "still deferred" while the guard still defers it, and counts
it as overdue after the limit. Also: a plan refused before it ran gives back the lock it took.
"""
import json

import pytest
from fakes import ev_result, ev_stats, stats
from test_github import R, pr as pr_json
from test_service import NOW, World, git

import ferry.service as service_mod
from ferry.audit import AuditSink, AuditStore, render_run
from ferry.engine import Engine
from ferry.locks import new_lock
from ferry.service import Job

UNTIL = "2027-01-15T10:00:00Z"  # NOW + 2h


def guard(host, fact):
    def e(task, status, msg=None, defer=None):
        d = {"type": "result", "host": host, "task": task, "role": "guard", "status": status, "changed": False,
             "diff": [], "msg": msg, "no_log": False, "action": "x", "play": "p"}
        if defer is not None:
            d["defer"] = defer
        return json.dumps(d)
    return [e("Collect defer reasons", "ok", defer=fact), e("Defer when anything says so", "failed",
                                                             msg="FERRY_HOST_BUSY: deferred")]


def plan_with_deferred(until=UNTIL):
    return ([ev_result("ntp-1", "Write chrony.conf", "changed", role="chrony"),
             *guard("printer-1", {"reasons": ["printing benchy.gcode"], "until": until}),
             ev_stats(**{"ntp-1": stats(ok=5, changed=1), "printer-1": stats(failures=1)})], 2)


def applied(*hosts):
    return ([*(ev_result(h, "Write chrony.conf", "changed", role="chrony") for h in hosts),
             ev_stats(**{h: stats(ok=5, changed=1) for h in hosts})], 0)


def still_deferred(until=UNTIL):
    return ([*guard("printer-1", {"reasons": ["printing big.gcode"], "until": until}),
             ev_stats(**{"printer-1": stats(failures=1)})], 2)


class Clock:
    def __init__(self, t):
        self.t = t

    def __call__(self):
        return self.t


@pytest.fixture
def world(repo, tmp_path):
    w = World(repo, tmp_path / "world", runs=())
    w.clock = Clock(NOW)
    w.svc.clock = w.clock
    store = AuditStore(tmp_path / "audit.db", key=b"k")
    w.svc.audit = AuditSink(store, "https://ferry.example/audit", "acme/ansible")
    w.merged = False
    w.gh.routes[("GET", f"{R}/pulls/1")] = lambda q, d: (200, pr_json(
        number=1, sha=w.sha, state="closed" if (w.closed or w.merged) else "open", merged=w.merged))
    return w


def plan_and_apply(w):
    w.runner.queue += [plan_with_deferred(), applied("ntp-1")]
    w.deliver("pull_request", w.pr_event())
    [plan] = w.drain()
    assert plan["ok"], plan
    w.reviews.append({"user": {"login": "james"}, "state": "APPROVED", "commit_id": w.sha})
    w.deliver("issue_comment", w.comment_event("/ferry apply"))
    [ap] = w.drain()
    assert ap["ok"], ap
    assert w.runner.requests[-1].limit.endswith(",!printer-1")
    [row] = w.svc.state.defer_rows("homelab")
    assert row["host"] == "printer-1" and row["state"] == "merge" and row["pr"] == 1
    assert row["reasons"] == ["printing benchy.gcode"] and row["until"] == UNTIL and row["run_id"]
    return row


def merge(w, sha=None):
    """PR 1 merges (fast-forward): main is exactly what ferry applied."""
    git(w.tmp / "remote.git", "update-ref", "refs/heads/main", sha or w.sha)
    w.merged = True


def notes(w):
    return [c["body"] for c in w.comments if "ferry catch-up" in c["body"]]


def test_nothing_is_caught_up_before_the_merge(world):
    plan_and_apply(world)
    assert world.svc.catchup_tick() == []  # still open: wait for the merge
    assert world.svc.state.defer_rows()[0]["state"] == "merge"


def test_catch_up_applies_the_host_once_its_deferral_clears(world):
    row = plan_and_apply(world)
    merge(world)
    world.runner.queue += [applied("printer-1"), applied("printer-1")]  # plan clean, then apply
    assert world.svc.catchup_tick() == ["homelab"]
    assert world.svc.state.defer_rows()[0]["state"] == "pending"
    [res] = world.drain()
    assert res["ok"] and res["applied"] == ["printer-1"], res
    plan_req, apply_req = world.runner.requests[-2:]
    assert plan_req.check is True and apply_req.check is False
    assert plan_req.limit == apply_req.limit == "printer-1"
    checkout, _ = world.envs[-1]
    assert checkout.name == "main"
    assert world.svc.state.defer_rows() == []
    assert world.locks.get("homelab") is None  # the catch-up's lock is given back
    # The skipping run's audit page has it, linking the catch-up's own runs; the MR has a short note.
    ups = world.svc.audit.store.followups(row["run_id"])
    assert [u["outcome"] for u in ups] == ["applied"] and ups[0]["hosts"] == ["printer-1"] and ups[0]["intact"]
    rec = json.loads(world.svc.audit.store.get(ups[0]["run"]).data)
    assert rec["action"] == "catch-up apply" and rec["catchup_of"] == row["run_id"] and rec["change"] == 1
    page = render_run(world.svc.audit.store.get(row["run_id"]), "/audit", ups)
    assert "Catch-up of deferred hosts" in page and "caught up" in page and ups[0]["run"] in page
    [note] = notes(world)
    assert "applied `printer-1`" in note and row["run_id"] in note
    assert 'ferry_catchups_total{outcome="applied"} 1' in world.svc.render_metrics()


def test_still_deferred_waits_for_its_eta(world):
    row = plan_and_apply(world)
    merge(world)
    later = "2027-01-15T12:00:00Z"
    world.runner.queue += [still_deferred(later)]
    world.svc.catchup_tick()
    [res] = world.drain()
    assert res["deferred"] == ["printer-1"] and res["applied"] == []
    [left] = world.svc.state.defer_rows()
    assert left["state"] == "pending" and left["until"] == later and left["reasons"] == ["printing big.gcode"]
    assert left["next_check"] == NOW + 4 * 3600  # re-checked at the new ETA, not before
    assert world.svc.catchup_tick() == []
    assert [u["outcome"] for u in world.svc.audit.store.followups(row["run_id"])] == ["deferred"]
    assert notes(world) == []  # still waiting is on the audit page only, not on the MR
    world.clock.t = NOW + 4 * 3600
    world.runner.queue += [applied("printer-1"), applied("printer-1")]
    assert world.svc.catchup_tick() == ["homelab"]
    [res] = world.drain()
    assert res["applied"] == ["printer-1"] and world.svc.state.defer_rows() == []


def test_no_eta_is_rechecked_on_the_interval(world):
    plan_and_apply(world)
    merge(world)
    world.runner.queue += [still_deferred(None)]
    world.svc.catchup_tick()
    world.drain()
    [left] = world.svc.state.defer_rows()
    assert left["next_check"] == NOW + 15 * 60


def test_superseded_when_main_moved_on(world, repo):
    row = plan_and_apply(world)
    # Someone else's commit lands on main after PR 1: ferry never planned it against printer-1.
    git(repo, "checkout", "-q", "feature")
    (repo / "README.md").write_text("later\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "later")
    bare = world.tmp / "remote.git"
    git(bare, "fetch", "-q", str(repo), "feature:refs/heads/main", "--force")
    world.merged = True
    n = len(world.runner.requests)
    world.svc.catchup_tick()
    [res] = world.drain()
    assert res["superseded"] == ["printer-1"]
    assert len(world.runner.requests) == n  # nothing ran
    assert world.svc.state.defer_rows() == []
    assert [u["outcome"] for u in world.svc.audit.store.followups(row["run_id"])] == ["superseded"]
    [note] = notes(world)
    assert "not caught up" in note and "next change" in note


def test_a_newer_applied_commit_still_counts(world):
    """main = a later change ferry applied cleanly (not PR 1's head): catch-up applies main."""
    plan_and_apply(world)
    newer = "1" * 40
    hist = world.svc.state.applied_get("homelab")["history"]
    tree = git(world.tmp / "remote.git", "rev-parse", f"{world.sha}^{{tree}}")
    world.svc.state.applied_put("homelab", {"history": [{"sha": newer, "tree": tree, "pr": 2, "at": NOW}] + hist})
    merge(world)
    world.runner.queue += [applied("printer-1"), applied("printer-1")]
    world.svc.catchup_tick()
    [res] = world.drain()
    assert res["applied"] == ["printer-1"]


def test_closed_unmerged_drops_the_host(world):
    row = plan_and_apply(world)
    world.closed = True
    assert world.svc.catchup_tick() == []
    assert world.svc.state.defer_rows() == []
    assert [u["outcome"] for u in world.svc.audit.store.followups(row["run_id"])] == ["not_merged"]


def test_a_later_apply_of_the_host_covers_it(world):
    row = plan_and_apply(world)
    # Another change's apply ran printer-1 cleanly: nothing left to catch up.
    out = type("O", (), {"run": None, "ok": True, "extra": {}})()
    from ferry.results import parse_events
    out.run = parse_events(applied("printer-1")[0], "FERRY_HOST_BUSY", rc=0)
    world.svc._track_deferred(Job("apply", 2, "2" * 40, "james"), "homelab", out, {}, world.tmp)
    assert world.svc.state.defer_rows() == []
    assert [u["outcome"] for u in world.svc.audit.store.followups(row["run_id"])] == ["covered"]


def test_overdue_after_the_limit(world):
    plan_and_apply(world)
    m = world.svc.render_metrics()
    assert "ferry_deferred_hosts_pending 1" in m and "ferry_deferred_hosts_overdue 0" in m
    world.clock.t = NOW + 25 * 3600
    m = world.svc.render_metrics()
    assert "ferry_deferred_hosts_overdue 1" in m
    world.svc.settings.catchup_overdue_hours = 48
    assert world.svc.overdue_hosts() == []


def test_catch_up_waits_for_a_held_lock(world):
    plan_and_apply(world)
    merge(world)
    from ferry.locks import new_lock
    world.locks.release("homelab", 1)  # PR 1's close event
    world.locks.try_acquire(new_lock("homelab", 7, "x" * 40, "someone"))
    world.gh.routes[("GET", f"{R}/pulls/7")] = lambda q, d: (200, pr_json(number=7, sha="x" * 40))  # open
    n = len(world.runner.requests)
    world.svc.catchup_tick()
    [res] = world.drain()
    assert res["skipped"] == "inventory locked" and len(world.runner.requests) == n
    assert world.svc.state.defer_rows()[0]["next_check"] == NOW + 15 * 60
    assert world.locks.get("homelab").holder == 7


def test_catch_up_respects_apply_switched_off(world, tmp_path):
    plan_and_apply(world)
    merge(world)
    world.svc.settings.allow_commands = ("plan",)
    n = len(world.runner.requests)
    world.svc.catchup_tick()
    [res] = world.drain()
    assert res["skipped"] == "apply disabled" and len(world.runner.requests) == n


def test_catch_up_plan_not_clean_retries(world):
    row = plan_and_apply(world)
    merge(world)
    world.runner.queue += [([ev_result("printer-1", "Write chrony.conf", "failed", role="chrony", msg="boom"),
                             ev_stats(**{"printer-1": stats(failures=1)})], 2)]
    world.svc.catchup_tick()
    [res] = world.drain()
    assert res["not_clean"] == ["printer-1"]
    assert world.svc.state.defer_rows()[0]["next_check"] == NOW + 15 * 60
    assert [u["outcome"] for u in world.svc.audit.store.followups(row["run_id"])] == ["not_clean"]


def test_a_queued_catch_up_is_not_queued_twice(world):
    plan_and_apply(world)
    merge(world)
    assert world.svc.catchup_tick() == ["homelab"]
    assert world.svc.catchup_tick() == []
    assert world.svc.jobs.qsize() == 1


def _catchup_rollups(world, row):
    ups = world.svc.audit.store.followups(row["run_id"])
    rec = json.loads(world.svc.audit.store.get(ups[-1]["run"]).data)
    return rec["rollup"]


def test_catch_up_changes_are_expected(world):
    """#158: a catch-up applies the original run's approved change set: its changes are expected, and
    the roll-up says what it is a catch-up of."""
    world.gh.routes[("GET", f"{R}/pulls/1")] = lambda q, d: (200, {**pr_json(
        number=1, sha=world.sha, state="closed" if world.merged else "open", merged=world.merged),
        "body": "Chrony everywhere.\n\nferry-expect: roles=chrony"})
    row = plan_and_apply(world)
    assert row["expect"] == {"hosts": ["ntp-1"], "roles": ["chrony"]}, row  # the original run's expected set
    merge(world)
    world.runner.queue += [applied("printer-1"), applied("printer-1")]
    world.svc.catchup_tick()
    [res] = world.drain()
    assert res["applied"] == ["printer-1"], res
    rollup = _catchup_rollups(world, row)
    assert f"Expected (catch-up of {row['run_id']})" in rollup
    assert "Nothing: only what you expected." in rollup and "(unexpected)" not in rollup


def test_catch_up_of_a_row_from_before_0_17_expects_its_hosts(world):
    """#158: a deferred row recorded before the expectation was kept: the host itself is expected."""
    row = plan_and_apply(world)
    row.pop("expect")
    world.svc.state.defer_put(row)
    merge(world)
    world.runner.queue += [applied("printer-1"), applied("printer-1")]
    world.svc.catchup_tick()
    world.drain()
    rollup = _catchup_rollups(world, row)
    assert "Nothing: only what you expected." in rollup and "hosts printer-1" in rollup


def test_a_running_catch_up_is_not_queued_again(world, monkeypatch):
    """#159: a tick while the catch-up job runs (its rows still pending and due) queues nothing; once it
    ends, the inventory can be queued again."""
    plan_and_apply(world)
    merge(world)
    world.runner.queue += [applied("printer-1"), applied("printer-1")]
    assert world.svc.catchup_tick() == ["homelab"]
    ticks = []
    real = world.runner.run

    def run(req):
        ticks.append(world.svc.catchup_tick())  # the scheduler's thread, mid-job
        return real(req)

    monkeypatch.setattr(world.runner, "run", run)
    [res] = world.drain()
    assert res["applied"] == ["printer-1"], res
    assert ticks == [[], []] and world.svc.jobs.qsize() == 0
    assert world.svc._catchup_queued == set()


def test_state_survives_a_restart(tmp_path):
    from ferry.state import SQLiteState
    s = SQLiteState(tmp_path / "s.db")
    s.defer_put({"inventory": "i", "host": "h", "state": "merge", "pr": 1})
    s.applied_put("i", {"history": [{"sha": "a"}]})
    s2 = SQLiteState(tmp_path / "s.db")
    assert s2.defer_rows() == [{"inventory": "i", "host": "h", "state": "merge", "pr": 1}]
    assert s2.applied_get("i") == {"history": [{"sha": "a"}]}
    s2.defer_drop("i", "h")
    assert s2.defer_rows("i") == []


# ---- a refused plan gives back the lock it took (found in the #154 spike) --------------------------

def test_a_plan_refused_by_policy_releases_its_lock(world, monkeypatch):
    monkeypatch.setattr(Engine, "policy_check", lambda self: ["roles/x.yml:1: `check_mode: false` outside ..."])
    world.deliver("pull_request", world.pr_event())
    [plan] = world.drain()
    assert not plan["ok"] and "policy check failed" in world.comments[-1]["body"]
    assert world.locks.get("homelab") is None


def test_a_refused_plan_keeps_a_lock_the_pr_already_held(world, monkeypatch):
    world.runner.queue += [plan_with_deferred()]
    world.deliver("pull_request", world.pr_event())
    world.drain()
    assert world.locks.get("homelab").holder == 1
    monkeypatch.setattr(Engine, "policy_check", lambda self: ["nope"])
    world.deliver("issue_comment", world.comment_event("/ferry plan"))
    [plan] = world.drain()
    assert not plan["ok"]
    assert world.locks.get("homelab").holder == 1  # held from the earlier plan: not this refusal's to drop


def _three_inventories(repo):
    text = (repo / "ferry.yaml").read_text()
    text = text.replace(
        "- {name: homelab, path: inventories/homelab}",
        "- {name: homelab, path: inventories/homelab}\n"
        "  - {name: edge, path: inventories/homelab}\n"
        "  - {name: lab, path: inventories/homelab}",
    )
    (repo / "ferry.yaml").write_text(text)


def test_policy_refusal_preserves_locks_skips_credentials_and_frees_a_later_plan(repo, tmp_path, monkeypatch):
    """#84: policy refusal is before locks and credentials. A foreign lock, a missing holder, and a
    free inventory stay as they are; the refusal is still reported; another PR can then plan the free one."""
    _three_inventories(repo)
    world = World(repo, tmp_path / "policy-locks", runs=())
    world.locks.try_acquire(new_lock("homelab", 7, "c" * 40, "pip"))
    world.gh.routes[("GET", f"{R}/pulls/7")] = pr_json(number=7, sha="c" * 40)
    world.locks.try_acquire(new_lock("edge", 99, "d" * 40, "gone"))  # no PR route: the holder is missing
    assert world.locks.get("lab") is None
    statuses = []
    world.gh.routes[("POST", f"{R}/statuses/{world.sha}")] = lambda q, d: (statuses.append(d), (201, d))[1]
    world.svc.settings.commit_status = True
    minted = []
    real_creds = service_mod.job_credentials

    def spy(*a, **k):
        minted.append(True)
        return real_creds(*a, **k)

    monkeypatch.setattr(service_mod, "job_credentials", spy)
    real_policy = Engine.policy_check
    monkeypatch.setattr(Engine, "policy_check", lambda self: ["roles/x.yml:1: `check_mode: false` outside ..."])
    world.deliver("pull_request", world.pr_event())
    [plan] = world.drain()
    assert not plan["ok"] and set(plan["inventories"]) == {"homelab", "edge", "lab"}
    assert all(not o["ok"] and o["reasons"][0] == "policy check failed:" for o in plan["inventories"].values())
    assert minted == []
    assert world.locks.get("homelab").holder == 7
    assert world.locks.get("edge").holder == 99
    assert world.locks.get("lab") is None
    bodies = [c["body"] for c in world.comments]
    assert all(any("policy check failed" in b and f"`{inv}`" in b for b in bodies) for inv in ("homelab", "edge", "lab"))
    refused = [(s["context"], s["state"], s["description"]) for s in statuses]
    assert ("ferry/plan: homelab", "failure", "plan refused") in refused
    assert ("ferry/plan: edge", "failure", "plan refused") in refused
    assert ("ferry/plan: lab", "failure", "plan refused") in refused

    # The free inventory can be planned by another PR; the other locks stay put.
    monkeypatch.setattr(Engine, "policy_check", real_policy)
    git(world.tmp / "remote.git", "update-ref", "refs/pull/2/head", world.sha)
    world.gh.routes[("GET", f"{R}/pulls/2")] = lambda q, d: (200, pr_json(number=2, sha=world.sha))
    world.gh.routes[("GET", f"{R}/pulls/2/files")] = [{"filename": "inventories/homelab/host_vars/ntp-1.yml"}]
    world.comments2 = []
    world.gh.routes[("GET", f"{R}/issues/2/comments")] = lambda q, d: (200, world.comments2)
    world.gh.routes[("POST", f"{R}/issues/2/comments")] = lambda q, d: (
        world.comments2.append({"id": 1, "user": {"login": "ferry-acme[bot]"}, "body": d["body"]}), (201, world.comments2[-1]))[1]
    later = world.svc.run_job(Job("plan", 2, world.sha, "james", inventory="lab"))
    assert later["ok"], later
    assert world.locks.get("lab").holder == 2
    assert world.locks.get("homelab").holder == 7
    assert world.locks.get("edge").holder == 99
    assert minted  # a normal plan still fetches credentials
