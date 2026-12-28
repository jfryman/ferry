"""Second pass: the design as of posts 65, 66 and 68. Same store and same three ways a PUT can end as in model.py
(that file stays as the "before"). New here:
  - a run is let finish; its copy goes on trying to save after its lease; a refused save = it stops
  - runs/<id>: create-only, no fence, written only by the copy that ran the job (REC)
  - the new owner waits, looks for runs/<id>, closes the job as "interrupted" by a save, then says so on the change
  - late results, also after a second takeover
  - lim.orph: the job limit (or a crash, or a suspend) ends ferry's run; the module on the host works on until the
    step "the module ends", which may come at once or never
  - lim.stat: the commit status as a second outward act
Left out: lease renewals, clock differences, parallel PUTs of one copy, operator runs, the plan's own validity.
"""
import random, time
from collections import deque, namedtuple
LEASE, LIMIT = 1, 2
MENDS = (
 "reread",   # own late write or an older epoch: read and save again; stop only for a higher epoch
 "saveid",   # after a lost answer compare the id of the save, not of the writer
 "dup",      # a failed save takes its row back; no answer rests on a row S3 doesn't have
 "cert",     # sign first, save "running until the certificate's end", then start; the new owner waits for that time
 "alive",    # hosts drop the sessions of a client that doesn't answer
 "missing",  # no state object: start nothing
 "recfirst", # runs/<id> before the state save, and a refused state save doesn't end the tries for runs/<id>
 "read",     # the new owner also reads the result from the marker in the comment
 "own",      # the new owner writes a comment of its own, never over the other copy's
 "look",     # the owner goes on looking for the result of an interrupted run
 "list",     # interrupted runs stand in the saved state, so the next owner looks too
 "block",    # an interrupted run blocks the inventory until a person (or its own clean result) releases it
 "blockcut", # so does a run that ferry ended at its limit
 "hold",     # after the run's deadline the old copy sets no status any more
)
TRY = ("early",     # stop waiting as soon as runs/<id> says the run ended by itself
       "certlate",  # with cert: sign after the save
       "trap")      # the new owner writes "interrupted" into runs/<id>
St = namedtuple("St", "sid epoch writer conf run res open block")
Co = namedtuple("Co", "role epoch base conf run res open block io job t frozen inc")
W = namedtuple("W", "now lease st net cos ans orph recs cm closed stat confd work nsid crash slow susp gone")
L = namedtuple("L", "crash slow susp gone ticks hooks runs orph stat", defaults=(0, 0))
E = frozenset()
# ans: (copy, rid, end|None, left|None); recs: {(rid, how)}; cm: {(rid, "ok"|"cut"|"unf")} = the run's own comment
def new(role, inc=0): return Co(role, 0, 0, E, None, E, E, E, None, None, 0, False, inc)
def start(n):
    s = St(1, 1, (0, 0), E, None, E, E, E)
    return W(0, (1, 1), s, (), (new("own")._replace(epoch=1, base=1),) + (new("idle"),) * (n - 1), (), E, E, E, E, E, E, E, 2, 0, 0, 0, 0)
def how_of(s, rid):
    for r, h in s:
        if r == rid: return h

