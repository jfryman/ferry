"""Live run view (#156): the model and its patches, redaction identical to the record, the append-only
log, SSE with Last-Event-ID resume and heartbeats through the real HTTP handler, the caps, fan-out to many
clients from one producer, the engine/service wiring (run id at start, ack link, seal in place), and the
events streamed as ansible writes them (runner tail, executor forwarding)."""

from __future__ import annotations

import http.client
import json
import os
import sqlite3
import threading
import time
import types
from pathlib import Path

import pytest

from ferry import audit, report
from ferry.live import LiveHub, TooMany, eta_from, render_live_page
from ferry.results import parse_file
from ferry.runner import EventTail
from ferry.sanitize import MASK, Redactor
from ferry.service import BoundedHTTPServer, make_audit_handler

from fakes import ev_result, ev_stats, stats
from test_report import CLASSES, FIX, RED, newhost

RID = "01KCRB5Q7E0000000000000000"


def fixture_events() -> list[dict]:
    return [json.loads(line) for line in (FIX / "newhost-events.jsonl").read_text().splitlines() if line.strip()]


@pytest.fixture
def store(tmp_path):
    return audit.AuditStore(tmp_path / "audit.db", key=b"k" * 32)


@pytest.fixture
def hub(store):
    h = LiveHub(store, heartbeat=0.2)
    yield h


def start(hub, rid=RID, red=RED, expect=None, **meta):
    return hub.start(rid, red=red, busy_marker="FERRY_HOST_BUSY", classes=CLASSES, expect=expect,
                     meta={"action": "plan", "repo": "example/ansible", "change": 101, "inventory": "lab",
                           "sha": "89a8601a" + "0" * 32, "user": "alice", "scope": "all", **meta})


def patches(run) -> list[dict]:
    return [json.loads(body) for _, name, body, _f in run.log if name == "patch"]


# ---- the model --------------------------------------------------------------------------------------


def test_live_rows_are_the_records_rows(hub):
    """Same change ids and labels as the sealed record's roll-up, in run order; each distinct diff sent once."""
    run_result, sc = newhost()
    rep = report.build(run_result, sc, CLASSES, RED)
    expect = report.expect_dict(report.expectation(sc))
    live = start(hub, expect=expect)
    for ev in fixture_events():
        live.feed(ev)
    live._flush(time.time())
    got = [(c.id, c.status, c.role, c.label) for c in live.model.changes.values()]
    want = [(c.id, c.status, c.role, c.task) for c in rep.changes]
    assert got == want
    rows = [p for p in patches(live) if p["op"] == "append" and p["parent"] == "changes"]
    assert [p["id"] for p in rows] == [f"ch-{c.id}" for c in rep.changes]
    # a diff goes out once per distinct variant, not once per host
    variants = [p for p in patches(live) if p["op"] == "append" and p["id"].startswith("chv-")]
    assert len(variants) == sum(len(c.variants) for c in live.model.changes.values())
    assert len(variants) < sum(len(c.hosts) for c in live.model.changes.values())
    # every unexpected item of the live view is one the record has too (the record adds divergence/gaps)
    live_unexpected = {c.id for c in live.model.changes.values() if not c.expected}
    assert live_unexpected <= {i.change.id for i in rep.items}


def test_ok_and_skipped_are_counted_not_sent(hub):
    live = start(hub)
    live.feed({"type": "play", "play": "p", "hosts": ["a", "b"]})
    live.feed({"type": "task", "task": "t1", "role": None})
    for h in ("a", "b"):
        live.feed({"type": "result", "host": h, "task": "t1", "status": "ok", "groups": ["daq"]})
        live.feed({"type": "result", "host": h, "task": "t1", "status": "skipped"})
    live._flush(time.time())
    assert live.model.counts["ok"] == 2 and live.model.counts["skipped"] == 2
    assert not [p for p in patches(live) if p["op"] == "append"]
    sofar = [p for p in patches(live) if p["op"] == "html" and p["id"] == "sofar"][-1]["html"]
    assert "2 ok, 2 skipped" in sofar  # the counts refresh without a host changing state
    bar = [p for p in patches(live) if p["op"] == "html" and p["id"] == "bar"][-1]["html"]
    assert "Task 1" in bar and "2 of 2 hosts answered" in bar


