import json, subprocess, sys, threading
from pathlib import Path
from unittest.mock import Mock
import pytest
from ferry import render
from ferry.state import SQLiteState, MemoryState
from test_restart import Restartable, Killed, kind, NOW
from test_service import World as GitHubWorld
from test_inventory_blocks import world, cutoff
OLD = Path(__file__).parents[1] / "old/src"

def old(db, code):
    r = subprocess.run([sys.executable, "-c", "from ferry.state import SQLiteState\nfrom ferry.locks import SQLiteLocks, Lock\nimport json\ns=SQLiteState(%r)\n" % str(db) + code],
                       env={"PYTHONPATH": str(OLD), "PATH": "/usr/bin"}, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr[-800:]; return r.stdout

@pytest.mark.parametrize("bare", [False, True])
def test_update_from_0182_then_downgrade_then_update(kind, repo, tmp_path, bare):
    side = Restartable(kind, repo, tmp_path, two=True)
    inv = None if bare else "homelab"
    old(side.db, f"i=s.open_job(dict(action='apply',pr=1,sha={side.w.sha[:12]!r},user='pip',inventory={inv!r},started={NOW-100}))\ns.update_job(i,dict(result='running'))\n"
        "SQLiteLocks(%r).try_acquire(Lock('prod','catchup','x','schedule',1))" % str(side.db))
    side.restart()
    b = side.svc.state.blocks()
    print(kind, bare, [(x["inventory"], x["run_id"], x["deadline"]) for x in b], side.rows)
    assert {x["inventory"] for x in b} == ({"homelab", "prod"} if bare else {"homelab"})
    # downgrade: the old ferry works on the file, and the block is there again after the next update
    print(old(side.db, "i=s.open_job(dict(action='plan',pr=1,sha='abc',user='pip',inventory='homelab',started=1))\ns.update_job(i,dict(result='ok'))\nprint(len(s.jobs(50)), len(s.unfinished_jobs()))"))
    side.restart()
    assert len(side.svc.state.blocks()) == len(b)

def test_cut_off_catchup_of_0182_is_not_seen(kind, repo, tmp_path):
    side = Restartable(kind, repo, tmp_path)
    old(side.db, "SQLiteLocks(%r).try_acquire(Lock('homelab','catchup','x','schedule',1))" % str(side.db))
    side.restart()
    print("catch-up lock of the old ferry:", side.svc.locks.get("homelab").holder, "blocks:", side.svc.state.blocks())

def who(w): return w.comments if isinstance(w, GitHubWorld) else w.notes

def human(w, users):
    api = w.gh if isinstance(w, GitHubWorld) else w.gl
    w.svc.vcs.is_human = Mock(side_effect=lambda u: u in users)

@pytest.mark.parametrize("case", ["edited", "closed", "own", "twice", "stranger-spam"])
def test_who_may_release(world, case):
    w = world; human(w, {"admin", "alice", "mallory"}); cutoff(w)
    gh = isinstance(w, GitHubWorld)
    ev = (w.comment_event if gh else w.note_event)("/ferry release homelab looked")
    if case == "edited":
        if gh: ev["action"] = "edited"
        else: ev["object_attributes"]["action"] = "update"
    if case == "own":
        bot = w.svc.vcs.bot_username()
        if gh: ev["comment"]["user"]["login"] = bot
        else: ev["user"]["username"] = bot
    if case == "closed":
        cr = w.svc.vcs.get_change_request
        def closed(n):
            c = cr(n); object.__setattr__(c, "state", "closed") if hasattr(c, "state") else None; return c
        w.svc.vcs.get_change_request = closed
    if case == "stranger-spam": w.svc.vcs.can_apply = lambda u: False
    n = len(who(w))
    out = w.deliver("issue_comment" if gh else "Note Hook", ev)
    w.drain()
    left = len(w.svc.state.blocks())
    if case == "twice":
        assert left == 0
        print(w.command("/ferry release homelab looked")); w.drain()
        assert len(w.svc.state.block_audit()) == 1
    else: assert left == 1
    print(case, out, [x["body"][:160] for x in who(w)[n:]])

def test_release_and_late_result_at_once(world):
    w = world; human(w, {"admin", "alice"}); m = w.svc.inventory_blocks
    for i in range(20):
        row = cutoff(w, run_id=f"r{i}")
        errs = []
        def go(f):
            try: f()
            except Exception as e: errs.append(repr(e))
        ts = [threading.Thread(target=go, args=(f,)) for f in (lambda: m.release(row, "ferry", "late"), lambda: m.release(row, "admin", "looked"))]
        [t.start() for t in ts]; [t.join() for t in ts]
        assert w.svc.state.blocks() == [] and len(w.svc.state.block_audit()) == i + 1
        assert len(errs) == 1 and "block changed" in errs[0]

@pytest.mark.parametrize("extra,clears", [({}, True), ({"limit": "h1", "tags": ["x"], "user_limit": "h1"}, True), ({"ok": False}, False),
                                          ({"run_id": "older"}, False), ({"unsaved": ["h"]}, False), ({"killed_at_limit": None}, False)])
def test_late_results(world, extra, clears):
    w = world; row = cutoff(w)
    m = {"v": 1, "run_id": row["run_id"], "job": 23, "inventory": "homelab", "sha": w.sha, "ok": True, "killed_at_limit": False, "at": NOW, **extra}
    w.svc.vcs.post_note(1, "late\n" + render.marker("apply", m, w.svc.marker_key()))
    w.svc.inventory_blocks.reconcile()
    assert (w.svc.state.blocks() == []) == clears

def test_other_inventory_goes_on(kind, repo, tmp_path):
    side = Restartable(kind, repo, tmp_path, two=True); side.planned()
    for name, first in (("prod", True), ("homelab", False)):
        side.svc.state.block_put(dict(run_id="c-" + name, job=9, pr=7, inventory=name, sha="f" * 40, hosts=["h"], started=NOW - 9, deadline=NOW - 1, reason="x", at=NOW))
        side.say("/ferry apply"); r = side.one()
        print(kind, "blocked:", [b["inventory"] for b in side.svc.state.blocks()], {k: (v["ok"], str(v["reasons"])[:70]) for k, v in r["inventories"].items()})
        print("  said:", [b.split("<!--")[0].replace("\n", " ")[:170] for b in side.bodies()[-2:]])
        for b in side.svc.state.blocks(): side.svc.inventory_blocks.release(b, "p", "x")
        side.say("/ferry plan"); side.one()
