"""Audit pages (#152): append-only store, hash + seal, the page (golden on the ansible101 fixture),
access control, and the engine/comment wiring."""

from __future__ import annotations

import http.client
import json
import re
import sqlite3
import threading
import types

import pytest

from ferry import audit, render, report
from ferry.engine import Engine
from ferry.results import parse_events, render_diff
from ferry.sanitize import MASK, Redactor
from ferry.service import BoundedHTTPServer, make_audit_handler

from fakes import FakeRunner, ev_result, ev_stats, stats
from test_engine import SHA, clean_plan_run, env, planned  # noqa: F401 - the engine fixture
from test_report import CLASSES, RED, golden, newhost

RID = "01KCRB5Q7E0000000000000000"
KEY = b"k" * 32


def newhost_record(rid=RID):
    run, sc = newhost()
    run.log = ("TASK [sshd : Hardening drop-in] ***\n--- before: /etc/ssh/sshd_config.d/10-ansible-hardening.conf\n"
               "+++ after: /etc/ssh/sshd_config.d/10-ansible-hardening.conf\n@@ -0,0 +1 @@\n+PermitRootLogin no\n\n"
               "changed: [pi-01]\n")
    rep = report.build(run, sc, CLASSES, RED)
    return run, audit.build_record(
        run_id=rid, action="plan", repo="example/ansible", change=101, sha="89a8601a" + "0" * 32,
        inventory="lab", user="alice", at=1_797_458_000.0,
        result={"verdict": report.verdict(rep, "plan"), "clean": run.clean, "counts": run.counts()},
        rollup=report.full(rep, "ferry plan: lab @ 89a8601a", RED, sc, plain=True),
        run=run, red=RED, trace_id="0" * 31 + "1", version="0.15.0",
        change_url="https://code.example.invalid/example/ansible/-/merge_requests/101")


# ---- ids ---------------------------------------------------------------------------------------

def test_run_ids_are_ulids_and_unique():
    ids = {audit.new_run_id(1_797_458_000.0) for _ in range(500)}
    assert len(ids) == 500
    assert all(audit.RUN_ID_RE.match(i) for i in ids)
    assert audit.new_run_id(1.0) < audit.new_run_id(2.0)  # time-ordered


# ---- store -------------------------------------------------------------------------------------

def test_storage_round_trip(tmp_path):
    _, rec = newhost_record()
    store = audit.AuditStore(tmp_path / "audit.db", key=KEY)
    rid, sha = store.put(rec)
    assert (rid, sha) == (RID, audit.digest(audit.canonical(rec)))
    # A fresh connection (a restarted pod) reads the same bytes back.
    again = audit.AuditStore(tmp_path / "audit.db", key=KEY).get(RID)
    assert again.data == audit.canonical(rec) and again.record() == rec
    assert again.sha256 == sha and again.hash_ok and again.mac_ok and again.intact
    rows = audit.AuditStore(tmp_path / "audit.db").list("example/ansible", 101)
    assert [r["id"] for r in rows] == [RID] and rows[0]["action"] == "plan"
    assert audit.AuditStore(tmp_path / "audit.db").list("example/ansible", 7) == []


def test_records_are_immutable(tmp_path):
    _, rec = newhost_record()
    store = audit.AuditStore(tmp_path / "audit.db", key=KEY)
    store.put(rec)
    with pytest.raises(audit.AuditExists):
        store.put({**rec, "user": "mallory"})  # second write to the same id is refused
    db = sqlite3.connect(tmp_path / "audit.db")
    with pytest.raises(sqlite3.DatabaseError, match="immutable"):
        db.execute("UPDATE audit_runs SET user = 'mallory' WHERE id = ?", (RID,))
    with pytest.raises(sqlite3.DatabaseError, match="immutable"):
        db.execute("DELETE FROM audit_runs WHERE id = ?", (RID,))
    assert store.get(RID).record()["user"] == "alice"
    assert not hasattr(store, "delete") and not hasattr(store, "update")


