"""Steps 1-5 of the S3 design as a small model. Every line of `succ` is one step; between any two steps
another copy, the clock, a crash or a late write may come (a pause is: this copy just isn't chosen).

One store with If-Match on two objects (lease, state). A PUT ends in one of three ways: answered; applied
but the answer is lost; or still under way (the copy sees a timeout, the write may land any time later).
Left out: lease renewals (so an owner whose renewals don't get through), clock skew, more than one PUT of a
copy at a time, operator runs. "5 nobody left" is no promise of the design, only a ferry that stands still. Times are ticks: lease 1, job limit 2, "within a few seconds" = same tick.
"""
import sys, random, time
from collections import deque, namedtuple

LEASE, LIMIT = 1, 2
MENDS = ("epoch",    # a new owner never writes over a state whose epoch is >= its own (unless it wrote it itself)
         "reread",   # a refused save is a takeover only if the store holds a higher epoch; else read, adopt, save again
         "saveid",   # after a lost answer compare the id of the save, not of the writer
         "dup",      # no answer from a local row S3 doesn't have; a failed save takes the row back
         "comment",  # a new owner reads the comment before it edits it, and learns the result from it
         "finish",   # "stop for good" takes no new work, but lets the running playbook end
         "cert",     # certificate ends at the deadline that stands in "running"; new owner waits for that time
         "missing",  # no state object: start nothing
         "bounded",  # the job limit is kept by something that outlives ferry
         "alive")    # hosts drop the sessions of a client that doesn't answer (ClientAliveInterval)

St = namedtuple("St", "sid epoch writer conf run res")               # the state object; sid = its etag
Co = namedtuple("Co", "role epoch base conf run res io job t frozen inc")
W = namedtuple("W", "now lease st net cos ans host confd nsid crash slow susp gone")
# run = (rid, deadline); job = None | (phase, rid, saved_at); ans = ((copy, rid, end|None, left|None), ...)
# io = None | (purpose, arg, St sent, what came back); host = comment of the apply: None | ("ok", rid) | ("lost", rid)

def new(role, inc=0): return Co(role, 0, 0, frozenset(), None, frozenset(), None, None, 0, False, inc)

def start(n):
    s = St(1, 1, (0, 0), frozenset(), None, frozenset())
    first = new("own")._replace(epoch=1, base=1)
    return W(0, (1, 1), s, (), (first,) + (new("idle"),) * (n - 1), (), None, frozenset(), 2, 0, 0, 0, 0)

