"""One link per job (#198), from its first comment to its record: what the page behind it says while the job
waits, prepares, runs and ends, what the statuses link, who may see it, and what a restart leaves of it.
The pages are read through the real HTTP handler. Everything a code host is part of runs against both."""

import html as html_mod
import http.client
import json
import logging
import re
import threading

import pytest
from test_gitlab_service import P as GL_P
from test_live import parse_sse
from test_service import NOW, R, clean_run, count_credentials, failed_run
from test_shared_plans import Side

from ferry import audit
from ferry.live import LiveHub, TooMany
from ferry.locks import SQLiteLocks, new_lock
from ferry.service import NO_RESULT, BoundedHTTPServer, make_audit_handler
from ferry.state import SQLiteState

BASE = "https://ferry.example/audit"
JOB_LINK = re.compile(re.escape(BASE) + r"/runs/job/([0-9A-Z]{26})")
RUN_LINK = re.compile(re.escape(BASE) + r"/runs/([0-9A-Z]{26})")
AUTH = {"X-Authentik-Username": "bob"}


class Watched(Side):
    """A change, ferry with audit pages and statuses on, and somebody who follows its links."""

    def __init__(self, kind, repo, tmp_path, pages=True, **kw):
        super().__init__(kind, repo, tmp_path, **kw)
        self.db = tmp_path / "w/state/locks.db"
        self.svc.state = SQLiteState(self.db)
        self.svc.state.saw_head(1, self.w.sha, NOW - 120)
        self.statuses = []
        self.api = self.w.gl if self.gitlab else self.w.gh
        self.api.routes[("POST", f"{GL_P if self.gitlab else R}/statuses/{self.w.sha}")] = (
            lambda q, d: (self.statuses.append(d) or 201, d))
        self.svc.settings.commit_status = True
        if pages:
            self.svc.settings.audit_db, self.svc.settings.audit_url = str(tmp_path / "audit.db"), BASE
            self.svc.setup_audit()
            self.svc.live.heartbeat, self.svc.live.gap = 0.05, 0
        self.servers = []
        self.serve()

    def serve(self):
        self.http = BoundedHTTPServer(("127.0.0.1", 0), make_audit_handler(self.svc))
        threading.Thread(target=self.http.serve_forever, daemon=True).start()
        self.servers.append(self.http)

    def close(self):
        for srv in self.servers:
            srv.stop()
            srv.server_close()

    def get(self, path, headers=AUTH):
        c = http.client.HTTPConnection("127.0.0.1", self.http.server_address[1], timeout=10)
        c.request("GET", path, headers=headers)
        r = c.getresponse()
        return r.status, r.headers, r

    def page(self, pid, headers=AUTH):
        status, head, r = self.get(f"/runs/job/{pid}", headers)
        return status, r.read().decode() if status != 302 else head["Location"]

    def text(self, pid):
        """What a reader sees of a job's page."""
        status, html = self.page(pid)
        assert status == 200, (status, html)
        html = html.split("<body>")[1].split("<details id=details>")
        text = re.sub(r"</?code>|<[^>]+>", lambda m: "" if "code" in m[0] else " ", html[0] + html[1].split("</details>", 1)[1])
        return " ".join(html_mod.unescape(text).split())

    def link(self, n=-1):
        """The job's page that comment `n` links to."""
        return JOB_LINK.search(self.said[n]["body"]).group(1)

    def approve(self):
        if self.gitlab:  # after the head arrived, or GitLab's approval can't count
            self.w.approved_by.append({"user": {"username": "alice"}, "approved_at": "2026-12-01T00:00:00Z"})
        else:
            super().approve()

    def linked_statuses(self):
        return [(s.get("context") or s["name"], s["state"], s.get("target_url")) for s in self.statuses]

    def comment_calls(self):
        """(new comments, edits) sent to the code host."""
        paths = [(m, p) for m, p, *_ in self.api.calls]
        return (sum(m == "POST" and p.endswith("/notes" if self.gitlab else "/comments") for m, p in paths),
                sum(m == ("PUT" if self.gitlab else "PATCH") and bool(re.search(r"/(notes|comments)/\d+$", p))
                    for m, p in paths))

    def on_run(self, look):
        """Call look() while Ansible runs."""
        real = self.runner.run

        def run(req):
            look()
            return real(req)
        self.runner.run = run

    def restart(self):
        """A new service on the same files, and the same code host."""
        s = self.svc
        self.w.locks = SQLiteLocks(self.db)
        s.audit.store.close()
        self.svc = self.w.svc = type(s)(
            settings=s.settings, vcs=s.vcs, locks=self.w.locks, workspace=s.workspace, secret=s.secret,
            runner_factory=s.runner_factory, clock=s.clock, state=SQLiteState(self.db))
        self.svc.recover_acks()
        self.svc.live.recover()
        self.serve()