def test_failure_lands_in_bar_unexpected_and_board(hub):
    told = []
    live = start(hub)
    live.on_first_failure = lambda r, host: told.append(host)
    live.feed({"type": "play", "play": "p", "hosts": ["daq-01", "daq-02"]})
    live.feed({"type": "task", "task": "Install", "role": "base"})
    live.feed({"type": "result", "host": "daq-01", "task": "Install", "role": "base", "status": "ok", "groups": ["daq"]})
    live.feed({"type": "result", "host": "daq-02", "task": "Install", "role": "base", "status": "failed",
               "msg": "No package matching 'foo'", "groups": ["daq"]})
    live.feed({"type": "result", "host": "daq-02", "task": "Again", "role": "base", "status": "failed", "msg": "x"})
    live._flush(time.time())
    assert told == ["daq-02"]  # once
    ps = patches(live)
    ux = [p for p in ps if p["op"] == "append" and p["parent"] == "ux-bad"]
    assert ux and "No package matching" in ux[0]["html"] and "The other hosts carry on" in ux[0]["html"]
    bar = [p for p in ps if p["op"] == "html" and p["id"] == "bar"][-1]["html"]
    assert "daq-02 failed" in bar and "✕" in bar
    board = [p for p in ps if p["op"] == "html" and p["id"] == "board"][-1]["html"]
    assert "s-failed" in board and "daq-02" in board
    assert any(p["op"] == "title" and p["text"].startswith("✕") for p in ps)
    assert any(p["op"] == "announce" for p in ps)


def test_drift_is_unexpected_live(hub):
    live = start(hub, expect={"roles": ["chrony"]})
    live.feed({"type": "result", "host": "a", "task": "x", "role": "chrony", "status": "changed", "groups": ["daq"],
               "diff": [{"before": "a\n", "after": "b\n"}]})
    live.feed({"type": "result", "host": "a", "task": "y", "role": "sshd", "status": "changed",
               "diff": [{"before": "a\n", "after": "b\n"}]})
    exp = {c.label: c.expected for c in live.model.changes.values()}
    assert exp == {"x": True, "y": False}
    assert any(p["op"] == "append" and p["parent"] == "ux-odd" for p in patches(live))


def test_big_class_names_only_hosts_that_need_a_look(hub):
    live = start(hub)
    names = [f"node-{i:03d}" for i in range(40)]
    live.feed({"type": "play", "play": "p", "hosts": names})
    live.feed({"type": "task", "task": "t", "role": None})
    for n in names:
        status = "unreachable" if n == "node-007" else "changed"
        live.feed({"type": "result", "host": n, "task": "t", "status": status, "groups": ["build"], "msg": "gone",
                   "diff": [{"before": "a\n", "after": "b\n"}]})
    live._flush(time.time())
    board = [p for p in patches(live) if p["op"] == "html" and p["id"] == "board"][-1]["html"]
    assert "node-007" in board and "node-001" not in board and "39 changed" in board


def test_redaction_is_the_records(hub):
    """A credential value in a diff or a message never reaches a patch, the log or the page; sensitive
    paths' diffs are hidden; the masked text is what the record shows."""
    red = Redactor([], [], ["*.key"], values=["s3cr3t-value"])
    live = start(hub, red=red)
    evs = [{"type": "result", "host": "h1", "task": "Write conf", "role": "app", "status": "changed",
            "diff": [{"before": "pw=old\n", "after": "pw=s3cr3t-value\n", "before_header": "/etc/app.conf",
                      "after_header": "/etc/app.conf"}]},
           {"type": "result", "host": "h1", "task": "Key", "role": "app", "status": "changed", "target": "/etc/x.key",
            "diff": [{"before": "", "after": "PRIVATE\n"}]},
           {"type": "result", "host": "h2", "task": "Boom", "role": "app", "status": "failed",
            "msg": "token s3cr3t-value refused"}]
    for ev in evs:
        live.feed(ev)
    live._flush(time.time())
    blob = "".join(body for _, _, body, _f in live.log)
    stored = "".join(b for _, b in hub.store.live_events(RID))
    page = render_live_page(live, "", audit._page)
    for text in (blob, stored, page):
        assert "s3cr3t-value" not in text and "PRIVATE" not in text
    assert MASK in blob and "diff hidden" in blob
    # the same text the record's task results carry
    fake = types.SimpleNamespace(events=evs, hosts={}, rc=2, log="")
    rec_diffs = [r["diff"] for r in audit.task_results(evs, red) if r["diff"]]
    for d in rec_diffs:
        assert json.dumps(d)[1:-1].replace("\\n", "\n").split("\n")[0] in blob.replace("\\n", "\n")
    del fake


