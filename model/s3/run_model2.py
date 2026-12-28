import sys, time
from model2 import *
ALL = frozenset(MENDS); CAP = 1_500_000
def one(name, on, lim, n=2, cap=CAP, show=True):
    t = time.time(); f, s, d = bfs(n, on, lim, cap)
    print(f"## {name} | {n} copies, {tuple(lim)}: {s} states, {d}, {time.time()-t:.0f} s")
    for k, p in sorted(f.items()):
        print(f"  BROKEN {k[0]} ({k[1] or '-'}), {len(p)} steps")
        if show:
            for x in p: print("     ", x)
    sys.stdout.flush()
#              crash slow susp gone ticks hooks runs orph stat
SETS = [L(0,0,0,0,5,0,2), L(1,0,0,0,5,0,2), L(0,1,0,0,4,0,1), L(0,2,0,0,4,0,1), L(0,1,0,0,4,1,1), L(0,0,1,0,5,0,2),
        L(0,0,0,0,5,0,2,1), L(1,0,0,0,5,0,2,1), L(0,0,1,0,5,0,2,1), L(0,0,0,1,3,1,0)]
m = sys.argv[1]
if m == "design":
    for lim in SETS: one("design of posts 63-68", E, lim)
if m == "all":
    for lim in SETS: one("with the mends", ALL, lim)
    for lim in (L(0,0,0,0,5,0,1), L(0,1,0,0,4,0,1), L(1,0,0,0,5,0,1,1)): one("with the mends", ALL, lim, n=3)
if m == "each":
    P = {"reread": L(0,1,0,0,4,0,1), "saveid": L(0,2,0,0,2,2,0), "dup": L(0,1,0,0,3,1,1), "cert": L(0,0,0,0,5,0,2), "alive": L(0,0,1,0,5,0,2),
         "missing": L(0,0,0,1,3,1,0), "recfirst": L(0,0,0,0,5,0,1), "read": L(0,1,0,0,4,0,1), "own": L(0,0,0,0,5,0,1), "look": L(0,0,0,0,5,0,1),
         "list": L(0,0,0,0,5,0,1), "block": L(1,0,0,0,5,0,2,1), "blockcut": L(0,0,0,0,5,0,2,1), "hold": L(0,0,0,0,5,0,1,0,1)}
    for k in MENDS: one(f"all but '{k}'", ALL - {k}, P[k], n=3 if k == "list" else 2)
if m == "try":
    one("mends + early", ALL | {"early"}, L(0,1,0,0,4,0,1)); one("mends + early", ALL | {"early"}, L(1,0,0,0,5,0,2,1)); one("mends + early", ALL | {"early"}, L(0,0,0,0,5,0,3), n=2)
    one("mends, but signed after the save", ALL | {"certlate"}, L(0,0,0,0,5,0,2))
    one("mends, but the new owner writes runs/<id> too", ALL | {"trap"}, L(0,0,0,0,5,0,1))
    one("mends, with statuses", ALL, L(0,0,0,0,5,0,1,0,1))
if m == "walk":
    lim = L(2,3,1,0,9,2,3,1); on = E if sys.argv[2] == "0" else ALL
    t = time.time(); c, ev = walk(3, on, lim, int(sys.argv[3]), 90, 11)
    print(f"## {sys.argv[3]} random runs, up to 90 steps, 3 copies, {tuple(lim)}, {'mends' if on else 'design'}: {c or 'nothing broken'}\n   what happened in them: {ev} ({time.time()-t:.0f} s)")
