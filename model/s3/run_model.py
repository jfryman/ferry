import sys, time
from model import *
# lim: crashes, slow or lost answers, suspends, state object gone, ticks, deliveries, epochs that may start a run
def show(found):
    for k, p in sorted(found.items()):
        print(f"  BROKEN {k[0]} ({k[1] or '-'}), {len(p)} steps")
        for x in p: print("     ", x)
ALL = frozenset(MENDS)
def one(name, on, lim, depth=99, n=2, cap=1_500_000):
    t = time.time(); f, s, d, full = bfs(n, on, lim, depth, cap)
    print(f"## {name}: {s} states, {d}, {time.time()-t:.0f} s"); show(f); sys.stdout.flush(); return f
if sys.argv[1] == "design":
    for lim in ((0,1,0,0,4,1,1), (0,0,0,0,5,0,2), (1,0,0,0,5,0,2), (0,0,1,0,5,0,2), (0,2,0,0,3,2,0), (0,0,0,1,3,1,0), (0,1,0,0,4,0,1)):
        one(f"the design as written, limits {lim}", frozenset(), lim, cap=2_500_000)
if sys.argv[1] == "each":
    L = {"epoch": (0,0,0,0,3,1,0), "reread": (0,1,0,0,3,1,1), "saveid": (1,2,0,0,4,2,1), "dup": (1,1,0,0,4,1,1),
         "comment": (1,0,0,0,5,0,2), "finish": (0,1,0,0,4,1,2), "cert": (0,0,0,0,5,0,2), "missing": (1,0,0,1,4,1,1),
         "bounded": (1,0,0,0,6,0,2), "alive": (0,0,1,0,6,0,2)}
    for m in MENDS: one(f"all mends but '{m}'", ALL - {m}, L[m], n=3 if m == "epoch" else 2)
if sys.argv[1] == "all":
    for lim in ((0,1,0,0,4,1,1), (0,0,0,0,6,0,3), (1,0,0,0,5,0,2), (0,0,1,0,6,0,2), (0,2,0,0,3,2,0), (1,0,0,1,4,1,1), (1,1,1,1,6,1,2)):
        one(f"all mends, limits {lim}", ALL, lim, cap=2_500_000)
    one("all mends, three copies, limits (0,0,0,0,4,1,1)", ALL, (0,0,0,0,4,1,1), n=3, cap=2_500_000)
if sys.argv[1] == "walk":
    for name, on in [("the design as written", frozenset()), ("all mends", ALL)][int(sys.argv[3]):][:1]:
        t = time.time(); f, c = walk(3, on, (2,3,1,1,9,2,3), int(sys.argv[2]), 80, 7)
        print(f"## {sys.argv[2]} random runs of up to 80 steps, three copies, {name}: {c or 'nothing broken'} ({time.time()-t:.0f} s)")