# ---- the log, the stream ----------------------------------------------------------------------------


def test_log_is_append_only(hub, store):
    live = start(hub)
    live.feed({"type": "task", "task": "t"})
    assert store.live_events(RID)
    with pytest.raises(sqlite3.DatabaseError):
        store._db.execute("UPDATE live_events SET body = 'x'")
    with pytest.raises(sqlite3.DatabaseError):
        store._db.execute("DELETE FROM live_events")


def frames(gen, n):
    out = []
    for f in gen:
        out.append(f.decode())
        if len(out) >= n:
            break
    return out


def parse_sse(text: str) -> list[tuple[int | None, str, str]]:
    out = []
    for block in text.split("\n\n"):
        if not block.strip() or block.startswith(":") or block.startswith("retry"):
            continue
        sid, ev, data = None, "message", []
        for line in block.split("\n"):
            if line.startswith("id: "):
                sid = int(line[4:])
            elif line.startswith("event: "):
                ev = line[7:]
            elif line.startswith("data: "):
                data.append(line[6:])
        out.append((sid, ev, "\n".join(data)))
    return out


def test_stream_resumes_after_last_event_id_and_ends_with_the_seal(hub):
    live = start(hub)
    for i in range(5):
        live.feed({"type": "task", "task": f"t{i}"})
    live.settle()
    seq = live.seq
    got = parse_sse("".join(frames(hub.stream(RID, 2), 1 + seq - 2)))
    assert [s for s, _, _ in got] == list(range(3, seq + 1))
    live.seal("ab" * 32, "✅ **plan is clean**", "https://ferry.example/runs/" + RID)
    rest = parse_sse(b"".join(hub.stream(RID, seq)).decode())
    assert rest[-1][1] == "seal" and json.loads(rest[-1][2])["sha256"] == "ab" * 32
    row = hub.store.live_get(RID)
    assert row["outcome"] == "sealed" and row["meta"]["tasks"] == 5


def test_a_run_no_longer_in_memory_replays_from_the_log(hub, store):
    live = start(hub)
    live.feed({"type": "task", "task": "t"})
    live.seal("cd" * 32, "v", "u")
    hub.runs.clear()  # e.g. swept, or another reader
    got = parse_sse(b"".join(hub.stream(RID, 0)).decode())
    assert [s for s, _, _ in got] == list(range(1, live.seq + 1)) and got[-1][1] == "seal"


def test_caps(store):
    hub = LiveHub(store, per_run=2, total=3, heartbeat=0.05)
    a, b = start(hub, "01KCRB5Q7E0000000000000001"), start(hub, "01KCRB5Q7E0000000000000002")
    s1, s2 = hub.stream(a.id), hub.stream(a.id)
    next(s1), next(s2)
    with pytest.raises(TooMany):
        next(hub.stream(a.id))  # per run
    s3 = hub.stream(b.id)
    next(s3)
    with pytest.raises(TooMany):
        next(hub.stream(b.id))  # in all
    s1.close()
    s4 = hub.stream(b.id)
    next(s4)  # a slot came back
    assert hub.subscribers == 3


def test_recover_marks_unended_runs_interrupted(hub, store):
    start(hub)
    hub2 = LiveHub(store)
    assert hub2.recover() == 1
    assert store.live_get(RID)["outcome"] == "interrupted"