def test_hash_detects_a_changed_record(tmp_path):
    import zlib
    _, rec = newhost_record()
    store = audit.AuditStore(tmp_path / "audit.db", key=KEY)
    store.put(rec)
    # Someone with file access drops the guard and rewrites the body: the hash no longer matches.
    db = sqlite3.connect(tmp_path / "audit.db")
    db.execute("DROP TRIGGER audit_runs_no_update")
    forged = audit.canonical({**rec, "user": "mallory"})
    db.execute("UPDATE audit_runs SET body = ? WHERE id = ?", (zlib.compress(forged), RID))
    db.commit()
    got = store.get(RID)
    assert not got.hash_ok and not got.intact
    assert "MISMATCH" in audit.render_run(got)
    # Rewriting the hash too still fails the seal (it needs the service's key).
    db.execute("UPDATE audit_runs SET sha256 = ? WHERE id = ?", (audit.digest(forged), RID))
    db.commit()
    got = store.get(RID)
    assert got.hash_ok and got.mac_ok is False and not got.intact
    assert "SEAL MISMATCH" in audit.render_run(got)


def test_bad_ids_are_refused(tmp_path):
    store = audit.AuditStore(tmp_path / "a.db")
    with pytest.raises(ValueError):
        store.put({"id": "../../etc"})
    assert store.get("../../etc") is None


# ---- record + page -----------------------------------------------------------------------------

def test_page_golden_has_rollup_then_every_task_result(tmp_path):
    run, rec = newhost_record()
    store = audit.AuditStore(tmp_path / "audit.db", key=KEY)
    store.put(rec)
    page = audit.render_run(store.get(RID))
    golden("newhost-audit.html", page)
    # Order: header, roll-up, Full output (results per host, then raw events, then raw output).
    order = [page.index(s) for s in ("<table class=hdr>", "id=rollup", "Unexpected", "id=full-output",
                                     "id=raw-events", "id=raw-output")]
    assert order == sorted(order)
    for field in ("example/ansible", "#101", "89a8601a", "lab", "alice", "0.15.0", store.get(RID).sha256,
                  "0" * 31 + "1", "verified"):
        assert field in page, field
    full = page.split("id=full-output", 1)[1]
    results = [e for e in run.events if e.get("type") == "result"]
    assert len(results) == 57  # 56 changed + 1 ok: every one, not just changes
    assert full.count('<div><span class="s-') == len(results)
    for ev in results:
        assert audit._e(ev["task"]) in full
    for host in run.hosts:
        assert f"<strong>{host}</strong>" in full
    # Full diffs, not truncated: every line of every changed result's diff is on the page.
    for c in run.changes:
        for d in c.diffs:
            for line in render_diff(d, c.target).splitlines():
                assert audit._e(line) in full
    assert "omitted" not in page and "cut here" not in page


def test_record_hides_sensitive_diffs_and_secrets():
    red = Redactor([], ["DB_PASSWORD"], ["*.key", "/etc/shadow*"], environ={"DB_PASSWORD": "hunter2hunter2"})
    secret_diff = [{"before": "", "after": "-----BEGIN KEY-----\nAAAA\n", "before_header": "/etc/ssl/x.key",
                    "after_header": "/etc/ssl/x.key"}]
    lines = [ev_result("h1", "Install key", "changed", diff=secret_diff),
             ev_result("h1", "Show config", "ok", msg="password is hunter2hunter2"),
             ev_result("h1", "Hidden", "changed", no_log=True),
             ev_stats(h1=stats(ok=1, changed=2))]
    run = parse_events(lines, "FERRY_HOST_BUSY")
    run.log = ("--- before: /etc/ssl/x.key\n+++ after: /etc/ssl/x.key\n@@ -0,0 +1,2 @@\n+-----BEGIN KEY-----\n"
               "+AAAA\n\nchanged: [h1]\nok: [h1] => password is hunter2hunter2\n")
    rec = audit.build_record(run_id=RID, action="apply", repo="r", change=1, sha=SHA, inventory="i", user="u",
                             at=1.0, result={}, rollup="", run=run, red=red)
    blob = audit.canonical(rec).decode()
    assert "hunter2hunter2" not in blob and "AAAA" not in blob and "BEGIN KEY" not in blob
    assert MASK in rec["log"] and "changed: [h1]" in rec["log"]
    assert "sensitive path, diff hidden" in rec["results"][0]["diff"]
    assert rec["results"][2]["msg"] == "no_log task: details hidden"


def test_a_pattern_that_breaks_json_keeps_the_record():
    red = Redactor([r'"msg": "[^"]*'], [], [], environ={})
    run = parse_events([ev_result("h1", "t", "ok", msg="x"), ev_stats(h1=stats())], "FERRY_HOST_BUSY")
    rec = audit.build_record(run_id=RID, action="plan", repo="r", change=1, sha=SHA, inventory="i", user="u",
                             at=1.0, result={}, rollup="", run=run, red=red)
    assert '"redacted"' in rec["events"] and audit.canonical(rec)