@pytest.fixture(params=["github", "gitlab"])
def kind(request):
    return request.param


@pytest.fixture
def watched(kind, repo, tmp_path):
    made = []

    def make(**kw):
        made.append(Watched(kind, repo, tmp_path, **kw))
        return made[-1]
    yield make
    for w in made:
        w.close()


class Killed(BaseException):
    pass


# ---- the link ---------------------------------------------------------------------------------------


@pytest.mark.parametrize("action", ["plan", "apply"])
def test_one_link_from_the_first_comment_to_the_record(watched, action):
    w = watched()
    if action == "apply":
        w.say("/ferry plan")
        w.one()
        w.approve()
    w.statuses.clear()
    before, edited = w.comment_calls()
    w.say(f"/ferry {action}")
    first = w.said[-1]["body"]
    assert "queued" in first
    pid = w.link()
    assert "Waiting" in w.text(pid) and f"ferry {action}" in w.text(pid)
    during = []
    w.on_run(lambda: during.append((w.said[-1]["body"], w.page(pid))))
    assert w.one()["ok"]
    [(comment, (status, where))] = during
    assert "running" in comment and JOB_LINK.findall(comment) == [pid] and not RUN_LINK.findall(comment)
    assert status == 302
    rid = where.rsplit("/", 1)[1]
    assert where == f"/audit/runs/{rid}"
    assert w.page(pid) == (302, where)  # and it stays there: that is the record now
    assert w.svc.audit.store.get(rid).intact
    assert RUN_LINK.findall(w.said[-1]["body"])[0] == rid and not JOB_LINK.search(w.said[-1]["body"])
    # as before #198: one comment, edited when the job starts, when the run starts, and with the result
    new, edits = w.comment_calls()
    assert (new - before, edits - edited) == (1, 3)
    job, record = f"{BASE}/runs/job/{pid}", f"{BASE}/runs/{rid}"
    for name, state, url in w.linked_statuses():
        assert url == (record if state in ("success", "failure", "failed") else job), (name, state)
    assert {s for _, s, _ in w.linked_statuses()} >= {"pending", "success"}


def test_the_first_failure_is_one_more_edit(watched):
    w = watched(runs=[failed_run()])
    w.say("/ferry plan")
    pid = w.link()
    edits = []
    real = w.svc.vcs.edit_note
    w.svc.vcs.edit_note = lambda cr, note, body: (edits.append(body), real(cr, note, body))[1]
    w.one()
    assert w.comment_calls() == (1, 4)
    [failed] = [b for b in edits if "failed so far" in b]
    assert JOB_LINK.findall(failed) == [pid]
    [last] = [url for name, state, url in w.linked_statuses() if state in ("failure", "failed")]
    assert last == BASE + w.page(pid)[1].removeprefix("/audit")


def test_several_inventories_get_an_overview_that_leads_to_each(watched):
    w = watched(two=True)
    w.say("/ferry plan")
    pid = w.link()
    during = []
    w.on_run(lambda: during.append((w.said[-1]["body"], w.text(pid), w.page(pid)[1])))
    assert w.one()["ok"]
    (c1, t1, h1), (c2, t2, h2) = during
    assert JOB_LINK.findall(c1) == JOB_LINK.findall(c2) == [pid]
    assert "Planning · ferry plan: 2 inventories" in t1 and "homelab ▶ Planning since" in t1
    assert "prod ◌ waiting" in t1 and "prod ▶ Planning since" in t2
    [live1], [first, live2] = (re.findall(r'href="/audit/runs/([0-9A-Z]{26})"', h) for h in (h1, h2))
    assert live1 == first and "record" in t2.split("homelab")[1].split("prod")[0]
    text, html = w.text(pid), w.page(pid)[1]
    assert "✅ Done" in text and "◌" not in text and "▶" not in text
    assert re.findall(r'href="/audit/runs/([0-9A-Z]{26})"', html) == [first, live2]
    for inv, rid in (("homelab", first), ("prod", live2)):
        assert json.loads(w.svc.audit.store.get(rid).data)["inventory"] == inv
        mine = [(s, u) for n, s, u in w.linked_statuses() if n == f"ferry/plan: {inv}"]
        assert mine[-1] == ("success", f"{BASE}/runs/{rid}")
        assert {u for s, u in mine[:-1]} <= {f"{BASE}/runs/job/{pid}"}
    assert w.comment_calls() == (2, 4)  # the second inventory's run has a comment of its own, as before