def succ(w, on, lim):
    out = []
    crashes, slows, susps, gones, tmax, hooks, runs = lim
    def add(label, w2, bad=None): out.append((label, w2, bad))
    def setc(w, i, c, **k): return w._replace(cos=w.cos[:i] + (c,) + w.cos[i+1:], **k)
    # the clock; playbooks end at their limit
    if w.now < tmax:
        n = w.now + 1
        add("a tick passes", w._replace(now=n, ans=tuple(a for a in w.ans if not (a[2] is not None and a[2] <= n))))
    # late writes
    for k, (m, v) in enumerate(w.net):
        net = w.net[:k] + w.net[k+1:]
        if w.st and w.st.sid == m: add(f"late write {v.sid} of copy {v.writer[0]} lands", w._replace(net=net, st=v))
        else: add(None, w._replace(net=net))
    if w.gone < gones and w.st: add("the state object is gone", w._replace(st=None, gone=w.gone + 1))
    for i, c in enumerate(w.cos):
        N = f"copy {i}"
        mine = [a for a in w.ans if a[0] == i]
        if c.frozen:
            left = tuple((a[0], a[1], None if a[3] is None or a[3] < 0 else w.now + a[3], None) if a[0] == i else a for a in w.ans)
            c2 = c._replace(frozen=False)
            if "alive" in on: left = tuple(a for a in left if a[0] != i)
            w2 = setc(w, i, c2, ans=left)
            bad = ("1 both apply", "after a suspend") if any(a[0] == i for a in left) and any(a[0] != i and not w.cos[a[0]].frozen for a in left) else None
            add(f"{N}'s machine wakes up", w2, bad); continue
        if w.susp < susps and mine:
            add(f"{N}'s machine is suspended, playbook and all", setc(w, i, c._replace(frozen=True), susp=w.susp + 1,
                ans=tuple((a[0], a[1], None, (-1 if a[2] is None else a[2] - w.now)) if a[0] == i else a for a in w.ans)))
        if c.role != "dead" and w.crash < crashes:
            a2 = w.ans if "bounded" in on else tuple((a[0], a[1], None, None) if a[0] == i else a for a in w.ans)
            add(f"{N} dies", setc(w, i, new("dead", c.inc + 1), crash=w.crash + 1, ans=a2))
        if c.role == "dead": add(f"{N} starts again", setc(w, i, new("idle", c.inc))); continue

        def stop(w, i, c, label):
            """'A refused save means another copy took over: stop for good.'"""
            m = [a for a in w.ans if a[0] == i]
            if m and "finish" not in on:
                return add(label + f"; {N} stops for good, its playbook with it",
                           setc(w, i, c._replace(role="stop", io=None, job=None), ans=tuple(a for a in w.ans if a[0] != i)),
                           ("4 running apply cut off", ""))
            j = c.job if (c.job and c.job[0] in ("runs", "ended", "said")) else None
            add(label + f"; {N} stops for good", setc(w, i, c._replace(role="stop", io=None, job=j)))

        def put(w, i, c, purpose, arg, v, label):
            """one conditional PUT, three ways to end"""
            w = w._replace(nsid=w.nsid + 1)
            hit = w.st is not None and w.st.sid == c.base
            w1 = w._replace(st=v) if hit else w
            add(f"{label} -> " + ("saved" if hit else "refused"), setc(w1, i, c._replace(io=(purpose, arg, v, "ok" if hit else "412"))))
            if w.slow < slows:
                if hit: add(f"{label} -> saved, the answer is lost", setc(w1, i, c._replace(io=(purpose, arg, v, "?")), slow=w.slow + 1))
                add(f"{label} -> times out, still under way", setc(w, i, c._replace(io=(purpose, arg, v, "?")), slow=w.slow + 1,
                                                                   net=w.net + ((c.base, v),)))

        def val(c, **k):
            d = dict(sid=w.nsid, epoch=c.epoch, writer=(i, c.inc), conf=c.conf, run=c.run, res=c.res); d.update(k)
            return St(**d)

        # ---- what a save's end means
        if c.io:
            purpose, arg, v, r = c.io
            def good(c):
                c = c._replace(base=v.sid, io=None)
                if purpose == "take":
                    if v.run:
                        until = v.run[1] if "cert" in on else w.now + LIMIT
                        return add(f"{N} owns epoch {c.epoch}, sees run {v.run[0]} and waits", setc(w, i, c._replace(role="wait", t=until)))
                    return become(c)
                if purpose == "hook":
                    return add(f"{N} answers 202 for delivery {arg}", setc(w, i, c, confd=w.confd | {arg}))
                if purpose == "run":
                    return add(f"{N} knows that run {arg} is saved", setc(w, i, c._replace(job=("saved", arg, c.t))))
                if purpose == "res":
                    return add(f"{N} knows that the result is saved", setc(w, i, c._replace(job=("said" if w.host == ("ok", arg) else "ended", arg, -1) if w.host != ("ok", arg) else None)))
            def become(c):
                bad = None
                if w.st and w.st.sid == c.base and not w.confd <= c.conf: bad = ("2 confirmed and forgotten", "a delivery")
                add(f"{N} starts to work", setc(w, i, c._replace(role="own")), bad)
            def failed(c):
                """no save: no new work, 503"""
                c = c._replace(io=None)
                if purpose == "take": return add(f"{N} tries again", setc(w, i, c._replace(role="read")))
                if purpose == "hook":
                    if "dup" in on: c = c._replace(conf=c.conf - {arg})
                    return add(f"{N} answers 503 for delivery {arg}", setc(w, i, c))
                if purpose == "run": return add(f"{N} doesn't start run {arg}", setc(w, i, c._replace(run=None, job=None)))
                if purpose == "res": return add(f"{N} couldn't save the result", setc(w, i, c._replace(job=("ended", arg, -1))))
            if r == "ok": good(c)
            else:
                cur = w.st
                if cur is None: failed(c)
                elif cur.sid == v.sid: good(c)
                elif "saveid" not in on and cur.writer == v.writer and cur.sid != c.base: good(c)   # "compare the writer id"
                elif r == "?" and cur.sid == c.base: failed(c)
                elif "reread" in on and cur.epoch <= c.epoch and (cur.writer == (i, c.inc) or purpose == "take"):
                    if purpose == "take": add(f"{N} finds an older epoch's save and reads again", setc(w, i, c._replace(role="read", io=None)))
                    else: failed(c._replace(base=cur.sid))
                else: stop(w, i, c, f"{N} reads back a save that isn't its own")
            continue

        # ---- step 1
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
                    bad = ("2 confirmed and forgotten", "the state object was gone") if w.confd else None
                    s = St(w.nsid, c.epoch, (i, c.inc), frozenset(), None, frozenset())
                    add(f"{N} finds no state and begins an empty one", setc(w._replace(st=s, nsid=w.nsid + 1), i, c._replace(role="own", base=s.sid, conf=frozenset(), run=None)), bad)
            elif "epoch" in on and w.st.epoch >= c.epoch and w.st.writer != (i, c.inc): stop(w, i, c, f"{N} reads a higher epoch")
            else: add(f"{N} reads state {w.st.sid} (epoch {w.st.epoch})", setc(w, i, c._replace(role="write", base=w.st.sid, conf=w.st.conf, run=w.st.run, res=w.st.res)))
        if c.role == "write":
            put(w, i, c, "take", None, val(c), f"{N} writes the state with epoch {c.epoch} over epoch {w.st.epoch if w.st else '-'}")
        # ---- step 4
        if c.role == "wait" and w.now >= c.t:
            rid = c.run[0]; bad = None; host = w.host; res = c.res
            if w.host == ("ok", rid):
                if "comment" in on: res = res | {rid}
                elif rid not in res: host = ("lost", rid); bad = ("2 confirmed and forgotten", "the posted result is written over")
            elif rid not in res: host = ("lost", rid)
            if not bad and w.st and w.st.sid == c.base and not w.confd <= c.conf: bad = ("2 confirmed and forgotten", "a delivery")
            add(f"{N} has waited, closes run {rid} on the change and starts to work", setc(w, i, c._replace(role="own", run=None, res=res), host=host), bad)
        # ---- step 2: webhooks
        if c.role == "own":
            for d in range(hooks):
                if d in w.confd: continue
                if d in c.conf:
                    # a redelivery finds the row
                    if "dup" in on: continue
                    add(f"{N} answers 200 'duplicate' for delivery {d}", setc(w, i, c, confd=w.confd | {d}))
                else:
                    c2 = c._replace(conf=c.conf | {d})
                    put(w, i, c2, "hook", d, val(c2), f"{N} commits delivery {d} and saves it")
            # ---- step 3
            if not c.job and not c.run and sum(1 for x in w.cos if x.job) + len(w.ans) < 9:
                rid = (i, c.epoch)
                if rid not in c.res and c.epoch <= runs:
                    c2 = c._replace(run=(rid, w.now + LIMIT), t=w.now, job=("saving", rid, w.now))
                    put(w, i, c2, "run", rid, val(c2), f"{N} saves run {rid}")
        if c.role in ("own", "stop") and c.job:
            ph, rid, at = c.job
            if ph == "saved" and c.role == "own":
                if w.now - at <= 0: add(f"{N} checks: saved just now, go", setc(w, i, c._replace(job=("go", rid, at))))
                else: add(f"{N} checks: too late, doesn't start", setc(w, i, c._replace(run=None, job=None)))
            if ph == "go" and c.role == "own":
                if "cert" in on and w.now >= c.run[1]:
                    add(f"{N} starts Ansible, no host lets it in", setc(w, i, c._replace(job=("ended", rid, -1))))
                else:
                    end = c.run[1] if "cert" in on else w.now + LIMIT
                    ans = w.ans + ((i, rid, end, None),)
                    bad = ("1 both apply", "") if any(a[0] != i and not w.cos[a[0]].frozen for a in w.ans) else None
                    add(f"{N} starts Ansible", setc(w, i, c._replace(job=("runs", rid, at)), ans=ans), bad)
            if ph == "runs":
                if mine: add(f"{N}'s playbook ends", setc(w, i, c._replace(job=("ended", rid, 0)), ans=tuple(a for a in w.ans if a[0] != i)))
                else: add(None, setc(w, i, c._replace(job=("ended", rid, 0))))
            if ph == "ended":
                if at == 0 and c.role == "own":
                    c2 = c._replace(run=None, res=c.res | {rid})
                    put(w, i, c2, "res", rid, val(c2), f"{N} saves the result")
                elif w.host is None:   # saved, or S3 is away: "its result is still posted"
                    add(f"{N} posts the result", setc(w, i, c._replace(job=None), host=("ok", rid)))
                else: add(None, setc(w, i, c._replace(job=None)))
    live = [c.role for c in w.cos if c.role != "dead"]
    if len(live) == len(w.cos) and all(r == "stop" for r in live) and w.st is not None:
        out.append(("every copy has stopped for good", w, ("5 nobody left to work", "")))
    return out