def test_eta_rules():
    assert eta_from([600, 610]) is None  # fewer than three: no estimate
    e = eta_from([660, 700, 690, 720, 680, 9999])  # only the last five count
    assert e["runs"] == 5 and 680 <= e["lo"] <= e["hi"] <= 700 and e["usually"] == "11–12 min"


def test_eta_from_earlier_runs_of_the_same_scope(store):
    hub = LiveHub(store)
    t = [1000.0]
    hub.clock = lambda: t[0]
    for i, d in enumerate((650, 700, 720)):
        r = start(hub, f"01KCRB5Q7E000000000000000{i}", action="apply")
        t[0] += d
        r.seal("ab" * 32, "v", "u")
    other = start(hub, "01KCRB5Q7E0000000000000009", action="apply", scope="pi-01")
    assert other.meta["eta"] is None  # another scope
    same = start(hub, "01KCRB5Q7E0000000000000008", action="apply")
    assert same.meta["eta"]["usually"] == "11–12 min" and same.meta.get("expected_tasks") is None


# ---- through the real HTTP handler (what a browser and the proxy see) ----------------------------------


@pytest.fixture
def server(store, hub):
    sink = audit.AuditSink(store, "https://ferry.example/audit", "example/ansible")
    svc = types.SimpleNamespace(audit=sink, audit_auth=audit.parse_auth("header", None, None, None), live=hub,
                                settings=types.SimpleNamespace(request_timeout_seconds=5))
    srv = BoundedHTTPServer(("127.0.0.1", 0), make_audit_handler(svc), max_connections=4)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    yield srv
    srv.shutdown()
    srv.server_close()


AUTH = {"X-Authentik-Username": "bob"}


def get(srv, path, headers=None, timeout=10):
    c = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=timeout)
    c.request("GET", path, headers={**AUTH, **(headers or {})})
    return c, c.getresponse()


def read_events(resp, until_event="seal", limit=100000) -> list[tuple[int | None, str, str]]:
    buf = b""
    while True:
        chunk = resp.read1(65536) if hasattr(resp, "read1") else resp.read(1)
        if not chunk:
            break
        buf += chunk
        if f"event: {until_event}".encode() in buf and buf.endswith(b"\n\n"):
            break
        if len(buf) > limit * 1000:
            break
    return parse_sse(buf.decode())


def test_sse_needs_sign_in_and_streams_live(server, hub):
    c, r = get(server, f"/runs/{RID}/events", headers={"X-Authentik-Username": ""})
    assert r.status == 401
    live = start(hub)
    c, r = get(server, f"/runs/{RID}/events?after=0")
    assert r.status == 200 and r.getheader("Content-Type").startswith("text/event-stream")
    assert "no-transform" in r.getheader("Cache-Control") and r.getheader("X-Accel-Buffering") == "no"
    got: list = []
    reader = threading.Thread(target=lambda: got.extend(read_events(r)))
    reader.start()
    time.sleep(0.3)
    live.feed({"type": "task", "task": "first"})
    time.sleep(0.6)  # a heartbeat passes (0.2s here)
    live.seal("ab" * 32, "✅", "u")
    reader.join(5)
    assert got and got[-1][1] == "seal"
    seqs = [s for s, _, _ in got if s is not None]
    assert seqs == sorted(seqs) == list(range(1, live.seq + 1))


def test_heartbeat_while_quiet(server, hub):
    start(hub)
    c, r = get(server, f"/runs/{RID}/events?after=999")
    t0 = time.time()
    data = b""
    while b": hb" not in data and time.time() - t0 < 3:
        data += r.read1(1024)
    assert b": hb" in data