def test_a_queue_of_two_jobs(watched):
    w = watched()
    w.say("/ferry plan homelab")
    w.say("/ferry plan --limit ntp-1")
    first, second = w.link(0), w.link(1)
    assert first != second
    assert "No job ahead of it" in w.text(first)
    assert "1 job ahead of it (1 waiting)" in w.text(second)
    during = []
    w.on_run(lambda: during.append(w.text(second)))
    w.one()
    assert "Waiting" in during[0] and "1 job ahead of it (1 running)" in during[0]
    assert "No job ahead of it" in w.text(second)
    queued = [s for s in w.linked_statuses() if s[2] == f"{BASE}/runs/job/{second}"]
    assert not w.svc.live.job(second).ended and not queued  # ferry.yaml wasn't read yet when it was queued


def test_what_it_prepares(watched, repo, monkeypatch):
    w = watched()
    w.svc.settings.galaxy = "install"
    seen = []
    real = w.svc.workspace.pull_request

    def checkout(*a):
        path = real(*a)
        (path / "requirements.yml").write_text("collections: []\n")
        seen.append(w.text(pid))
        return path
    monkeypatch.setattr(w.svc.workspace, "pull_request", checkout)
    monkeypatch.setattr(w.svc, "_collections", lambda c: (seen.append(w.text(pid)), {})[1])
    w.say("/ferry plan")
    pid = w.link()
    w.one()
    assert "⚙️ Preparing" in seen[0] and "▶ 08:00:00 UTC Checking out the change" in seen[0]
    assert "▶ 08:00:00 UTC Installing the collections" in seen[1]
    steps = [t for _, t in w.svc.live.job(pid).state["steps"]]
    assert steps == ["Reading the change", "Checking out the default branch", "Checking out the change",
                     "Installing the collections of requirements.yml",
                     "Working out the hosts of homelab and taking its lock", "Getting the job's credentials",
                     "Starting homelab"]


# ---- jobs that end without a run ----------------------------------------------------------------------


def test_a_refused_apply_says_why(watched, monkeypatch):
    w = watched()
    w.say("/ferry plan")
    w.one()
    minted = count_credentials(monkeypatch)
    w.say("/ferry apply")  # nobody approved it
    pid = w.link()
    result = w.one()
    [reason, *_] = result["inventories"]["homelab"]["reasons"]
    text = w.text(pid)
    assert "⛔ Refused · ferry apply: homelab" in text and not minted
    assert re.sub(r"[`*]", "", reason) in text and reason in w.said[-1]["body"]
    assert w.linked_statuses()[-1] == ("ferry/apply: homelab", "failed" if w.gitlab else "failure",
                                       f"{BASE}/runs/job/{pid}")


def test_a_locked_inventory_says_who_holds_it(watched):
    w = watched()
    w.w.locks.try_acquire(new_lock("homelab", "run:alice", "0" * 40, "alice"))
    w.say("/ferry plan")
    pid = w.link()
    w.one()
    said = w.said[-1]["body"].split("not run\n\n")[1]
    assert "⛔ Refused" in w.text(pid) and re.sub(r"[`*]", "", said) in w.text(pid)


def test_a_preparation_that_fails_says_what_the_comment_says_and_no_more(watched, monkeypatch):
    w = watched()
    secret = "glpat-" + "x" * 20

    def boom(*a):
        raise RuntimeError(f"no route to the registry, token {secret} <script>alert(1)</script>")
    monkeypatch.setattr(w.svc, "_collections", boom)
    w.say("/ferry plan")
    pid = w.link()
    w.one()
    text, html = w.text(pid), w.page(pid)[1]
    assert "❌ Error" in text and "no route to the registry" in text and secret not in html
    assert "<script>alert" not in html and "&lt;script&gt;" in html
    assert "ferry couldn't finish" in w.said[-1]["body"] and secret not in w.said[-1]["body"]
    assert secret not in json.dumps(w.svc.audit.store.live_job_get(pid))