def bfs(n, on, lim, depth, cap=6_000_000):
    s = start(n); seen = {s: None}; q = deque([(s, 0)]); found = {}; full = True; reached = 0
    while q:
        w, d = q.popleft(); reached = d
        if d >= depth: full = False; continue
        for label, w2, bad in succ(w, on, lim):
            if bad and bad not in found:
                path = [label]; x = w
                while seen[x]: x, l = seen[x]; path.append(l)
                found[bad] = [p for p in reversed(path) if p]
            if bad: continue
            if w2 not in seen:
                seen[w2] = (w, label); q.append((w2, d + 1))
        if len(seen) > cap: return found, len(seen), f"cut at {cap} states, depth {d} complete" if False else f"depth {d-1} complete", False
    return found, len(seen), f"depth {reached}" + (" (everything reachable)" if full else ""), full

def walk(n, on, lim, runs, steps, seed):
    rnd = random.Random(seed); found = {}; count = {}
    for _ in range(runs):
        w = start(n); path = []
        for _ in range(steps):
            o = succ(w, on, lim)
            if not o: break
            label, w, bad = rnd.choice(o)
            if label: path.append(label)
            if bad:
                count[bad] = count.get(bad, 0) + 1
                if bad not in found or len(path) < len(found[bad]): found[bad] = list(path)
                break
    return found, count