def test_live_page_then_sealed_record_at_the_same_url(server, hub, store):
    live = start(hub)
    for ev in fixture_events()[:20]:
        live.feed(ev)
    c, r = get(server, f"/runs/{RID}")
    body = r.read().decode()
    assert r.status == 200 and "data-live=1" in body and f'data-seq="{live.seq}"' in body
    assert "pending: the record is sealed" in body and "/runs/live.js" in body
    csp = r.getheader("Content-Security-Policy")
    directives = dict(d.strip().split(" ", 1) for d in csp.split(";"))
    assert directives["script-src"] == "'self'" and directives["connect-src"] == "'self'"
    c, r = get(server, "/runs/live.js")
    assert r.status == 200 and b"EventSource" in r.read()
    # the run ends: its record is stored under the same id, the page is the audit page
    run_result, sc = newhost()
    rep = report.build(run_result, sc, CLASSES, RED)
    rec = audit.build_record(run_id=RID, action="plan", repo="example/ansible", change=101, sha="89a8601a" + "0" * 32,
                             inventory="lab", user="alice", at=time.time(),
                             result={"verdict": report.verdict(rep), "clean": True, "counts": {}},
                             rollup=report.full(rep, "t", RED, sc, plain=True), run=run_result, red=RED)
    _, digest = store.put(rec)
    live.seal(digest, report.verdict(rep), "u", {"classes": dict(rep.classes)})
    c, r = get(server, f"/runs/{RID}")
    page = r.read().decode()
    assert "data-sealed=1" in page and "verified" in page and digest[:12] in page
    assert 'id="ch-C1" class=chg' in page and "<details id=details>" in page
    assert "id=board" in page  # the class board, from the classes stored at the seal


def test_fifty_clients_one_producer_every_event_in_order(server, hub, store):
    """#156 done-when: 50 concurrent SSE clients on one run: one producer, every client gets every event
    in order; a client that reconnects with Last-Event-ID loses nothing. (Through the real handler and
    socket, more clients than the server's connection slots: streams give theirs back.)"""
    live = start(hub)
    n = 50
    results: list[list] = [[] for _ in range(n)]
    conns = []
    for i in range(n):
        c, r = get(server, f"/runs/{RID}/events?after=0", timeout=30)
        assert r.status == 200, i
        conns.append((c, r))
    threads = [threading.Thread(target=lambda i=i: results[i].extend(read_events(conns[i][1]))) for i in range(n)]
    for t in threads:
        t.start()
    feeds = 0
    for rnd in range(3):
        for ev in fixture_events():
            live.feed(ev)
            feeds += 1
    # one client drops mid-run and comes back with Last-Event-ID
    c, r = get(server, f"/runs/{RID}/events", headers={"Last-Event-ID": "5"}, timeout=30)
    resumed: list = []
    rt = threading.Thread(target=lambda: resumed.extend(read_events(r)))
    rt.start()
    live.seal("ab" * 32, "✅", "u")
    for t in threads:
        t.join(20)
    rt.join(20)
    want = list(range(1, live.seq + 1))
    for got in results:
        assert [s for s, _, _ in got if s is not None] == want
    assert [s for s, _, _ in resumed if s is not None] == want[5:]
    assert live.events_in == feeds  # one producer fed once
    deadline = time.time() + 10  # the server threads finish just after the clients read the seal
    while hub.subscribers and time.time() < deadline:
        time.sleep(0.05)
    assert hub.subscribers == 0  # every stream released its slot


# ---- the producer: events as ansible writes them ---------------------------------------------------


def test_event_tail_reads_lines_as_they_are_written(tmp_path):
    path = tmp_path / "events.jsonl"
    seen = []
    tail = EventTail(path, seen.append, interval=0.02).start()
    with open(path, "a") as fh:
        fh.write('{"a": 1}\n{"b"')
        fh.flush()
        time.sleep(0.15)
        assert seen == ['{"a": 1}']  # the partial line waits
        fh.write(': 2}\n')
    tail.stop()
    assert seen == ['{"a": 1}', '{"b": 2}']