@pytest.mark.parametrize("late", [False, True])
def test_nothing_to_plan(watched, late):
    """No host in scope: known before Ansible starts, or only once it says that no host matched."""
    from ferry.engine import NO_HOSTS_MARK
    w = watched(runs=[([], 1, f"ERROR! {NO_HOSTS_MARK}")])
    name = "inventories/homelab/host_vars/ntp-1.yml" if late else "README.md"
    for key in [k for k in w.api.routes if k[1].endswith(("/pulls/1/files", "/merge_requests/1/diffs"))]:
        w.api.routes[key] = [{"old_path": name, "new_path": name, "filename": name}]
    w.say("/ferry plan")
    pid = w.link()
    assert w.one()["ok"]
    assert len(w.runner.requests) == late
    assert "☑️ Nothing to plan" in w.text(pid) and "no host is affected by this change" in w.text(pid)


def test_skipped_and_moved_on(watched, monkeypatch):
    w = watched()
    w.push_event()
    w.svc.settings.disable_autoplan = True
    pid = w.link()
    assert w.one()["result"] == "skipped"
    assert "Not run" in w.text(pid) and "automatic plans were switched off while it waited" in w.text(pid)
    assert f"Details: {BASE}/runs/job/{pid}" in w.said[-1]["body"]
    w.say("/ferry plan")
    pid = w.link()
    w.w.sha = "d" * 40  # a push while it waited
    w.one()
    assert "head moved from" in w.text(pid) and "Nothing ran against the hosts" in w.text(pid)


def test_a_bare_apply_that_stops_shows_what_didnt_run(watched):
    w = watched(two=True, runs=[clean_run(), clean_run(), failed_run()])
    w.say("/ferry plan")
    w.one()
    w.approve()
    w.say("/ferry apply")
    pid = w.link()
    w.one()
    text = w.text(pid)
    assert "❌ Failed" in text and "prod ⏭️ not run homelab didn't apply cleanly" in text


def test_a_record_that_cant_be_stored(watched, monkeypatch):
    w = watched()
    monkeypatch.setattr(w.svc.audit.store, "put", lambda record: 1 / 0)
    w.say("/ferry plan")
    pid = w.link()
    w.one()
    assert "its record couldn't be stored" in w.text(pid)
    assert {u for _, _, u in w.linked_statuses()} == {f"{BASE}/runs/job/{pid}"}


# ---- a stop and a restart -------------------------------------------------------------------------------


def test_a_restart_in_the_middle(watched):
    """One job done, one cut off in its run, one still queued: every link answers in the next process."""
    w = watched()
    w.say("/ferry plan homelab")
    w.one()
    done, record = w.link(0) if JOB_LINK.search(w.said[0]["body"]) else next(iter(w.svc.live.jobs)), w.said[0]["body"]
    w.say("/ferry plan --limit ntp-1")
    w.say("/ferry plan --tags dns")
    cut, queued = w.link(1), w.link(2)

    def die():
        raise Killed
    w.on_run(die)
    with pytest.raises(Killed):
        w.one()
    w.restart()
    assert w.page(done) == (302, f"/audit/runs/{RUN_LINK.search(record).group(1)}")
    assert "⚠️ Interrupted" in w.text(cut) and "may have stopped part-way" in w.text(cut)
    assert "Nothing ran: comment /ferry plan to run it" in w.text(queued) and "never started" in w.text(queued)
    for pid, n in ((cut, 1), (queued, 2)):
        body = w.said[n]["body"]
        assert "stopped" in body and f"Details: {BASE}/runs/job/{pid}" in body
        status, _, r = w.get(f"/runs/job/{pid}/events?after=3")  # a browser that was following it
        assert status == 200 and [e for _, e, _ in parse_sse(r.read().decode())][-1] == "move"


