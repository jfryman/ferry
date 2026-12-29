"""SIGKILL at each point: the state file is copied at that moment, and the next ferry starts from the copy
(so no `except BaseException` or `finally` of the dead one counts)."""
import shutil, sqlite3
from contextlib import closing
from unittest.mock import Mock
import pytest
from test_restart import Restartable, Killed, kind, NOW
from ferry import render
from ferry.locks import SQLiteLocks
from ferry.state import SQLiteState

POINTS = {  # name -> (Ansible ran?, must the inventory be blocked afterwards?)
    "before-tracked": (False, False), "before-record": (False, False), "record-saved": (False, None),
    "in-run": (True, True), "after-ansible": (True, None), "after-post": (True, False),
    "after-result": (True, False)}

def snap(side):
    side.n = getattr(side, "n", 0) + 1; dst = side.db.with_name(f"copy{side.n}.db")
    with closing(sqlite3.connect(side.db)) as a, closing(sqlite3.connect(dst)) as b: a.backup(b)
    side.copy = dst

def die(side):
    if not getattr(side, "copy", None): snap(side)
    raise Killed

def nxt(side):
    side.db = side.copy; side.copy = None
    side.restart(recover=False)
    side.svc.inventory_blocks.recover(); side.svc.recover_unlocks(); side.svc.recover_acks()

def show(side, tag):
    b = side.svc.state.blocks()
    print(f"{tag}: blocks={[(x['inventory'], x['reason'], x['deadline']) for x in b]} running={len(side.svc.state.safety_rows('running'))} "
          f"rows={side.rows} statuses={[p['state'] + ':' + str(p.get('context') or p.get('name')).split('/')[-2] for p in side.posted[-2:]]}")
    print("   last comment:", side.bodies()[-1].split("<!--")[0].strip().replace("\n", " ")[-260:])

@pytest.mark.parametrize("two", [False, True], ids=["one", "bare-two"])
@pytest.mark.parametrize("point", list(POINTS))
def test_kill(kind, repo, tmp_path, monkeypatch, point, two):
    side = Restartable(kind, repo, tmp_path, two=two)
    side.planned()
    svc, st = side.svc, side.svc.state
    runner = side.w.runner; real_run = runner.run
    applies = lambda: [r for r in runner.requests if not r.check]
    put, upd = st.safety_put, st.update_job
    with monkeypatch.context() as m:
        if point == "before-tracked":
            m.setattr(svc.workspace, "main", lambda *a: die(side))
        elif point == "before-record":
            m.setattr(st, "safety_put", lambda k, *a: die(side) if k == "running" else put(k, *a))
        elif point == "record-saved":
            def run(req):
                if not req.check: die(side)
                return real_run(req)
            m.setattr(runner, "run", run)
        elif point == "in-run":
            def run(req):
                out = real_run(req)
                if not req.check: die(side)
                return out
            m.setattr(runner, "run", run)
        elif point == "after-ansible":
            m.setattr(svc, "_track_deferred", lambda *a: die(side))
        elif point == "after-post":
            m.setattr(st, "safety_put", lambda k, *a: die(side) if k == "result" else put(k, *a))
        elif point == "after-result":
            m.setattr(st, "safety_drop", lambda k, *a: die(side) if k == "running" else None)
        side.say("/ferry apply")
        with pytest.raises(Killed): side.one()
    n = len(applies())
    nxt(side); show(side, f"{kind} {point} {'two' if two else 'one'}")
    st = side.svc.state
    blocks = st.blocks()
    want = POINTS[point][1]
    if want: assert blocks
    # nothing starts on top while the block stands
    if blocks:
        side.say("/ferry plan"); side.one()
        side.say("/ferry apply"); r = side.one()
        assert not r["ok"] and len(applies()) == n
        print("   next apply:", str(r.get("inventories"))[:230])
        # release, killed before and after it is saved
        side.svc.vcs.is_human = Mock(return_value=True)
        side.svc.settings.executor_socket = "x"; monkeypatch.setattr("ferry.executor.idle_barrier", lambda *a, **k: True)
        inv = blocks[0]["inventory"]
        with monkeypatch.context() as m:
            m.setattr(side.svc.state, "block_release", lambda *a: die(side))
            with pytest.raises(Killed): side.say(f"/ferry release {inv} looked")
        nxt(side); assert inv in [b["inventory"] for b in side.svc.state.blocks()]
        with monkeypatch.context() as m:
            rel = side.svc.state.block_release
            m.setattr(side.svc.state, "block_release", lambda *a: (rel(*a), die(side)))
            with pytest.raises(Killed): side.say(f"/ferry release {inv} looked")
        nxt(side); assert inv not in [b["inventory"] for b in side.svc.state.blocks()]
        assert side.svc.state.block_audit()
        print("   after release:", [b["inventory"] for b in side.svc.state.blocks()])
    assert want is None or bool(blocks) == want, f"blocked={bool(blocks)}, wanted {want}"