@pytest.mark.skipif(not __import__("shutil").which("ansible-playbook"), reason="needs ansible-playbook")
def test_real_ansible_streams_events_before_the_run_ends(tmp_path):
    """A real ansible-playbook run (local connection): events reach on_event while it runs, the play
    event names its hosts, and the stream holds every event the final file has."""
    from ferry.runner import AnsibleRunner, RunRequest
    (tmp_path / "inv").write_text("[daq]\nh1 ansible_connection=local ansible_python_interpreter=" +
                                  __import__("sys").executable + "\n")
    (tmp_path / "site.yml").write_text(
        "- hosts: all\n  gather_facts: false\n  tasks:\n"
        "    - ansible.builtin.debug: {msg: one}\n"
        "    - ansible.builtin.command: sleep 1\n"
        "    - ansible.builtin.debug: {msg: two}\n")
    seen: list[tuple[float, dict]] = []
    runner = AnsibleRunner(tmp_path, "FERRY_HOST_BUSY")
    runner.on_event = lambda ev: seen.append((time.time(), ev))
    res = runner.run(RunRequest("site.yml", "inv", check=False))
    end = time.time()
    assert res.rc == 0
    assert [ev for _, ev in seen] == res.events
    play = next(ev for _, ev in seen if ev["type"] == "play")
    assert play["hosts"] == ["h1"]
    first = next(t for t, ev in seen if ev["type"] == "result")
    assert end - first > 0.8  # the first result arrived while `sleep 1` still ran


def test_executor_forwards_events_live(tmp_path):
    """The executor sends each events line as {"ev": ...} when asked (live), and only then."""
    from ferry.executor import Executor, ExecutorRunner
    from ferry.runner import RunRequest
    from test_executor import fake_playbook
    work = tmp_path / "work"
    work.mkdir()
    pb = fake_playbook(tmp_path / "pb", """
        import json, os, time
        p = os.environ["FERRY_EVENTS_FILE"]
        with open(p, "a") as fh:
            fh.write(json.dumps({"type": "task", "task": "t"}) + "\\n"); fh.flush()
            print("started", flush=True)
            time.sleep(0.8)
            fh.write(json.dumps({"type": "stats", "hosts": {}}) + "\\n")
    """)
    sock = str(tmp_path / "s")
    ex = Executor(sock, [str(work)], ansible_playbook=pb, reap_all=False)
    stop = threading.Event()
    t = threading.Thread(target=ex.serve_forever, args=(stop,), daemon=True)
    t.start()
    for _ in range(100):
        if os.path.exists(sock):
            break
        time.sleep(0.05)
    try:
        seen = []
        runner = ExecutorRunner(sock, work, "BUSY")
        runner.on_event = lambda ev: seen.append((time.time(), ev))
        res = runner.run(RunRequest("site.yml", "inv"))
        end = time.time()
        assert [ev for _, ev in seen] == res.events and len(seen) == 2
        assert end - seen[0][0] > 0.5  # the first arrived while the run went on
        assert ExecutorRunner(sock, work, "BUSY").request(RunRequest("site.yml", "inv")).get("live") is None
    finally:
        stop.set()
        t.join(timeout=5)


# ---- the service: run id at start, the comment links the page, seal into the record ----------------------


@pytest.fixture
def world(repo, tmp_path):
    from test_service import World
    w = World(repo, tmp_path / "world", runs=())
    store = audit.AuditStore(tmp_path / "audit.db", key=b"k")
    w.svc.audit = audit.AuditSink(store, "https://ferry.example/audit", "acme/ansible")
    w.svc.live = LiveHub(store, clock=w.svc.clock)
    return w


def test_the_running_comment_links_the_live_page_which_seals_into_the_record(world, monkeypatch):
    from test_catchup import applied
    world.runner.queue += [applied("ntp-1")]
    during = {}
    real = world.runner.run

    def run(req):  # while ansible runs: the comment links the page, and the page is live
        [rid] = [r.id for r in world.svc.live.running()]
        during["rid"] = rid
        during["ack"] = [c["body"] for c in world.comments]
        during["page"] = render_live_page(world.svc.live.get(rid), "", audit._page)
        return real(req)

    monkeypatch.setattr(world.runner, "run", run)
    world.deliver("issue_comment", world.comment_event("/ferry plan"))
    [res] = world.drain()
    assert res["ok"], res
    rid = during["rid"]
    url = f"https://ferry.example/audit/runs/{rid}"
    [page] = world.svc.live.jobs  # the comment links the job's page (#198), which leads to the run now
    link = f"Live: https://ferry.example/audit/runs/job/{page} "
    assert any(link in b and "`homelab` runs since" in b and "running" in b for b in during["ack"]), during["ack"]
    assert world.svc.live.job(page).target() == rid
    assert "data-live=1" in during["page"]
    store = world.svc.audit.store
    stored = store.get(rid)  # the record took the live page's id
    assert stored is not None and stored.intact
    row = store.live_get(rid)
    assert row["outcome"] == "sealed" and row["meta"]["classes"]
    seal = [json.loads(b) for _, b in store.live_events(rid)][-1]
    assert seal["e"] == "seal" and json.loads(seal["d"])["sha256"] == stored.sha256
    final = world.comments[-1]["body"]
    assert url in final  # the result comment links the same URL, now the audit record