def succ(w, on, lim):
    out = []
    def add(label, w2, bad=None): out.append((label, w2, bad))
    def setc(w, i, c, **k): return w._replace(cos=w.cos[:i] + (c,) + w.cos[i+1:], **k)
    def arrives(w, rid):
        """a result has just become visible: will anybody take it over?"""
        if rid not in w.closed or how_of(w.st.res if w.st else E, rid): return None
        if "look" in on and w.st and ("read" in on or how_of(w.recs, rid)) and (rid in w.st.open or any(c.role == "own" and c.base == w.st.sid and rid in c.open for c in w.cos)): return None
        return ("2 confirmed and forgotten", "a late result reaches nobody")
    if w.now < lim.ticks:
        n = w.now + 1
        over = frozenset(a[1] for a in w.ans if a[2] is not None and a[2] <= n)
        cos = tuple(c._replace(job=("ended", c.job[1], "cut", ("rec", "state", "post") + (("stat",) if lim.stat else ()), 0, c.job[2]))
                    if c.job and c.job[0] == "runs" and c.job[1] in over else c for c in w.cos)
        add("a tick passes" + (f", run {sorted(over)[0]} is ended at its limit" if over else ""),
            w._replace(now=n, cos=cos, ans=tuple(a for a in w.ans if a[1] not in over), orph=w.orph | over if lim.orph else w.orph))
    for rid in w.orph: add(f"the module of run {rid} ends on the host", w._replace(orph=w.orph - {rid}))
    for k, x in enumerate(w.net):
        net = w.net[:k] + w.net[k+1:]
        if x[0] == "rec":
            if how_of(w.recs, x[1]) is None:
                w2 = w._replace(net=net, recs=w.recs | {(x[1], x[2])}); add(f"late write of runs/{x[1]} lands", w2, arrives(w2, x[1]))
            else: add(None, w._replace(net=net))
        elif w.st and w.st.sid == x[1]: add(f"late write {x[2].sid} of copy {x[2].writer[0]} lands", w._replace(net=net, st=x[2]))
        else: add(None, w._replace(net=net))
    if w.gone < lim.gone and w.st: add("the state object is gone", w._replace(st=None, gone=w.gone + 1))
    for i, c in enumerate(w.cos):
        N = f"copy {i}"; mine = [a for a in w.ans if a[0] == i]
        if c.frozen:
            left = tuple((a[0], a[1], None if a[3] is None or a[3] < 0 else w.now + a[3], None) if a[0] == i else a for a in w.ans)
            job = c.job
            if "alive" in on:
                left = tuple(a for a in left if a[0] != i)
                if job and job[0] == "runs": job = ("ended", job[1], "cut", ("rec", "state", "post") + (("stat",) if lim.stat else ()), 0, job[2])
            bad = ("1 both apply", "after a suspend") if any(a[0] == i for a in left) and any(a[0] != i and not w.cos[a[0]].frozen for a in left) else None
            add(f"{N}'s machine wakes up", setc(w, i, c._replace(frozen=False, job=job), ans=left), bad); continue
        if w.susp < lim.susp and mine:
            add(f"{N}'s machine is suspended in run {mine[0][1]}", setc(w, i, c._replace(frozen=True), susp=w.susp + 1,
                orph=w.orph | {mine[0][1]} if lim.orph else w.orph,
                ans=tuple((a[0], a[1], None, (-1 if a[2] is None else a[2] - w.now)) if a[0] == i else a for a in w.ans)))
        if c.role != "dead" and w.crash < lim.crash:   # the executor keeps the limit (post 66)
            add(f"{N} dies", setc(w, i, new("dead", c.inc + 1), crash=w.crash + 1))
        if c.role == "dead": add(f"{N} starts again", setc(w, i, new("idle", c.inc))); continue

        def stop(w, i, c, label):
            j = c.job if (c.job and c.job[0] in ("runs", "ended")) else None
            if j and j[0] == "ended":
                keep = tuple(x for x in j[3] if x != "state" and (x != "rec" or "recfirst" in on))
                bad = ("2 confirmed and forgotten", "it stops, runs/<id> is never written") if "rec" in j[3] and "recfirst" not in on else None
                j = j[:3] + (keep,) + j[4:] if keep else None
            else: bad = None
            add(label + f"; {N} stops", setc(w, i, c._replace(role="stop", io=None, job=j, run=None)), bad)
        def put(w, i, c, purpose, arg, v, label):
            w = w._replace(nsid=w.nsid + 1); hit = w.st is not None and w.st.sid == c.base
            w1 = w._replace(st=v) if hit else w
            add(f"{label} -> " + ("saved" if hit else "refused"), setc(w1, i, c._replace(io=(purpose, arg, v, "ok" if hit else "412"))))
            if w.slow < lim.slow:
                if hit: add(f"{label} -> saved, the answer is lost", setc(w1, i, c._replace(io=(purpose, arg, v, "?")), slow=w.slow + 1))
                add(f"{label} -> times out, still under way", setc(w, i, c._replace(io=(purpose, arg, v, "?")), slow=w.slow + 1, net=w.net + (("st", c.base, v),)))
        def val(c): return St(w.nsid, c.epoch, (i, c.inc), c.conf, c.run, c.res, c.open if "list" in on else E, c.block)
        def done(c, what):
            j = c.job; todo = tuple(x for x in j[3] if x != what)
            return c._replace(job=j[:3] + (todo,) + j[4:] if todo else None)

        if c.io:
            purpose, arg, v, r = c.io
            def good(c):
                c = c._replace(base=v.sid, io=None)
                if purpose == "take":
                    if v.run:
                        until = v.run[1] if "cert" in on else w.now + LIMIT
                        return add(f"{N} owns epoch {c.epoch}, sees run {v.run[0]} and waits", setc(w, i, c._replace(role="wait", t=until)))
                    lost = w.st and w.st.sid == c.base and not w.confd <= c.conf
                    gone = [r for r in w.closed if (how_of(w.recs, r) or how_of(w.cm, r) in ("ok", "cut")) and r not in c.open and not how_of(c.res, r)] if w.st and w.st.sid == c.base else []
                    bad = ("2 confirmed and forgotten", "a delivery") if lost else ("2 confirmed and forgotten", "a late result reaches nobody") if gone else None
                    return add(f"{N} starts to work", setc(w, i, c._replace(role="own")), bad)
                if purpose == "hook": return add(f"{N} answers 202 for delivery {arg}", setc(w, i, c, confd=w.confd | {arg}, work=w.work | {arg}))
                if purpose == "run": return add(f"{N} knows that run {arg} is saved", setc(w, i, c._replace(job=("saved", arg, c.run[1], w.now))))
                if purpose == "res": return add(f"{N} knows that the result is in the state", setc(w, i, done(c, "state")))
                if purpose == "close":
                    rid, found = arg
                    return add(f"{N} knows that the close of run {rid} is saved", setc(w, i, c._replace(role="own" if found else "say", t=0, job=None if found else ("say", rid)),
                               closed=w.closed if found else w.closed | {rid}, stat=w.stat if found else w.stat | {(rid, "unf")}))
                if purpose in ("late", "release"): return add(f"{N} has saved that", setc(w, i, c))
            def failed(c):
                c = c._replace(io=None)
                if purpose == "take": return add(f"{N} tries again", setc(w, i, c._replace(role="read")))
                if purpose == "hook":
                    if "dup" in on: c = c._replace(conf=c.conf - {arg})
                    return add(f"{N} answers 503 for delivery {arg}", setc(w, i, c))
                if purpose == "run": return add(f"{N} doesn't start run {arg}", setc(w, i, c._replace(run=None, job=None)))
                if purpose == "res": return add(f"{N} couldn't save the result, goes on trying", setc(w, i, c._replace(run=c.job[5], res=frozenset(x for x in c.res if x[0] != arg), block=c.block - {arg}, job=c.job[:4] + (1,) + c.job[5:])))
                if purpose == "close": return add(f"{N} couldn't save the close", setc(w, i, c._replace(role="wait", run=c.t, t=w.now, res=frozenset(x for x in c.res if x[0] != arg[0]), open=c.open - {arg[0]}, block=c.block - {arg[0]})))
                if purpose in ("late", "release"): return add(f"{N} couldn't save that", setc(w, i, c._replace(res=frozenset(x for x in c.res if x[0] != arg[0]) if purpose == "late" else c.res, open=arg[1], block=arg[2])))
            cur = w.st
            if r == "ok": good(c)
            elif cur is None: failed(c)
            elif cur.sid == v.sid: good(c)
            elif "saveid" not in on and cur.writer == v.writer and cur.sid != c.base: good(c)
            elif r == "?" and cur.sid == c.base: failed(c)
            elif "reread" in on and cur.epoch <= c.epoch and (cur.writer == (i, c.inc) or purpose == "take"):
                if purpose == "take": add(f"{N} finds an older epoch's save and reads again", setc(w, i, c._replace(role="read", io=None)))
                else: failed(c._replace(base=cur.sid))
            else: stop(w, i, c, f"{N} finds a save that isn't its own")
            continue

        if c.role == "idle": add(f"{N} watches the lease", setc(w, i, c._replace(role="watch", t=w.now, base=w.lease[0])))
        if c.role == "watch":
            if w.lease[0] != c.base: add(None, setc(w, i, c._replace(role="idle")))
            elif w.now - c.t >= LEASE:
                e = w.lease[1] + 1
                add(f"{N} takes the lease, epoch {e}", setc(w, i, c._replace(role="read", epoch=e), lease=(w.nsid, e), nsid=w.nsid + 1))
        if c.role == "read":
            if w.st is None:
                if "missing" in on: add(f"{N} finds no state and starts nothing", setc(w, i, c._replace(role="stop")))
                else:
                    s = St(w.nsid, c.epoch, (i, c.inc), E, None, E, E, E)
                    add(f"{N} finds no state and begins an empty one", setc(w._replace(st=s, nsid=w.nsid + 1), i, c._replace(role="own", base=s.sid, conf=E, run=None, res=E, open=E, block=E)),
                        ("2 confirmed and forgotten", "the state object was gone") if w.confd else None)
            elif w.st.epoch >= c.epoch and w.st.writer != (i, c.inc): stop(w, i, c, f"{N} reads a higher epoch")
            else: s = w.st; add(f"{N} reads state {s.sid} (epoch {s.epoch})", setc(w, i, c._replace(role="write", base=s.sid, conf=s.conf, run=s.run, res=s.res, open=s.open, block=s.block)))
        if c.role == "write": put(w, i, c, "take", None, val(c), f"{N} writes the state with epoch {c.epoch}")
        # the wait, the look, the close, the word on the change
        if c.role == "wait":
            rid = c.run[0]
            if w.now >= c.t or ("early" in on and how_of(w.recs, rid) == "ok"):
                h = how_of(w.recs, rid)
                if h in (None, "unf") and "read" in on and how_of(w.cm, rid) in ("ok", "cut"): h = how_of(w.cm, rid)
                add(f"{N} looks for the result of run {rid}: {h or 'nothing'}", setc(w, i, c._replace(role="seen", job=("seen", rid, h))))
        if c.role == "seen":
            _, rid, h = c.job
            c2 = c._replace(run=None, t=c.run, job=None)
            if h: c2 = c2._replace(res=c.res | {(rid, h)}, block=c.block | {rid} if h == "cut" and "blockcut" in on else c.block)
            else: c2 = c2._replace(open=c.open | {rid}, block=c.block | {rid} if "block" in on else c.block)
            put(w, i, c2, "close", (rid, h), val(c2), f"{N} closes run {rid} as " + (f"'{h}'" if h else "interrupted"))
        if c.role == "say":
            rid = c.job[1]; w2 = setc(w, i, c._replace(role="own", job=None))
            seen = how_of(w.recs, rid) or (how_of(w.cm, rid) if how_of(w.cm, rid) != "unf" else None)
            bad = None
            if seen and not ("look" in on and rid in c.open and ("read" in on or how_of(w.recs, rid))): bad = ("2 confirmed and forgotten", "a late result reaches nobody")
            if "own" not in on:
                if how_of(w.cm, rid) in ("ok", "cut"): bad = ("2 confirmed and forgotten", "the posted result is written over")
                w2 = w2._replace(cm=frozenset(x for x in w2.cm if x[0] != rid) | {(rid, "unf")})
            if "trap" in on and how_of(w.recs, rid) is None: w2 = w2._replace(recs=w2.recs | {(rid, "unf")})
            add(f"{N} says 'interrupted' about run {rid} on the change", w2, bad)
        if c.role == "own":
            for d in range(lim.hooks):
                if d in w.confd: continue
                if d in c.conf:
                    if "dup" in on: continue
                    saved = w.st and d in w.st.conf
                    add(f"{N} answers 200 'duplicate' for delivery {d}", setc(w, i, c, confd=w.confd | {d}),
                        ("2 confirmed and forgotten", "a refused delivery went in with a later save") if saved and d not in w.work else None)
                elif not (c.job and c.job[0] == "saving"):
                    c2 = c._replace(conf=c.conf | {d}); put(w, i, c2, "hook", d, val(c2), f"{N} commits delivery {d} and saves it")
            rid = (i, c.epoch)
            if not c.job and not c.run and not c.block and c.epoch <= lim.runs and not how_of(c.res, rid):
                c2 = c._replace(run=(rid, w.now + LIMIT), t=w.now, job=("saving", rid))
                put(w, i, c2, "run", rid, val(c2), f"{N} saves run {rid}")
            if not c.job:
                for rid in c.open:
                    h = how_of(w.recs, rid) or ({"ok": "ok", "cut": "cut"}.get(how_of(w.cm, rid)) if "read" in on else None)
                    if "look" in on and h in ("ok", "cut"):
                        c2 = c._replace(open=c.open - {rid}, res=c.res | {(rid, h)}, block=c.block - {rid} if h == "ok" else c.block)
                        put(w, i, c2, "late", (rid, c.open, c.block), val(c2), f"{N} takes over the late result '{h}' of run {rid}")
                if c.block and not (c.block & w.orph) and not any(a[1] in c.block and not w.cos[a[0]].frozen for a in w.ans):
                    c2 = c._replace(block=E); put(w, i, c2, "release", (None, c.open, c.block), val(c2), f"a person has looked at the hosts and releases them, {N}")
        if c.role in ("own", "stop") and c.job:
            j = c.job; ph, rid = j[0], j[1]
            if ph == "saved" and c.role == "own":
                if w.now - j[3] <= 0: add(f"{N} checks: saved just now, go", setc(w, i, c._replace(job=("go", rid, (w.now + LIMIT) if "certlate" in on else j[2]))))
                else: add(f"{N} checks: too late, doesn't start", setc(w, i, c._replace(run=None, job=None)))
            if ph == "go" and c.role == "own":
                if "certlate" in on and j[2] <= w.now + LIMIT and len(j) == 3:
                    add(f"{N} has its certificate signed now", setc(w, i, c._replace(job=("go", rid, w.now + LIMIT, 1))))
                elif "cert" in on and w.now >= j[2]:
                    add(f"{N} starts Ansible, no host lets it in", setc(w, i, c._replace(job=("ended", rid, "ok", ("rec", "state", "post"), 0, c.run))))
                else:
                    end = j[2] if "cert" in on else w.now + LIMIT
                    bad = ("1 both apply", "two playbooks") if any(a[0] != i and not w.cos[a[0]].frozen for a in w.ans) else \
                          ("1 both apply", "a module left on the host") if w.orph - {rid} else None
                    add(f"{N} starts Ansible", setc(w, i, c._replace(job=("runs", rid, c.run)), ans=w.ans + ((i, rid, end, None),)), bad)
            if ph == "runs" and mine:
                add(f"{N}'s playbook ends by itself", setc(w, i, c._replace(job=("ended", rid, "ok", ("rec", "state", "post") + (("stat",) if lim.stat else ()), 0, j[2])), ans=tuple(a for a in w.ans if a[0] != i)))
            if ph == "ended":
                _, rid, h, todo, tried, run = j
                if "rec" in todo:
                    have = how_of(w.recs, rid)
                    if have is None:
                        w1 = w._replace(recs=w.recs | {(rid, h)})
                        add(f"{N} writes runs/{rid} '{h}'", setc(w1, i, done(c, "rec")), arrives(w1, rid))
                        if w.slow < lim.slow:
                            c2 = c._replace(job=j[:4] + (1, run))
                            add(f"{N} writes runs/{rid}, the answer is lost", setc(w1, i, c2, slow=w.slow + 1), arrives(w1, rid))
                            add(f"{N} writes runs/{rid}, times out, still under way", setc(w, i, c2, slow=w.slow + 1, net=w.net + (("rec", rid, h),)))
                    elif have == "unf": add(f"{N} writes runs/{rid} '{h}' -> refused, 'interrupted' stands there", setc(w, i, done(c, "rec")), ("2 confirmed and forgotten", "the true result is refused"))
                    else: add(f"{N} writes runs/{rid} again -> already there, its own", setc(w, i, done(c, "rec")))
                if "state" in todo and c.role == "own" and not ("recfirst" in on and "rec" in todo):
                    c2 = c._replace(run=None, res=c.res | {(rid, h)}, block=c.block | {rid} if h == "cut" and "blockcut" in on else c.block)
                    put(w, i, c2, "res", rid, val(c2), f"{N} saves the state with the result of run {rid}")
                if "post" in todo and (tried or "state" not in todo or "rec" not in todo):
                    w1 = w._replace(cm=frozenset(x for x in w.cm if x[0] != rid) | {(rid, h)})
                    add(f"{N} posts the result '{h}' of run {rid}", setc(w1, i, done(c, "post")), None if how_of(w.recs, rid) in ("ok", "cut") else arrives(w1, rid))
                if "stat" in todo:
                    if "hold" in on and w.now >= run[1] and "state" in todo + (("state",) if c.role == "stop" else ()): add(f"{N} is past the deadline and sets no status", setc(w, i, done(c, "stat")))
                    else: add(f"{N} is about to set the status", setc(w, i, c._replace(job=j[:3] + (tuple("statgo" if x == "stat" else x for x in todo),) + j[4:])))
                if "statgo" in todo:
                    add(f"{N} sets the status green", setc(w, i, done(c, "statgo")), ("6 green after 'interrupted'", "") if h == "ok" and (rid, "unf") in w.stat else None)
    return out

def bfs(n, on, lim, cap):
    s = start(n); seen = {s: None}; q = deque([(s, 0)]); found = {}
    while q:
        w, d = q.popleft()
        for label, w2, bad in succ(w, on, lim):
            if bad:
                if bad not in found:
                    path = [label]; x = w
                    while seen[x]: x, l = seen[x]; path.append(l)
                    found[bad] = [p for p in reversed(path) if p]
                continue
            if w2 not in seen: seen[w2] = (w, label); q.append((w2, d + 1))
        if len(seen) > cap: return found, len(seen), f"to {d-1} steps"
    return found, len(seen), f"complete, {d} steps"

def walk(n, on, lim, runs, steps, seed):
    rnd = random.Random(seed); count = {}; ev = {}
    for _ in range(runs):
        w = start(n)
        for _ in range(steps):
            o = succ(w, on, lim)
            if not o: break
            label, w, bad = rnd.choice(o)
            for k in ("starts Ansible", "takes over the late result", "late write", "releases them", "interrupted' about", "epoch 3"):
                if label and k in label: ev[k] = ev.get(k, 0) + 1
            if bad: count[bad] = count.get(bad, 0) + 1; break
    return count, ev