def test_large_run_renders_whole(tmp_path):
    big = "".join(f"line {i}\n" for i in range(20000))
    lines = [ev_result(f"h{n}", f"task {n}", "changed",
                       diff=[{"before": "", "after": big, "before_header": f"/f{n}", "after_header": f"/f{n}"}])
             for n in range(10)] + [ev_stats(**{f"h{n}": stats(changed=1) for n in range(10)})]
    run = parse_events(lines, "FERRY_HOST_BUSY")
    rec = audit.build_record(run_id=RID, action="plan", repo="r", change=1, sha=SHA, inventory="i", user="u",
                             at=1.0, result={}, rollup="", run=run, red=RED)
    store = audit.AuditStore(tmp_path / "a.db")
    store.put(rec)
    page = audit.render_run(store.get(RID))
    assert page.count("+line 19999") == 10  # all ten 20,000-line diffs, whole


# ---- HTTP + access -----------------------------------------------------------------------------

@pytest.fixture
def audit_server(tmp_path):
    def start(auth):
        store = audit.AuditStore(tmp_path / "audit.db", key=KEY)
        _, rec = newhost_record()
        store.put(rec)
        svc = types.SimpleNamespace(settings=types.SimpleNamespace(request_timeout_seconds=5),
                                    audit=audit.AuditSink(store, "https://ferry.example.invalid", "example/ansible"),
                                    audit_auth=auth)
        httpd = BoundedHTTPServer(("127.0.0.1", 0), make_audit_handler(svc))
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        servers.append(httpd)

        def get(path, headers=None):
            c = http.client.HTTPConnection("127.0.0.1", httpd.server_address[1], timeout=5)
            c.request("GET", path, headers=headers or {})
            r = c.getresponse()
            return r.status, r.read(), dict(r.getheaders())
        return get

    servers = []
    yield start
    for s in servers:
        s.shutdown()
        s.server_close()


def test_auth_required(audit_server):
    get = audit_server(audit.parse_auth("header", None, None, "ferry-users"))
    for path in (f"/runs/{RID}", "/runs?repo=example/ansible&pr=101", f"/runs/{RID}/output.txt",
                 f"/runs/{RID}/record.json", f"/runs/{RID}/events.jsonl"):
        status, body, _ = get(path)
        assert status == 401, path
        assert b"alice" not in body
    assert get(f"/runs/{RID}", {"X-Authentik-Username": "bob", "X-Authentik-Groups": "other"})[0] == 403
    ok = {"X-Authentik-Username": "bob", "X-Authentik-Groups": "admins|ferry-users"}
    status, body, headers = get(f"/runs/{RID}", ok)
    assert status == 200 and b"Full output" in body
    assert "default-src 'none'" in headers["Content-Security-Policy"]
    status, body, _ = get(f"/runs/{RID}/record.json", ok)
    assert status == 200 and audit.digest(body).encode() in get(f"/runs/{RID}", ok)[1]
    status, body, _ = get("/runs?repo=example/ansible&pr=101", ok)
    assert status == 200 and RID.encode() in body
    assert get("/runs/01KCRB5Q7E0000000000000001", ok)[0] == 404
    assert get("/webhook", ok)[0] == 404  # the audit port serves nothing else


def test_no_write_routes(audit_server):
    get = audit_server(audit.parse_auth("off", None, None, None))
    assert get(f"/runs/{RID}")[0] == 200
    # BaseHTTPRequestHandler answers 501 for methods it has no do_* for.
    handler = make_audit_handler(types.SimpleNamespace(settings=types.SimpleNamespace(request_timeout_seconds=5)))
    assert not any(hasattr(handler, f"do_{m}") for m in ("POST", "PUT", "DELETE", "PATCH"))


def test_auth_settings_are_validated():
    with pytest.raises(ValueError):
        audit.parse_auth("public", None, None, None)
    a = audit.parse_auth(None, "X-Forwarded-User", "X-Forwarded-Groups", "acme-org/infra, acme-org/sre")
    assert (a.mode, a.user_header, a.groups) == ("header", "x-forwarded-user", ("acme-org/infra", "acme-org/sre"))
    assert a.check({"x-forwarded-user": "octocat", "x-forwarded-groups": "acme-org/sre"}) == (True, "octocat")
    with pytest.raises(ValueError):
        audit.AuditSink(audit.AuditStore(":memory:"), "javascript:alert(1)", "r")