def test_a_restart_between_two_inventories_keeps_the_first_record(watched):
    w = watched(two=True)
    w.say("/ferry plan")
    pid = w.link()
    runs = []

    def second_dies():
        runs.append(1)
        if len(runs) == 2:
            raise Killed
    w.on_run(second_dies)
    with pytest.raises(Killed):
        w.one()
    w.restart()
    text, html = w.text(pid), w.page(pid)[1]
    assert "⚠️ Interrupted" in text and "prod ⚠️ no record" in text
    [rid] = re.findall(r'href="/audit/runs/([0-9A-Z]{26})"', html)
    assert w.svc.audit.store.get(rid).intact


def test_a_kill_right_after_the_refusal_keeps_its_reason(watched, monkeypatch):
    w = watched()
    w.w.locks.try_acquire(new_lock("homelab", "run:alice", "0" * 40, "alice"))
    w.say("/ferry plan")
    pid = w.link()
    monkeypatch.setattr(w.svc, "_post_result", lambda *a: (_ for _ in ()).throw(Killed()))
    with pytest.raises(Killed):
        w.one()
    w.restart()
    assert "Interrupted" in w.text(pid) and "locked by an operator run" in w.text(pid)


def test_a_page_no_unfinished_job_names_is_closed_too(watched):
    w = watched()
    w.say("/ferry plan")
    pid = w.link()
    w.svc.state.update_job(1, {"result": "error"})
    w.restart()
    assert "Interrupted" in w.text(pid) and "ferry restarted before this job finished" in w.text(pid)


def test_another_jobs_page_is_never_taken_for_this_one(watched):
    """The state file was lost, and job numbers start again: job 1 is another job now."""
    w = watched()
    w.say("/ferry plan")
    old = w.link()
    w.one()
    state = w.svc.audit.store.live_job_get(old)
    w.svc.state.open_job({"action": "apply", "pr": 1, "sha": w.w.sha[:12]})
    from ferry.service import Job
    for job in (Job("apply", 1, w.w.sha[:12], id=1), Job("plan", 2, w.w.sha[:12], id=1), Job("plan", 1, "f" * 12, id=1)):
        w.svc._find_page(job)
        assert job.page is None
    assert w.svc.audit.store.live_job_get(old) == state


def test_a_stop_tells_the_waiting_job(watched):
    w = watched()
    w.say("/ferry plan")
    pid = w.link()
    w.svc.tell_waiting()
    assert "⚠️ Stopped" in w.text(pid) and "ferry is stopping" in w.text(pid)
    w.svc.stopping.set()  # the port stays open while the running job ends: a browser that asks again hears it
    _, _, r = w.get(f"/runs/job/{pid}/events?after=1")
    events = parse_sse(r.read().decode())
    assert events[-1][1] == "end" and "Stopped" in events[0][2]


# ---- the stream -----------------------------------------------------------------------------------------


def test_the_page_moves_on_by_itself(watched):
    w = watched()
    w.say("/ferry plan homelab")
    w.say("/ferry apply")
    pid = w.link()
    seq = re.search(r'data-seq="(\d+)"', w.page(pid)[1]).group(1)
    status, head, r = w.get(f"/runs/job/{pid}/events?after={seq}")
    assert status == 200 and head["Content-Type"].startswith("text/event-stream")
    got = []
    reader = threading.Thread(target=lambda: got.append(r.read().decode()))
    reader.start()
    w.one()
    w.one()  # refused: not approved
    reader.join(10)
    events = parse_sse(got[0])
    bars = [json.loads(d)["html"] for _, e, d in events if e == "patch" and json.loads(d).get("id") == "bar"]
    assert any("1 running" in b for b in bars) and any("Preparing" in b for b in bars)
    assert "Refused" in bars[-1] and events[-1][1] == "end"
    seqs = [s for s, _, _ in events if s is not None]
    assert seqs == sorted(set(seqs)) and seqs[0] > int(seq)
    assert w.svc.live.subscribers == 0


def test_the_stream_moves_to_the_run(watched):
    w = watched()
    w.say("/ferry plan")
    pid = w.link()
    during = []

    def look():
        _, _, r = w.get(f"/runs/job/{pid}/events?after=1")
        during.append([e for _, e, _ in parse_sse(r.read().decode())])
    w.on_run(look)
    w.one()
    assert during == [["move"]]


# ---- who sees it, and how many -------------------------------------------------------------------------