def test_first_failure_edits_the_comment_once(world, monkeypatch):
    world.runner.queue += [([ev_result("ntp-1", "Install", "failed", role="chrony", msg="boom"),
                             ev_result("ntp-1", "Again", "failed", role="chrony", msg="boom"),
                             ev_stats(**{"ntp-1": stats(failures=2)})], 2)]
    edits = []
    real = world.svc._edit_ack
    monkeypatch.setattr(world.svc, "_edit_ack", lambda job, body: (edits.append(body), real(job, body))[1])
    world.deliver("issue_comment", world.comment_event("/ferry plan"))
    world.drain()
    failed = [b for b in edits if "failed so far" in b]
    assert len(failed) == 1 and "`ntp-1`" in failed[0] and "Live:" in failed[0]


def test_a_run_that_ends_without_a_record_says_so(world, store=None):
    from ferry.live import render_ended_page
    hub = world.svc.live
    r = hub.start("01KCRB5Q7E0000000000000005", red=RED, busy_marker="B", classes=[], expect=None,
                  meta={"action": "plan", "inventory": "lab"})
    r.end("Nothing to plan", "no hosts")
    page = render_ended_page(world.svc.audit.store.live_get(r.id), r, "", audit._page)
    assert "No record was sealed" in page and "Nothing to plan" in page


def test_every_inventory_of_a_job_gets_its_live_link(repo, tmp_path):
    """A plan over two inventories: the ack links the job's page (#198) and names the first run; its result
    replaces it. The second run posts its own running comment with the same link, and its result replaces
    that one."""
    from test_service import clean_run, two_inventory_world
    w = two_inventory_world(repo, tmp_path, runs=(clean_run(), clean_run()))
    store = audit.AuditStore(tmp_path / "a2.db", key=b"k")
    w.svc.audit = audit.AuditSink(store, "https://ferry.example/audit", "acme/ansible")
    w.svc.live = LiveHub(store, clock=w.svc.clock)
    seen = []
    real = w.runner.run

    def run(req):
        seen.append([c["body"] for c in w.comments])
        return real(req)

    w.runner.run = run
    w.deliver("issue_comment", w.comment_event("/ferry plan"))
    [res] = w.drain()
    assert res["ok"], res
    first, second = seen
    [page] = w.svc.live.jobs
    link = f"Live: https://ferry.example/audit/runs/job/{page} "
    assert any("`homelab` runs since" in b and link in b for b in first)
    assert any("`prod` runs since" in b and link in b and "running" in b for b in second)
    results = [c["body"] for c in w.comments]
    assert len(results) == 2 and all("ferry plan: `" in b for b in results)  # both comments became results
    assert "`homelab`" in results[0] and "`prod`" in results[1]
    for body in results:  # each result links its own record
        rid = body.split("/audit/runs/")[1][:26]
        assert store.get(rid) is not None


def test_pages_never_scroll_sideways_on_a_phone():
    """The header's sha256 wraps and the roll-up's tables scroll inside themselves (found on ferry-dev)."""
    from ferry.live import LIVE_CSS
    assert ".hdr code{word-break:break-all}" in LIVE_CSS
    assert "table:not(.hdr){display:block;max-width:100%;overflow-x:auto}" in LIVE_CSS


def test_no_estimate_names_the_action_in_plural(hub):
    from ferry.live import _plural
    assert [_plural(a) for a in ("plan", "apply", "catch-up apply")] == ["plans", "applies", "catch-up applies"]
    live = start(hub, action="apply")
    assert "earlier applies of lab" in render_live_page(live, "", audit._page)