# ---- engine + comment --------------------------------------------------------------------------

def test_plan_and_apply_are_recorded_and_linked(env):  # noqa: F811
    cfg, vcs, locks, clock, make = env
    store = audit.AuditStore(":memory:", key=KEY)
    sink = audit.AuditSink(store, "https://ferry.example.invalid", "example/ansible")
    vcs.add_cr(1, SHA, author="pip", files=["inventories/homelab/host_vars/dns-1.yml"])
    vcs.approvals[1] = ["james"]
    eng, _ = make(clean_plan_run())
    eng.audit = sink
    assert eng.plan(1, SHA, "pip").ok
    body = vcs.notes[1][-1].body
    m = re.search(r"\*\*Audit:\*\* \[(https://ferry\.example\.invalid/runs/([0-9A-Z]{26}))\]\(\1\)", body)
    assert m, body
    kind, data = render.trusted_marker(body, None)
    stored = store.get(m.group(2))
    assert data["audit"] == {"id": m.group(2), "sha256": stored.sha256} and stored.intact
    rec = stored.record()
    assert (rec["action"], rec["change"], rec["user"], rec["inventory"]) == ("plan", 1, "pip", "homelab")
    assert "Write chrony.conf" in rec["rollup"] and rec["results"][0]["diff"].count("chrony") >= 1

    eng, _ = make(clean_plan_run())
    eng.audit = sink
    assert eng.apply(1, SHA, "james").ok
    body = vcs.notes[1][-1].body
    kind, data = render.trusted_marker(body, None)
    assert kind == "apply" and data["audit"]["id"] != m.group(2)
    rows = store.list("example/ansible", 1)
    assert [r["action"] for r in rows] == ["apply", "plan"]  # the trail across plan -> apply


def test_audit_failure_keeps_the_comment(env):  # noqa: F811
    cfg, vcs, locks, clock, make = env

    class Broken:
        repo = "r"

        def put(self, record):
            raise OSError("disk full")

        def url(self, rid):
            return ""

    vcs.add_cr(1, SHA, author="pip", files=["inventories/homelab/host_vars/dns-1.yml"])
    eng, _ = make(clean_plan_run())
    eng.audit = Broken()
    assert eng.plan(1, SHA, "pip").ok
    body = vcs.notes[1][-1].body
    assert "**Audit:** _not recorded (OSError)_" in body
    assert "audit" not in render.trusted_marker(body, None)[1]


# ---- ferry serve end to end ----------------------------------------------------------------------

def test_serve_plan_records_a_page_the_main_port_serves(repo, tmp_path):
    from test_service import World, clean_run
    from ferry.service import make_handler
    world = World(repo, tmp_path / "world", runs=(clean_run(),))
    s = world.svc.settings
    s.audit_db, s.audit_url, s.audit_groups = str(tmp_path / "state" / "audit.db"), "https://ferry.example.invalid", ("ops",)
    world.svc.setup_audit()
    world.deliver("pull_request", world.pr_event())
    [plan] = world.drain()
    assert plan["ok"], plan
    body = world.comments[-1]["body"]
    rid = re.search(r"https://ferry\.example\.invalid/runs/([0-9A-Z]{26})", body).group(1)
    httpd = BoundedHTTPServer(("127.0.0.1", 0), make_handler(world.svc))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        def get(path, headers=None):
            c = http.client.HTTPConnection("127.0.0.1", httpd.server_address[1], timeout=5)
            c.request("GET", path, headers=headers or {})
            r = c.getresponse()
            return r.status, r.read()
        assert get(f"/runs/{rid}")[0] == 401
        status, page = get(f"/runs/{rid}", {"x-authentik-username": "james", "x-authentik-groups": "ops"})
        assert status == 200 and b"Full output" in page and b"acme/ansible" in page and b"verified" in page
        status, index = get("/runs?repo=acme/ansible&pr=1", {"x-authentik-username": "james", "x-authentik-groups": "ops"})
        assert status == 200 and rid.encode() in index
        # With its own port, the main listener no longer serves audit pages.
        s.audit_port = 1
        assert get(f"/runs/{rid}", {"x-authentik-username": "james", "x-authentik-groups": "ops"})[0] == 404
    finally:
        httpd.shutdown()
        httpd.server_close()
    # A restarted service (new Service, same file) still serves the record.
    world.svc.setup_audit()
    assert world.svc.audit.store.get(rid).intact