def test_the_same_protection_as_the_records(watched):
    w = watched()
    w.svc.audit_auth = audit.parse_auth("header", None, None, "ops")
    w.say("/ferry plan")
    pid = w.link()
    ops = {**AUTH, "X-Authentik-Groups": "ops"}
    for path in (f"/runs/job/{pid}", f"/runs/job/{pid}/events"):
        assert w.get(path, {})[0] == 401
        status, _, r = w.get(path, {**AUTH, "X-Authentik-Groups": "sales"})
        assert status == 403 and w.w.sha[:8] not in r.read().decode()
    status, head, _ = w.get(f"/runs/job/{pid}", ops)
    want = w.get("/runs", ops)[1]
    assert status == 200
    for name in ("Content-Security-Policy", "Cache-Control", "X-Robots-Tag", "Referrer-Policy",
                 "X-Content-Type-Options"):
        assert head[name] == want[name]
    for wrong in ("1", "0" * 26, pid[:-1] + ("0" if pid[-1] != "0" else "1"), pid.lower()):
        assert w.get(f"/runs/job/{wrong}", ops)[0] == 404
        assert w.get(f"/runs/job/{wrong}/events", ops)[0] == 404
        assert w.get(f"/runs/{wrong}", ops)[0] == 404
    w.svc.standby = True
    assert w.get(f"/runs/job/{pid}", ops)[0] == 503


def test_ids_cant_be_guessed(watched):
    w = watched()
    w.say("/ferry plan homelab")
    w.say("/ferry plan --limit ntp-1")
    a, b = w.link(0), w.link(1)
    assert a[:10] == b[:10] and a[10:] != b[10:]  # the same millisecond, and 80 random bits each


def test_job_pages_count_against_the_viewer_caps(tmp_path):
    hub = LiveHub(audit.AuditStore(tmp_path / "a.db"), per_run=2, total=3, heartbeat=0.01)
    meta = {"action": "plan", "change": 1, "sha": "a" * 40, "inventory": "lab"}
    one, two = hub.open_job(meta), hub.open_job(meta)
    streams = [hub.job_stream(p.id, 1) for p in (one, one, two)]
    for s in streams:
        next(s)
    for p in (one, two):
        with pytest.raises(TooMany):
            next(hub.job_stream(p.id, 1))
    for s in streams:
        s.close()
    assert hub.subscribers == one.subscribers == 0


# ---- without it -----------------------------------------------------------------------------------------


def test_audit_off_changes_nothing(watched):
    w = watched(pages=False)
    w.say("/ferry plan homelab")
    assert w.said[0]["body"].endswith("queued (job 1)")
    bodies = []
    w.on_run(lambda: bodies.append(w.said[0]["body"]))
    w.one()
    assert bodies[0].endswith("running (job 1)")
    assert w.statuses and all("target_url" not in s for s in w.statuses)


def test_a_page_that_cant_be_stored_is_never_linked(watched, monkeypatch):
    w = watched()
    monkeypatch.setattr(w.svc.audit.store, "live_job_begin", lambda *a: 1 / 0)
    w.say("/ferry plan")
    assert "http" not in w.said[0]["body"]
    during = []
    w.on_run(lambda: during.append(w.said[0]["body"]))
    assert w.one()["ok"]
    assert "Live: `homelab` " in during[0] and RUN_LINK.search(during[0])  # the run's own link, as before
    assert all("target_url" not in s for s in w.statuses)


@pytest.mark.parametrize("on", [False, True])
def test_the_startup_log_names_the_settings(watched, caplog, monkeypatch, on):
    from ferry.service import serve
    w = watched(pages=on)
    monkeypatch.setattr(BoundedHTTPServer, "serve_forever", lambda self, *a: None)
    with caplog.at_level(logging.INFO, logger="ferry.service"):
        serve(w.svc, "127.0.0.1", 0)
    lines = [r.getMessage() for r in caplog.records if "FERRY_AUDIT_DB" in r.getMessage()]
    assert len(lines) == (0 if on else 1) and all("FERRY_AUDIT_URL" in line for line in lines)


def test_no_result_reads_the_same_on_both(watched, monkeypatch):
    w = watched()
    monkeypatch.setattr(w.svc, "_plan_or_apply", lambda job: {"ok": False})
    w.say("/ferry plan")
    pid = w.link()
    w.one()
    assert NO_RESULT in w.text(pid) and NO_RESULT in w.said[-1]["body"]
